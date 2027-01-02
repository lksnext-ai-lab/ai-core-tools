"""
Playground Media Service

Manages temporary repositories for the agent playground.
Creates temp repo + silo on first upload (media or file), processes content
through the standard vectorization pipeline, and cleans everything up on
conversation reset or explicit deletion.

Media (video/audio) is transcribed and chunked via the MediaService pipeline.
Files (PDFs, text) are chunked and indexed directly into the same silo.
"""

import os
import logging
import threading
from contextlib import contextmanager
from typing import Iterator, Optional, List, Dict, Any

from fastapi import UploadFile, BackgroundTasks
from sqlalchemy import text
from sqlalchemy.orm import Session

from db.database import engine
from models.repository import PLAYGROUND_MEDIA_REPO_TYPE, TEMP_REPO_PREFIX, Repository
from models.media import Media
from models.agent import Agent
from services.repository_service import RepositoryService
from services.media_service import MediaService
from services.silo_service import SiloService
from utils.error_handlers import ValidationError
from utils.service_lifecycle import ServiceRetiredError

logger = logging.getLogger(__name__)


# File types that should be vectorized instead of injected into context
VECTORIZABLE_FILE_TYPES = {"pdf", "text"}
# "document" files whose text is extracted (the rest of the Office family is not)
VECTORIZABLE_DOCUMENT_EXTENSIONS = {".docx"}


def is_vectorizable_file(file_type: Optional[str], filename: Optional[str]) -> bool:
    """Whether an attached file has extractable text that can be vectorized."""
    if file_type in VECTORIZABLE_FILE_TYPES:
        return True
    ext = os.path.splitext(filename or "")[1].lower()
    return file_type == "document" and ext in VECTORIZABLE_DOCUMENT_EXTENSIONS


def _temp_repo_name(agent_id: int, session_id: str) -> str:
    return f"{TEMP_REPO_PREFIX}{agent_id}_{session_id}"


# How long a creator waits for another one that is creating the same conversation's temp repository. Short: the
# inline playground paths wait on the event loop, and the caller degrades to "not indexed" when it expires.
_CREATE_LOCK_TIMEOUT = "5s"
_CREATE_LOCK_WAIT_SECONDS = 5
# At most this many extra connections are ever checked out for creation locks at once, however many first uploads
# arrive together: a burst cannot take the whole pool while its sessions already hold one connection each.
_CREATE_LOCK_CONNECTIONS = threading.BoundedSemaphore(4)


class TempSessionGone(Exception):
    """The conversation no longer binds this session id (deleted or reset while an upload was in flight)."""


@contextmanager
def _temp_repo_creation_lock(app_id: int, agent_id: int, session_id: str) -> Iterator[None]:
    """Serialise the creation of ONE conversation's temp repository across threads and processes.

    A transaction-scoped advisory lock (``pg_advisory_xact_lock``) keyed by (app, agent, session), taken on a
    DEDICATED connection: creating the repository commits several times (parser, silo, repository), and a lock owned
    by the caller's session would be released by the first of those commits, while a competitor could still not see
    the new repository. The lock lives as long as this context (the connection's transaction is rolled back on exit,
    which also releases it if anything goes wrong). Waiting is bounded by ``lock_timeout``.
    """
    key = f"playground_temp_repo:{app_id}:{agent_id}:{session_id}"
    if not _CREATE_LOCK_CONNECTIONS.acquire(timeout=_CREATE_LOCK_WAIT_SECONDS):
        raise TimeoutError("too many temp repositories are being created at once")
    try:
        with engine.connect() as lock_conn:
            lock_conn.execute(text(f"SET LOCAL lock_timeout = '{_CREATE_LOCK_TIMEOUT}'"))
            lock_conn.execute(text("SELECT pg_advisory_xact_lock(hashtextextended(:key, 0))"), {"key": key})
            yield
            lock_conn.rollback()
    finally:
        _CREATE_LOCK_CONNECTIONS.release()


