from models.media import Media
from db.database import SessionLocal
from services.transcription_service import TranscriptionService
from services.silo_service import SiloService, remove_with_retries
from services.video_analysis_service import VideoAnalysisService
from services.folder_service import FolderService
from services.repository_storage import remove_files, remove_unreferenced_files
from services.service_health_service import ServiceHealthService
from models.ai_service import AIService
from models.embedding_service import EmbeddingService
from utils.logger import get_logger
from utils.provider_errors import ProviderError, classify_provider_error
from utils.repository_files import audio_companion, move_new_file, staging_directory
from utils.service_lifecycle import (
    SERVICE_KIND_AI,
    SERVICE_KIND_EMBEDDING,
    ServiceRetiredError,
    ensure_service_active,
    service_call_context,
)
import json
from sqlalchemy import select
from sqlalchemy.orm import Session
from contextlib import ExitStack
import os
import subprocess
import yt_dlp
from pydub import AudioSegment
from datetime import datetime

REPO_BASE_FOLDER = os.path.abspath(os.getenv('REPO_BASE_FOLDER'))
logger = get_logger(__name__)


class MediaStepError(Exception):
    """A pipeline step failed; the message is the user-facing reason stored on the media."""


def _is_retired_failure(exc: BaseException) -> bool:
    """True when ``exc`` is, or was caused by, a ``ServiceRetiredError`` (already logged once)."""
    seen = set()
    current: BaseException | None = exc
    while current is not None and id(current) not in seen:
        if isinstance(current, ServiceRetiredError):
            return True
        seen.add(id(current))
        current = current.__cause__ or current.__context__
    return False


def _provider_failure(exc: Exception, model, service, step: str, service_kind: str) -> ProviderError:
    """Classify a failed call to ``service`` and record it on the service when it needs action."""
    label = f"{service_kind} '{service.name}'" if service is not None else service_kind
    error = classify_provider_error(exc, label, step=step)
    ServiceHealthService.record_failure(model, service, error)
    return error


def media_storage_folder(media: Media) -> str:
    """Folder for a media item's files: its repository's folder, or the silo's media folder."""
    if media.repository_id:
        return os.path.join(REPO_BASE_FOLDER, str(media.repository_id))
    return os.path.join(REPO_BASE_FOLDER, "silo_media", str(media.silo_id))

def _media_deleted(db: Session, media_id: int) -> bool:
    """Ask the database again: a media item can be deleted while it is processed."""
    return db.scalar(select(Media.media_id).where(Media.media_id == media_id)) is None


def _media_folder_location(db: Session, media: Media) -> tuple:
    """Folder id and path of a media item as committed now."""
    db.expire_all()
    folder_path = FolderService.get_folder_path(media.folder_id, db) if media.folder_id else ""
    return media.folder_id, folder_path


def _discard_deleted_media(
    db: Session, media_id: int, silo_id: int, repository_id: int | None, created_files: list
) -> None:
    """Remove the chunks and files this task wrote for a media item that was deleted meanwhile. Never raises."""
    logger.info(f"Media {media_id} was deleted while it was being processed: removing what was written")
    remove_with_retries(
        lambda: SiloService.delete_media(Media(media_id=media_id, silo_id=silo_id)),
        f"Chunks of deleted media {media_id} may remain in silo {silo_id}",
    )
    paths = [os.path.realpath(path) for path in created_files]
    if repository_id:
        repository_dir = os.path.join(REPO_BASE_FOLDER, str(repository_id))
        remove_unreferenced_files(db, repository_id, repository_dir, lambda: paths)
    else:
        remove_files(paths)


def process_media_task_sync(media_id: int):
    """
    Process media: download (if YouTube), extract audio, transcribe, chunk, index
    
    Flow:
    1. Download video if YouTube source
    2. Extract and normalize audio
    3. Transcribe using Whisper
    4. Create chunks from transcription
    5. Index chunks in vector database
    6. Update media status

    A media item can be deleted at any point: the task then stops, and removes the chunks and files it wrote.
    """
    db = SessionLocal()
    call_context = ExitStack()
    silo_id = repository_id = None
    created_files = []  # by this task: nobody else knows about them if the item is deleted
    all_written = False
    
    try:
        # Fetch media
        media = db.query(Media).filter(Media.media_id == media_id).first()
        if not media:
            logger.error(f"Media {media_id} not found")
            return
        
        silo_id, repository_id = media.silo_id, media.repository_id
        logger.info(f"Starting processing for media {media_id} ({media.source_type})")
        
        # Media services are configured on the silo the media is indexed into
        # (set from the silo itself or from the repository that owns it).
        silo = media.silo
        call_context.enter_context(service_call_context(
            channel="media_task",
            app_id=getattr(silo, "app_id", None),
            resource_type="media",
            resource_id=media_id,
        ))
        effective_transcription_id = silo.transcription_service_id if silo else None
        effective_video_service_id = silo.video_ai_service_id if silo else None

        if not effective_transcription_id:
            raise ValueError(
                f"No transcription service configured on silo {media.silo_id}. "
                f"Configure one on the silo (or on the repository that owns it)."
            )

        # Fail before any download/transcription work when a needed service is already retired.
        if silo is not None:
            try:
                ensure_service_active(silo.embedding_service, SERVICE_KIND_EMBEDDING)
                ensure_service_active(silo.video_ai_service if effective_video_service_id else None, SERVICE_KIND_AI)
                ensure_service_active(
                    silo.transcription_service if effective_transcription_id else None, SERVICE_KIND_AI
                )
            except ServiceRetiredError as exc:
                raise MediaStepError(exc.message) from exc

        media_folder = os.path.dirname(media.file_path) if media.file_path else media_storage_folder(media)
        
        logger.info(
            f"Media {media_id} effective services — "
            f"transcription: {effective_transcription_id}, video: {effective_video_service_id}"
        )

        # Step 1: Download if YouTube
        if media.source_type == 'youtube':
            media.status = 'downloading'
            db.commit()
            
            file_path = _download_youtube(media.source_url, media_id, media_folder)
            created_files.append(file_path)
            media.file_path = file_path
            db.commit()
            
            logger.info(f"Downloaded YouTube video for media {media_id}")
        
        # Step 2: Extract audio
        media.status = 'processing'
        db.commit()

        if not _has_audio_stream(media.file_path):
            raise ValueError(
                "The uploaded file has no audio track. Upload a video or audio "
                "file that contains speech."
            )

        audio_path = _extract_audio(media.file_path, os.path.dirname(media.file_path))
        created_files.append(audio_path)
        logger.info(f"Extracted audio for media {media_id}: {audio_path}")
        
        # Step 3: Transcribe
        media.status = 'transcribing'
        db.commit()
        
        try:
            transcription = TranscriptionService.transcribe_audio(
                audio_path,
                language=media.forced_language,  # Use forced language if specified
                ai_service_id=effective_transcription_id,
                db=db
            )
        except Exception as e:
            error = _provider_failure(e, AIService, silo.transcription_service, "Transcription", "Transcription service")
            raise MediaStepError(error.message) from e
        ServiceHealthService.record_success(AIService, silo.transcription_service)
        
        # Update media with transcription metadata
        media.language = transcription['language']
        media.duration = float(transcription['duration'])
        db.commit()
        
        segments = transcription.get('segments') or []
        logger.info(
            f"Transcribed media {media_id}: {len(segments)} segments, "
            f"language: {transcription['language']}"
        )
        if not segments:
            raise ValueError(
                "No speech was detected in the audio. Make sure the file "
                "contains spoken words."
            )

        # Step 4: Create chunks with custom configuration
        chunks_data = TranscriptionService.create_chunks(
            segments,
            min_window=media.chunk_min_duration or 30,
            max_window=media.chunk_max_duration or 120,
            overlap=media.chunk_overlap or 0
        )

        logger.info(f"Created {len(chunks_data)} chunks (in-memory) for media {media_id}")
        logger.info(f"First chunk sample: {chunks_data[0] if chunks_data else 'NO CHUNKS'}")

        # Step 4b: Multimodal video analysis — only when the media actually
        # carries a video stream. A video service configured on the agent must
        # not trigger analysis of an audio-only file: the model then invents
        # "visual" descriptions that pollute retrieval with fiction.
        if effective_video_service_id and _has_video_stream(media.file_path):
            try:
                media.status = 'analyzing_video'
                db.commit()
                
                logger.info(f"Starting chunk-aligned multimodal video analysis for media {media_id}")
                visual_segments = VideoAnalysisService.analyze_video(
                    video_path=media.file_path,
                    ai_service_id=effective_video_service_id,
                    db=db,
                    chunks=chunks_data
                )
                
                logger.info(f"Video analysis returned {len(visual_segments)} visual segments for media {media_id}")
                
                # Split into separate audio and visual chunks with matching time ranges
                chunks_data = VideoAnalysisService.split_audio_visual_chunks(
                    chunks_data, visual_segments
                )

                media.processing_mode = 'multimodal'
                db.commit()
                ServiceHealthService.record_success(AIService, silo.video_ai_service)
                logger.info(f"Split into {len(chunks_data)} audio+visual chunks for media {media_id}")
                
            except Exception as e:
                if _is_retired_failure(e):
                    # A retired video service is a configuration decision, not a transient failure (AD-13).
                    error = _provider_failure(e, AIService, silo.video_ai_service, "Video analysis", "Video AI service")
                    raise MediaStepError(error.message) from e
                logger.warning(f"Video analysis failed for media {media_id}, continuing with audio-only chunks: {str(e)}")
                _provider_failure(e, AIService, silo.video_ai_service, "Video analysis", "Video AI service")
                media.processing_mode = 'basic'
                db.commit()
                # Don't fail the entire pipeline — continue with audio-only chunks

        # Step 5: Index chunks directly without creating DB rows
        media.status = 'indexing'
        db.commit()

        embedding_service = silo.embedding_service
        if embedding_service is None:
            # index_media_chunk would skip every chunk and the media would end "ready" with nothing indexed.
            raise MediaStepError("The silo has no embedding service configured.")
        # Only repository media can be in a folder.
        location = _media_folder_location(db, media) if repository_id else None
        try:
            for idx, chunk_data in enumerate(chunks_data):
                if _media_deleted(db, media_id):
                    break
                # Preserve chunk_index set by split_audio_visual_chunks so audio/visual
                # pairs from the same time window share the same index for retrieval correlation.
                chunk_data.setdefault('chunk_index', idx)
                SiloService.index_media_chunk(chunk_data, media, db)
        except Exception as e:
            error = _provider_failure(e, EmbeddingService, embedding_service, "Indexing", "Embedding service")
            raise MediaStepError(error.message) from e

        # A deletion may have removed the chunks before the last ones were written.
        if _media_deleted(db, media_id):
            _discard_deleted_media(db, media_id, silo_id, repository_id, created_files)
            return
        ServiceHealthService.record_success(EmbeddingService, embedding_service)

        logger.info(f"Indexed {len(chunks_data)} chunks for media {media_id}")
        
        if repository_id and _media_folder_location(db, media) != location:
            try:
                SiloService.update_media_metadata(Media(media_id=media_id))
            except Exception as e:
                logger.warning(f"Search metadata of media {media_id} was not updated: {e}")

        # Step 6: Mark as ready
        media.status = 'ready'
        media.processed_at = datetime.utcnow()
        db.commit()
        all_written = True

        # Media sent straight to a silo only feeds the vector store: like documents, nothing
        # else is kept (files and row). Repository media stays, the repository manages it.
        if media.repository_id is None:
            _discard_silo_media_files(media)
            db.delete(media)
            db.commit()
        
        logger.info(f"✅ Media {media_id} processed successfully")
        
    except Exception as e:
        # A failed commit or a lost connection leaves the session unusable, and ``is_active`` does not always
        # say so. Closing it drops what was not committed, and its next use starts afresh.
        try:
            db.close()
        except Exception as close_error:  # expected on a dead connection: the session is reset anyway
            logger.warning(f"Could not close the session of media {media_id}: {close_error}")
        try:
            # Not after all_written: the item then deletes its own row (silo media), and keeps its chunks.
            if silo_id is not None and not all_written and _media_deleted(db, media_id):
                _discard_deleted_media(db, media_id, silo_id, repository_id, created_files)
                return
        except Exception as check_error:
            logger.error(f"Could not check whether media {media_id} was deleted: {check_error}")
        if _is_retired_failure(e):
            # The blocked call was already logged once; the message is stored on the media below.
            logger.info(f"Media {media_id} not processed: a service it needs is retired")
        else:
            logger.error(f"❌ Error processing media {media_id}: {str(e)}")
        
        # Update status to error
        try:
            media = db.query(Media).filter(Media.media_id == media_id).first()
            if media:
                media.status = 'error'
                media.error_message = str(e)[:500]  # Limit error message length
                if media.repository_id is None:
                    # Keep only the row, so the caller can read the error; never the files.
                    _discard_silo_media_files(media)
                    media.file_path = None
                db.commit()
        except Exception as update_error:
            logger.error(f"Failed to update error status: {str(update_error)}")
        
    finally:
        call_context.close()
        db.close()