class PlaygroundMediaService:
    """Manages temporary media repositories for the agent playground."""

    @staticmethod
    def _resolve_media_config(
        agent_id: int,
        db: Session,
        transcription_service_id: Optional[int],
        video_ai_service_id: Optional[int],
        forced_language: Optional[str],
        chunk_min_duration: Optional[int],
        chunk_max_duration: Optional[int],
        chunk_overlap: Optional[int],
    ) -> Dict[str, Any]:
        """Fill missing media-upload parameters with the agent-level config.

        Media processing is configured once on the agent, so the playground
        upload only needs the file/URL. Any value explicitly passed in the
        request still takes precedence over the agent defaults.
        """
        agent = db.query(Agent).filter(Agent.agent_id == agent_id).first()

        return {
            "transcription_service_id": (
                transcription_service_id
                if transcription_service_id is not None
                else getattr(agent, "transcription_service_id", None)
            ),
            "video_ai_service_id": (
                video_ai_service_id
                if video_ai_service_id is not None
                else getattr(agent, "video_ai_service_id", None)
            ),
            "forced_language": (
                forced_language
                if forced_language is not None
                else getattr(agent, "media_forced_language", None)
            ),
            "chunk_min_duration": (
                chunk_min_duration
                if chunk_min_duration is not None
                else getattr(agent, "media_chunk_min_duration", None)
            ),
            "chunk_max_duration": (
                chunk_max_duration
                if chunk_max_duration is not None
                else getattr(agent, "media_chunk_max_duration", None)
            ),
            "chunk_overlap": (
                chunk_overlap
                if chunk_overlap is not None
                else getattr(agent, "media_chunk_overlap", None)
            ),
        }

    @staticmethod
    def get_temp_repository(
        app_id: int,
        agent_id: int,
        session_id: str,
        db: Session,
    ) -> Optional[Repository]:
        """Find the temp playground repository for a given agent + session."""
        name = _temp_repo_name(agent_id, session_id)
        return (
            db.query(Repository)
            .filter(Repository.app_id == app_id, Repository.name == name)
            .order_by(Repository.repository_id)  # deterministic if a race ever left two: the oldest one wins
            .first()
        )

    @staticmethod
    def _ensure_media_services_active(
        db: Session,
        app_id: int,
        transcription_service_id: Optional[int],
        video_ai_service_id: Optional[int],
        embedding_service_id: Optional[int],
    ) -> None:
        """Raise ``ServiceRetiredError`` if a media service about to be used is retired.

        The ids can come from the request form, so ownership (the app's own or a system
        service) is validated first with the generic ownership error; only services the app
        may use are then checked for retirement, so a foreign id never reveals its lifecycle.
        A retired own service is a runtime block (409), not a "cannot be newly selected" error.
        """
        from repositories.ai_service_repository import AIServiceRepository
        from repositories.embedding_service_repository import EmbeddingServiceRepository
        from utils.service_lifecycle import SERVICE_KIND_AI, SERVICE_KIND_EMBEDDING, ensure_service_active

        for label, service_id in (
            ("Transcription service", transcription_service_id),
            ("Video AI service", video_ai_service_id),
        ):
            if service_id:
                service = AIServiceRepository.get_by_id(db, service_id)
                if service is None or (service.app_id is not None and service.app_id != app_id):
                    raise ValidationError(f"{label} {service_id} not found")
                ensure_service_active(service, SERVICE_KIND_AI)
        if embedding_service_id:
            embedding = EmbeddingServiceRepository.get_by_id(db, embedding_service_id)
            SiloService.ensure_embedding_service_owned(embedding, app_id)
            ensure_service_active(embedding, SERVICE_KIND_EMBEDDING)

    @staticmethod
    def get_or_create_temp_repository(
        app_id: int,
        agent_id: int,
        session_id: str,
        db: Session,
        transcription_service_id: Optional[int] = None,
        video_ai_service_id: Optional[int] = None,
        embedding_service_id: Optional[int] = None,
    ) -> Repository:
        """Get or create a temporary repository for playground media.

        The temp repo name follows the convention ``_playground_{agent_id}_{session_id}``.
        A new silo is automatically created with the repo (standard flow).
        """
        existing = PlaygroundMediaService.get_temp_repository(
            app_id, agent_id, session_id, db
        )
        if existing is None:
            # Two simultaneous uploads of one conversation must not both create it (the second one's repository
            # would be invisible to every lookup and never cleaned): the loser of the lock re-reads and reuses.
            with _temp_repo_creation_lock(app_id, agent_id, session_id):
                existing = PlaygroundMediaService.get_temp_repository(app_id, agent_id, session_id, db)
                if existing is None:
                    if not PlaygroundMediaService._session_is_live(app_id, agent_id, session_id, db):
                        raise TempSessionGone()
                    return PlaygroundMediaService._create_temp_repository(
                        app_id, agent_id, session_id, db,
                        transcription_service_id, video_ai_service_id, embedding_service_id,
                    )
        if existing:
            # Keep the temp repo in sync with the latest resolved media config
            # (e.g. the agent's transcription/video services were configured
            # after the repo was first created in this session). Only explicit
            # (non-None) values overwrite existing config — callers that don't
            # resolve media services (e.g. file vectorization) pass None and
            # must not wipe an in-flight transcription's service configuration.
            updated = False
            silo = existing.silo
            if silo is not None:
                PlaygroundMediaService._ensure_media_services_active(
                    db,
                    app_id,
                    transcription_service_id
                    if transcription_service_id not in (None, silo.transcription_service_id) else None,
                    video_ai_service_id
                    if video_ai_service_id not in (None, silo.video_ai_service_id) else None,
                    None,
                )
            if silo is not None and (transcription_service_id is not None or video_ai_service_id is not None):
                new_t = transcription_service_id or silo.transcription_service_id
                new_v = video_ai_service_id or silo.video_ai_service_id
                if (new_t, new_v) != (silo.transcription_service_id, silo.video_ai_service_id):
                    # Ownership (app or system) and supports_video are validated here; the ids
                    # come from the request form, so they must not be assigned unchecked.
                    SiloService.apply_media_services(silo, new_t, new_v, app_id, db)
                    updated = True
            if updated:
                db.commit()
                logger.info(
                    "Updated temp playground repo %s media config "
                    "(transcription=%s, video=%s)",
                    existing.repository_id,
                    transcription_service_id,
                    video_ai_service_id,
                )
            return existing

    @staticmethod
    def _session_is_live(app_id: int, agent_id: int, session_id: str, db: Session) -> bool:
        """Whether a temp repository may still be created for this session (checked under the creation lock).

        For the hidden App Chat agent the conversation must still exist with THIS session id (a delete or a reset
        rotates it), otherwise the new repository would be unreachable and never cleaned. Other agents' sessions are
        not provably tied to a conversation row (marketplace / API flows), so they are not checked.
        """
        from models.conversation import Conversation

        kind = db.query(Agent.kind).filter(Agent.agent_id == agent_id, Agent.app_id == app_id).scalar()
        if kind != "internal_chat":
            return True
        return db.query(Conversation.conversation_id).filter(
            Conversation.agent_id == agent_id, Conversation.session_id == session_id
        ).first() is not None

    @staticmethod
    def _create_temp_repository(
        app_id: int,
        agent_id: int,
        session_id: str,
        db: Session,
        transcription_service_id: Optional[int],
        video_ai_service_id: Optional[int],
        embedding_service_id: Optional[int],
    ) -> Repository:
        """Create the temp repository + silo (call under ``_temp_repo_creation_lock``, after a miss)."""
        # Resolve embedding service: explicit request value > the agent's
        # configured media embedding service. There is NO arbitrary app/system
        # fallback — the embedding service is required on the agent so media is
        # never vectorized with a wrong/misconfigured model.
        if not embedding_service_id:
            agent = db.query(Agent).filter(Agent.agent_id == agent_id).first()
            embedding_service_id = getattr(agent, "media_embedding_service_id", None)
        if not embedding_service_id:
            raise ValueError(
                "No media embedding service configured for this agent. Set it in "
                "the agent's Media Processing configuration before uploading media."
            )

        PlaygroundMediaService._ensure_media_services_active(
            db, app_id, transcription_service_id, video_ai_service_id, embedding_service_id
        )

        repo = Repository(
            name=_temp_repo_name(agent_id, session_id),
            type=PLAYGROUND_MEDIA_REPO_TYPE,
            status="active",
            app_id=app_id,
        )

        created = RepositoryService.create_repository(
            repository=repo,
            embedding_service_id=embedding_service_id,
            db=db,
            transcription_service_id=transcription_service_id,
            video_ai_service_id=video_ai_service_id,
        )
        logger.info(
            "Created temp playground repo %s (silo %s) for agent %s session %s",
            created.repository_id,
            created.silo_id,
            agent_id,
            session_id,
        )
        return created

    @staticmethod
    async def upload_media_files(
        app_id: int,
        agent_id: int,
        session_id: str,
        files: List[UploadFile],
        db: Session,
        background_tasks: BackgroundTasks,
        transcription_service_id: Optional[int] = None,
        video_ai_service_id: Optional[int] = None,
        embedding_service_id: Optional[int] = None,
        forced_language: Optional[str] = None,
        chunk_min_duration: Optional[int] = None,
        chunk_max_duration: Optional[int] = None,
        chunk_overlap: Optional[int] = None,
    ) -> Dict[str, Any]:
        
        cfg = PlaygroundMediaService._resolve_media_config(
            agent_id,
            db,
            transcription_service_id,
            video_ai_service_id,
            forced_language,
            chunk_min_duration,
            chunk_max_duration,
            chunk_overlap,
        )

        repo = PlaygroundMediaService.get_or_create_temp_repository(
            app_id,
            agent_id,
            session_id,
            db,
            transcription_service_id=cfg["transcription_service_id"],
            video_ai_service_id=cfg["video_ai_service_id"],
            embedding_service_id=embedding_service_id,
        )

        created_media, failed_files = await MediaService.upload_media_files(
            repository_id=repo.repository_id,
            files=files,
            folder_id=None,
            db=db,
            background_tasks=background_tasks,
            user_context=None,
            forced_language=cfg["forced_language"],
            chunk_min_duration=cfg["chunk_min_duration"],
            chunk_max_duration=cfg["chunk_max_duration"],
            chunk_overlap=cfg["chunk_overlap"],
        )

        return {
            "repository_id": repo.repository_id,
            "silo_id": repo.silo_id,
            "created_media": created_media,
            "failed_files": failed_files,
        }

    @staticmethod
    async def upload_youtube(
        app_id: int,
        agent_id: int,
        session_id: str,
        url: str,
        db: Session,
        background_tasks: BackgroundTasks,
        transcription_service_id: Optional[int] = None,
        video_ai_service_id: Optional[int] = None,
        embedding_service_id: Optional[int] = None,
        forced_language: Optional[str] = None,
        chunk_min_duration: Optional[int] = None,
        chunk_max_duration: Optional[int] = None,
        chunk_overlap: Optional[int] = None,
    ) -> Dict[str, Any]:
        """Add a YouTube URL to a temp playground repository."""
        cfg = PlaygroundMediaService._resolve_media_config(
            agent_id,
            db,
            transcription_service_id,
            video_ai_service_id,
            forced_language,
            chunk_min_duration,
            chunk_max_duration,
            chunk_overlap,
        )

        repo = PlaygroundMediaService.get_or_create_temp_repository(
            app_id,
            agent_id,
            session_id,
            db,
            transcription_service_id=cfg["transcription_service_id"],
            video_ai_service_id=cfg["video_ai_service_id"],
            embedding_service_id=embedding_service_id,
        )

        media = await MediaService.create_media_from_youtube(
            url=url,
            repository_id=repo.repository_id,
            folder_id=None,
            db=db,
            background_tasks=background_tasks,
            forced_language=cfg["forced_language"],
            chunk_min_duration=cfg["chunk_min_duration"],
            chunk_max_duration=cfg["chunk_max_duration"],
            chunk_overlap=cfg["chunk_overlap"],
        )

        return {
            "repository_id": repo.repository_id,
            "silo_id": repo.silo_id,
            "media": media,
        }

    @staticmethod
    def list_media(
        app_id: int,
        agent_id: int,
        session_id: str,
        db: Session,
    ) -> List[Dict[str, Any]]:
        """List media items in the temp playground repository."""
        repo = PlaygroundMediaService.get_temp_repository(
            app_id, agent_id, session_id, db
        )
        if not repo:
            return []

        media_items = db.query(Media).filter(
            Media.repository_id == repo.repository_id
        ).all()

        AUDIO_EXTENSIONS = {'.mp3', '.wav', '.m4a', '.ogg', '.flac', '.aac', '.wma'}

        def _media_type(media: Media) -> str:
            """Return 'audio' or 'video' based on file name or source type."""
            if media.source_type == 'youtube':
                return 'video'
            name = (media.name or media.file_path or '').lower()
            ext = name[name.rfind('.'):] if '.' in name else ''
            return 'audio' if ext in AUDIO_EXTENSIONS else 'video'

        return [
            {
                "media_id": m.media_id,
                "name": m.name,
                "status": m.status,
                "source_type": m.source_type,
                "media_type": _media_type(m),
                "duration": m.duration,
                "error_message": m.error_message,
            }
            for m in media_items
        ]

    @staticmethod
    def cleanup(
        app_id: int,
        agent_id: int,
        session_id: str,
        db: Session,
    ) -> bool:
        """Delete the temp playground repository, its silo, and all vector data."""
        repo = PlaygroundMediaService.get_temp_repository(
            app_id, agent_id, session_id, db
        )
        if not repo:
            return False

        logger.info(
            "Cleaning up playground media: repo %s, silo %s (agent %s, session %s)",
            repo.repository_id,
            repo.silo_id,
            agent_id,
            session_id,
        )
        # The caller deletes the conversation too: the user's files must go even if the vector store is down.
        RepositoryService.delete_repository(repo, db, keep_if_store_fails=False)

        return True

    @staticmethod
    def get_temp_silo_ids_for_agent(
        app_id: int,
        agent_id: int,
        session_id: Optional[str],
        db: Session,
    ) -> List[int]:
        """Return silo IDs from any temp playground repos for this agent/session.

        Used by agent execution to include temp media silos in retrieval.
        """
        if not session_id:
            return []

        repo = PlaygroundMediaService.get_temp_repository(
            app_id, agent_id, session_id, db
        )
        if repo and repo.silo_id:
            return [repo.silo_id]
        return []

    @staticmethod
    def _can_use_temp_silo(
        app_id: int,
        agent_id: int,
        session_id: str,
        db: Session,
        embedding_service_id: Optional[int],
    ) -> bool:
        """Whether the session has (or can create) a temp silo.

        The media embedding service is optional for non-conversational agents:
        without one (and no temp silo already created) documents are sent in
        full in the prompt instead of being retrieved via RAG.
        """
        if embedding_service_id:
            return True
        if PlaygroundMediaService.get_temp_repository(app_id, agent_id, session_id, db):
            return True
        agent = db.query(Agent).filter(Agent.agent_id == agent_id).first()
        return bool(getattr(agent, "media_embedding_service_id", None))

    @staticmethod
    def _index_file_documents(
        silo_id: int,
        abs_path: str,
        filename: str,
        base_metadata: dict,
        db: Session,
    ) -> bool:
        """Index a file with the proper loaders/chunking; False if it could not be indexed."""
        if not os.path.exists(abs_path):
            return False
        ext = os.path.splitext(filename)[1].lower()
        try:
            docs = SiloService.extract_documents_from_file(
                abs_path, ext, base_metadata, SiloService.indexing_config(silo_id, db)
            )
            if not docs:
                return False
            SiloService.index_multiple_content(
                silo_id,
                [{"content": d.page_content, "metadata": d.metadata} for d in docs],
                db,
            )
            return True
        except ServiceRetiredError:
            raise
        except Exception as exc:
            logger.warning(
                "File-based extraction failed for %s, falling back to content: %s",
                filename, exc,
            )
            return False

    @staticmethod
    def vectorize_uploaded_file(
        app_id: int,
        agent_id: int,
        session_id: str,
        file_id: str,
        filename: str,
        file_path: Optional[str],
        content: str,
        db: Session,
        embedding_service_id: Optional[int] = None,
    ) -> bool:
        """Vectorize a single file at upload time into the shared temp silo.

        Called immediately after a file is uploaded to the playground, so that
        vectorization happens once and the message hot path never re-processes it.

        Args:
            app_id: App ID.
            agent_id: Agent ID.
            session_id: Conversation session ID (e.g. ``conv_5_abc123``).
            file_id: Unique file identifier.
            filename: Original filename.
            file_path: Relative path to TMP_BASE_FOLDER (may be None).
            content: Pre-extracted text content (fallback if file_path unavailable).
            db: Database session.
            embedding_service_id: Optional explicit embedding service ID.

        Returns:
            True if file was successfully vectorized.
        """
        if not PlaygroundMediaService._can_use_temp_silo(
            app_id, agent_id, session_id, db, embedding_service_id
        ):
            logger.info(
                "Agent %s has no media embedding service; skipping vectorization of %s",
                agent_id,
                filename,
            )
            return False

        repo = PlaygroundMediaService.get_or_create_temp_repository(
            app_id, agent_id, session_id, db,
            embedding_service_id=embedding_service_id,
        )

        if not repo or not repo.silo_id:
            logger.warning("Could not create temp repository/silo for file vectorization")
            return False

        from utils.config import get_app_config
        from utils.path_safety import UnsafePathError, resolve_within

        app_config = get_app_config()
        tmp_base = app_config['TMP_BASE_FOLDER']

        base_metadata = {
            "file_id": file_id,
            "filename": filename,
            "source": "playground_upload",
        }

        try:
            stored_path = resolve_within(tmp_base, file_path) if file_path else None
        except UnsafePathError:
            stored_path = None
        docs_indexed = bool(stored_path) and PlaygroundMediaService._index_file_documents(
            repo.silo_id, stored_path, filename, base_metadata, db
        )

        # Fallback: use pre-extracted text content
        if not docs_indexed and content:
            SiloService.index_multiple_content(
                repo.silo_id,
                [{"content": content, "metadata": base_metadata}],
                db,
            )
            docs_indexed = True

        if docs_indexed:
            logger.info(
                "Vectorized file %s (%s) into silo %s at upload time",
                file_id, filename, repo.silo_id,
            )

        return docs_indexed