def _discard_silo_media_files(media: Media) -> None:
    """Delete a silo media item's file and extracted audio."""
    if not media.file_path:
        return
    for path in (media.file_path, audio_companion(media.file_path)):
        try:
            if os.path.exists(path):
                os.remove(path)
        except OSError as exc:
            logger.warning(f"Could not delete media file {path}: {exc}")


def _download_youtube(url: str, media_id: int, output_dir: str) -> str:
    """
    Download YouTube video using yt-dlp

    yt-dlp writes in a private directory, so it never adopts or replaces a file that is already in
    ``output_dir``. The video is then published under a free name whose extracted-audio name is free too.
    
    Args:
        url: YouTube URL
        media_id: Media ID for filename
        output_dir: Folder where the media's files live

    Returns:
        Path to downloaded video file
    """
    os.makedirs(output_dir, exist_ok=True)

    with staging_directory(output_dir, "download") as private:
        ydl_opts = {
            'format': 'bestvideo[ext=mp4]+bestaudio[ext=m4a]/best[ext=mp4]/best',
            'outtmpl': os.path.join(private, f"{media_id}.%(ext)s"),
            'quiet': False,
            'no_warnings': False,
            'merge_output_format': 'mp4',
        }

        try:
            with yt_dlp.YoutubeDL(ydl_opts) as ydl:
                info = ydl.extract_info(url, download=True)
                downloaded = ydl.prepare_filename(info)
        except Exception as e:
            raw = str(e)
            logger.error(f"Error downloading YouTube video: {raw}")
            raise ValueError(_youtube_download_error_message(raw)) from e

        # yt-dlp may add .mp4 extension
        if not os.path.exists(downloaded):
            downloaded = os.path.join(private, f"{media_id}.mp4")
        if not os.path.exists(downloaded):
            raise ValueError("Could not download the YouTube video: no file was produced")

        name = move_new_file(
            downloaded,
            output_dir,
            os.path.basename(downloaded),
            is_taken=lambda candidate: os.path.lexists(os.path.join(output_dir, audio_companion(candidate))),
        )

    actual_path = os.path.join(output_dir, name)
    logger.info(f"Downloaded YouTube video to: {actual_path}")
    return actual_path


def _youtube_download_error_message(raw: str) -> str:
    """Map a raw yt-dlp failure to a concise, user-actionable message."""
    low = raw.lower()
    if "403" in raw or "forbidden" in low or "sign in to confirm" in low:
        return (
            "YouTube is blocking downloads from this server. Download the video "
            "yourself and upload the file directly."
        )
    if "private video" in low:
        return "This YouTube video is private and cannot be downloaded."
    if any(s in low for s in ("video unavailable", "not available", "has been removed", "age-restricted")):
        return (
            "This YouTube video is unavailable (removed, region-locked, or "
            "age-restricted)."
        )
    if any(s in low for s in ("unsupported url", "is not a valid url", "not a valid url")):
        return "The provided URL is not a valid YouTube video URL."
    return f"Could not download the YouTube video: {raw[:200]}"


def _has_audio_stream(path: str) -> bool:
    """Return True if the media file contains at least one audio stream.

    Uses ffprobe (already required by pydub). On any probe failure it returns
    True so extraction still runs and surfaces the real error instead of a
    false "no audio" verdict.
    """
    try:
        result = subprocess.run(
            [
                "ffprobe", "-v", "error",
                "-select_streams", "a",
                "-show_entries", "stream=index",
                "-of", "json",
                path,
            ],
            capture_output=True,
            text=True,
            timeout=30,
        )
        streams = json.loads(result.stdout or "{}").get("streams", [])
        return len(streams) > 0
    except Exception as exc:
        logger.warning("Could not probe audio streams for %s: %s", path, exc)
        return True


def _has_video_stream(path: str) -> bool:
    """Return True if the file has a real video stream (not just cover art).

    Unlike the audio probe this fails closed: if ffprobe cannot confirm a
    video stream, skip video analysis rather than let the model invent
    "visual" descriptions for an audio-only file.
    """
    try:
        result = subprocess.run(
            [
                "ffprobe", "-v", "error",
                "-select_streams", "v",
                "-show_entries", "stream=codec_type,disposition",
                "-of", "json",
                path,
            ],
            capture_output=True,
            text=True,
            timeout=30,
        )
        streams = json.loads(result.stdout or "{}").get("streams", [])
        for stream in streams:
            if stream.get("codec_type") != "video":
                continue
            # An MP3/M4A cover image is exposed as a video stream too — skip it.
            if (stream.get("disposition") or {}).get("attached_pic") == 1:
                continue
            return True
        return False
    except Exception as exc:
        logger.warning("Could not probe video streams for %s: %s", path, exc)
        return False

def _extract_audio(video_path: str, output_dir: str) -> str:
    """
    Extract and normalize audio from video
    
    Args:
        video_path: Path to video file
        output_dir: Folder where the media's files live

    Returns:
        Path to normalized audio file (WAV, 16kHz, mono)
    """
    # Named after the media file (not the id), so move and delete find it when the file name has a suffix.
    audio_name = audio_companion(os.path.basename(video_path))
    
    try:
        # Load audio from video
        audio = AudioSegment.from_file(video_path)
        
        # Normalize to mono, 16kHz (optimal for Whisper)
        audio = audio.set_channels(1)  # Mono
        audio = audio.set_frame_rate(16000)  # 16kHz
        
        # Export as WAV, in a private directory: a file that already has the name is never replaced
        with staging_directory(output_dir, "audio") as private:
            staged = os.path.join(private, audio_name)
            audio.export(staged, format='wav')
            name = move_new_file(staged, output_dir, audio_name)
        audio_path = os.path.join(output_dir, name)
        
        logger.info(f"Extracted and normalized audio to: {audio_path}")
        return audio_path

    except IndexError as e:
        # pydub raises a bare "list index out of range" when the container has
        # no decodable audio stream. Surface something actionable instead.
        logger.error(f"Error extracting audio (no readable audio stream): {e}")
        raise ValueError(
            "The file's audio track could not be read. It may be missing, "
            "empty, or in an unsupported codec."
        ) from e
    except Exception as e:
        logger.error(f"Error extracting audio: {str(e)}")
        raise