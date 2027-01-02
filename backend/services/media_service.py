import asyncio
import os
from contextlib import nullcontext
from typing import Callable, List, Tuple, Optional
from fastapi import HTTPException, UploadFile, BackgroundTasks, status
from sqlalchemy.orm import Session
from sqlalchemy import and_
from models.media import Media
from utils.logger import get_logger
from utils.path_safety import UnsafePathError, repository_entry_path, resolve_within
from utils.repository_files import (
    audio_companion,
    free_name,
    move_new_file,
    place_new_file,
)

from repositories.media_repository import MediaRepository
from services.repository_storage import (
    FINISHED_MEDIA_STATUSES,
    check_folder_not_being_deleted,
    check_media_not_processing,
    check_media_path_fits,
    check_repository_is_free,
    names_in_use,
    remove_files,
    remove_unreferenced_files,
    removing_files_if_refused,
    repository_lock,
)
from services.silo_service import SiloService, remove_with_retries

REPO_BASE_FOLDER = os.path.abspath(os.getenv('REPO_BASE_FOLDER'))
DELETE_FAILED_MSG = "The video or audio file could not be deleted and is still listed. Try again"
logger = get_logger(__name__)

class MediaService:
    # Supported file extensions
    SUPPORTED_VIDEO_EXTENSIONS = {'.mp4', '.mov', '.avi', '.mkv', '.webm', '.flv', '.wmv', '.mpeg', '.mpg'}
    SUPPORTED_AUDIO_EXTENSIONS = {'.mp3', '.wav', '.m4a', '.aac', '.ogg', '.flac', '.wma'}

    @staticmethod
    def get_repository_media(repository_id: int, media_id: int, db: Session) -> Media:
        """Return a media item that belongs to ``repository_id``.

        Raises:
            HTTPException: 404 if the media does not exist or belongs to another repository.
        """
        media = MediaRepository.get_by_id(media_id, db)
        if not media or media.repository_id != repository_id:
            raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="Media not found")
        return media

    @staticmethod
    def _validate_folder_in_repository(folder_id: Optional[int], repository_id: int, db: Session) -> None:
        """Raise 404 if ``folder_id`` is set and does not belong to ``repository_id``."""
        if folder_id is None:
            return
        from services.folder_service import FolderService
        if not FolderService.validate_folder_access(folder_id, repository_id, db):
            raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="Folder not found")

    @staticmethod
    def list_media(
        repository_id: int,
        folder_id: Optional[int],
        db: Session,
    ) -> List[Media]:
        """List media for a repository with optional folder filtering."""
        return MediaRepository.list_by_repository_and_folder(
            repository_id=repository_id,
            folder_id=folder_id,
            db=db,
        )
    
    @staticmethod
    async def upload_media_files(
        repository_id: int,
        files: List[UploadFile],
        folder_id: Optional[int],
        db: Session,
        background_tasks: BackgroundTasks, 
        user_context,
        forced_language: Optional[str] = None,
        chunk_min_duration: Optional[int] = None,
        chunk_max_duration: Optional[int] = None,
        chunk_overlap: Optional[int] = None,
    ) -> Tuple[List[Media], List[dict]]:
        """
        Upload multiple media files
        
        Returns:
            Tuple of (created_media_list, failed_files_list)
        """
        # Convert 0 to None for root folder
        if folder_id == 0:
            folder_id = None
        MediaService._validate_folder_in_repository(folder_id, repository_id, db)

        created_media = []
        failed_files = []
        
        for file in files:
            try:
                media = await MediaService.create_media_from_file(
                    file=file,
                    repository_id=repository_id,
                    folder_id=folder_id,
                    db=db,
                    background_tasks=background_tasks, 
                    forced_language=forced_language,
                    chunk_min_duration=chunk_min_duration,
                    chunk_max_duration=chunk_max_duration,
                    chunk_overlap=chunk_overlap,
                )
                created_media.append(media)
            except Exception as e:
                logger.error(f"Failed to upload {file.filename}: {str(e)}")
                failed_files.append({
                    'filename': file.filename,
                    'error': e.detail if isinstance(e, HTTPException) else str(e)
                })
        
        return created_media, failed_files
    
    @staticmethod
    def move_media_to_folder(
    app_id: int,
    media_id: int,
    repository_id: int,
    new_folder_id: Optional[int],
    db: Session
    ) -> dict:
        """
        Move a media item to a different folder within the same repository.
        Updates file system location (media + audio), database record, and re-indexes in vector DB.

        No existing file is overwritten: a name already in use gets a numeric suffix.
        """
        # Convert 0 to None for root folder
        if new_folder_id == 0:
            new_folder_id = None

        # Child must belong to the repository (404, no existence oracle)
        MediaService.get_repository_media(repository_id, media_id, db)
        repository_path = os.path.join(REPO_BASE_FOLDER, str(repository_id))

        try:
            with repository_lock(db, repository_id):
                media = MediaService.get_repository_media(repository_id, media_id, db)
                MediaService._validate_folder_in_repository(new_folder_id, repository_id, db)
                check_folder_not_being_deleted(media.folder_id, db)
                check_media_not_processing([media])
                if not media.file_path:
                    raise ValueError(f"Could not determine current path for media {media_id}")
                old_media_path = MediaService._stored_media_path(repository_path, media)
                old_audio_path = audio_companion(old_media_path)

                if new_folder_id:
                    from services.folder_service import FolderService
                    folder_path = FolderService.get_folder_path(new_folder_id, db)
                    target_path = repository_entry_path(repository_path, folder_path)
                else:
                    target_path = os.path.realpath(repository_path)
                os.makedirs(target_path, exist_ok=True)

                used = names_in_use(db, repository_id, new_folder_id, target_path, exclude_media_id=media_id)
                is_taken = MediaService._media_name_taken(target_path, used)
                name = os.path.basename(old_media_path)
                new_files = []
                try:
                    if os.path.dirname(old_media_path) != target_path:
                        # The old files stay until the commit, so the row always has its file.
                        if os.path.isfile(old_media_path):
                            name = move_new_file(
                                old_media_path, target_path, name, keep_source=True, is_taken=is_taken
                            )
                            new_files.append(os.path.join(target_path, name))
                        else:
                            name = free_name(target_path, name, is_taken=is_taken)
                        if os.path.isfile(old_audio_path):
                            audio_name = audio_companion(name)
                            stored_audio = move_new_file(old_audio_path, target_path, audio_name, keep_source=True)
                            new_files.append(os.path.join(target_path, stored_audio))
                            if stored_audio != audio_name:
                                raise ValueError(f"{audio_name} appeared while moving media {media_id}")
                    new_media_path = os.path.join(target_path, name)
                    check_media_path_fits(new_media_path)
                    media.folder_id = new_folder_id
                    media.file_path = new_media_path
                    db.add(media)
                    db.flush()
                except Exception:
                    remove_files(new_files)
                    raise
                with removing_files_if_refused(new_files):
                    db.commit()
            logger.info(f"Updated media {media_id} folder_id to {new_folder_id}")

        except HTTPException:
            raise
        except UnsafePathError as e:
            from services.folder_service import UNSAFE_FOLDER_MSG
            logger.warning(f"Refused to move media {media_id}: {e}")
            raise HTTPException(status_code=status.HTTP_400_BAD_REQUEST, detail=UNSAFE_FOLDER_MSG) from e
        except Exception as e:
            logger.error(f"Error moving media {media_id}: {str(e)}")
            raise ValueError(f"Failed to move media: {str(e)}")

        if new_files:
            remove_unreferenced_files(
                db, repository_id, repository_path, lambda: [old_media_path, old_audio_path]
            )

        # Update metadata in vector database. The move is already committed.
        try:
            SiloService.update_media_metadata(media, db)
        except Exception as e:
            logger.warning(f"Media {media_id} was moved, but its search metadata was not updated: {e}")

        return {
            "success": True,
            "message": "Media moved successfully",
            "media_id": media_id,
            "new_folder_id": new_folder_id,
            "new_path": new_media_path
        }

    @staticmethod
    def _media_name_taken(directory: str, used: set):
        """A media name is free only if the name of its extracted audio is free too."""
        def is_taken(name: str) -> bool:
            audio = audio_companion(name)
            return name in used or audio in used or os.path.lexists(os.path.join(directory, audio))

        return is_taken

    @staticmethod
    def delete_media(
        media_id: int,
        app_id: int,
        repository_id: int,
        db: Session
    ) -> bool:
        """Delete a repository's media item.

        Raises:
            HTTPException: 404 media not found, 409 repository busy, 500 it could not be deleted.
        """

        logger.info(f"Delete media service called - app_id: {app_id}, repository_id: {repository_id}, media_id: {media_id}")
        
        media = MediaService.get_repository_media(repository_id, media_id, db)
        if not MediaService.delete_media_item(media, db):
            MediaService.get_repository_media(repository_id, media_id, db)  # 404 if it is gone
            raise HTTPException(status_code=status.HTTP_500_INTERNAL_SERVER_ERROR, detail=DELETE_FAILED_MSG)
        return True

    @staticmethod
    def delete_media_item(
        media: Media, db: Session, *, before_row_removal: Optional[Callable[[], None]] = None
    ) -> bool:
        """Remove a media item's vectors, row and files, in that order. It may still be being processed.

        A repository's media is deleted under its lock, and the video and audio files are removed after the
        commit, only if no other row points at them. ``before_row_removal`` is called under that lock; an
        HTTPException it raises keeps the item.

        Returns:
            False if it could not be deleted: the item is kept and the deletion can be repeated.

        Raises:
            HTTPException: 409 if the repository stays busy.
        """
        media_id, repository_id = media.media_id, media.repository_id
        try:
            if repository_id:
                # A busy repository is refused here, while the media is still searchable.
                check_repository_is_free(db, repository_id)
            # Release the session for the vector call, keeping the media's values readable.
            db.refresh(media)
            finished = media.status in FINISHED_MEDIA_STATUSES
            db.expunge(media)
            db.commit()

            # Vectors first, then the row
            SiloService.delete_media(media)
            logger.info(f"Media {media_id} deleted from silo")

            if repository_id:
                MediaService._delete_repository_media(media_id, repository_id, db, before_row_removal)
            else:
                MediaService._delete_silo_media(media, db)
            if not finished:
                # Its task may have written chunks between the removal above and the commit of the row.
                remove_with_retries(
                    lambda: SiloService.delete_media(media),
                    f"Media {media_id} is deleted, but chunks of it may remain",
                )
            return True

        except HTTPException:
            raise
        except Exception as e:
            logger.error(f"Error deleting media {media_id}: {str(e)}")
            MediaRepository.rollback(db)
            return False

    @staticmethod
    def _delete_repository_media(
        media_id: int, repository_id: int, db: Session, before_row_removal: Optional[Callable[[], None]]
    ) -> None:
        repository_path = os.path.join(REPO_BASE_FOLDER, str(repository_id))
        with repository_lock(db, repository_id):
            # Read again: a move may have changed its path while we waited.
            media = MediaRepository.get_by_id(media_id, db)
            if not media:
                return
            if before_row_removal:
                before_row_removal()
            paths = []
            if media.file_path:
                try:
                    path = MediaService._stored_media_path(repository_path, media)
                    paths = [path, audio_companion(path)]
                except HTTPException:
                    pass  # logged: the row can still be deleted, its file is not touched
            MediaRepository.delete(media, db)
            MediaRepository.commit(db)
        logger.info(f"Media {media_id} deleted from database")
        remove_unreferenced_files(db, repository_id, repository_path, lambda: paths)

    @staticmethod
    def _delete_silo_media(media: Media, db: Session) -> None:
        """Media sent straight to a silo has its own directory, which no repository operation touches."""
        media_id, file_path = media.media_id, media.file_path  # read before the row is gone
        MediaRepository.delete(media, db)
        MediaRepository.commit(db)
        logger.info(f"Media {media_id} deleted from database")
        if file_path:
            remove_files([file_path, audio_companion(file_path)])

    @staticmethod
    def _stored_media_path(repository_path: str, media: Media) -> str:
        """Resolved path of a repository media's file.

        Raises:
            HTTPException: 400 if the stored path leads outside the repository.
        """
        try:
            return resolve_within(repository_path, media.file_path)
        except UnsafePathError as exc:
            from services.resource_service import UNSAFE_FILE_MSG
            logger.warning(f"Unsafe stored path of media {media.media_id}: {exc}")
            raise HTTPException(status_code=status.HTTP_400_BAD_REQUEST, detail=UNSAFE_FILE_MSG) from exc


    @staticmethod
    async def create_media_from_file(
        file: UploadFile,
        repository_id: int,
        folder_id: Optional[int],
        db: Session,
        background_tasks: BackgroundTasks,
        forced_language: Optional[str] = None,
        chunk_min_duration: Optional[int] = None,
        chunk_max_duration: Optional[int] = None,
        chunk_overlap: Optional[int] = None,
    ) -> Media:
        """Create media from a file uploaded to a repository."""
        return await MediaService._create_upload(
            file, db, background_tasks,
            silo_id=MediaService._repository_silo_id(repository_id, db),
            repository_id=repository_id, folder_id=folder_id,
            forced_language=forced_language, chunk_min_duration=chunk_min_duration,
            chunk_max_duration=chunk_max_duration, chunk_overlap=chunk_overlap,
        )

    @staticmethod
    async def create_silo_media_from_file(
        file: UploadFile,
        silo,
        db: Session,
        background_tasks: BackgroundTasks,
        metadata: Optional[dict] = None,
        forced_language: Optional[str] = None,
        chunk_min_duration: Optional[int] = None,
        chunk_max_duration: Optional[int] = None,
        chunk_overlap: Optional[int] = None,
    ) -> Media:
        """Index a video/audio file straight into a silo (no repository), asynchronously."""
        MediaService.check_silo_accepts_media(silo)
        return await MediaService._create_upload(
            file, db, background_tasks,
            silo_id=silo.silo_id, repository_id=None, folder_id=None, custom_metadata=metadata or None,
            forced_language=forced_language, chunk_min_duration=chunk_min_duration,
            chunk_max_duration=chunk_max_duration, chunk_overlap=chunk_overlap,
        )

    @staticmethod
    def is_media_filename(filename: Optional[str]) -> bool:
        ext = os.path.splitext(filename or "")[1].lower()
        return ext in (MediaService.SUPPORTED_VIDEO_EXTENSIONS | MediaService.SUPPORTED_AUDIO_EXTENSIONS)

    @staticmethod
    def check_silo_accepts_media(silo) -> None:
        """Media needs an embedding service to index and a transcription service to transcribe."""
        if not silo.embedding_service_id:
            raise ValueError(f"Silo {silo.silo_id} has no embedding service configured")
        if not silo.transcription_service_id:
            raise ValueError(
                f"Silo {silo.silo_id} has no transcription service configured; "
                "set transcription_service_id on the silo to index video or audio"
            )

    @staticmethod
    def _repository_silo_id(repository_id: int, db: Session) -> int:
        from models.repository import Repository
        silo_id = db.query(Repository.silo_id).filter(Repository.repository_id == repository_id).scalar()
        if silo_id is None:
            raise ValueError(f"Repository {repository_id} not found")
        return silo_id

    @staticmethod
    async def _create_upload(
        file: UploadFile,
        db: Session,
        background_tasks: BackgroundTasks,
        *,
        silo_id: int,
        repository_id: Optional[int],
        folder_id: Optional[int],
        custom_metadata: Optional[dict] = None,
        forced_language: Optional[str] = None,
        chunk_min_duration: Optional[int] = None,
        chunk_max_duration: Optional[int] = None,
        chunk_overlap: Optional[int] = None,
    ) -> Media:
        file_extension = os.path.splitext(file.filename)[1].lower()

        # Validate extension
        if not MediaService.is_media_filename(file.filename):
            raise ValueError(f"Unsupported file type: {file_extension}")

        # Create media record
        name = os.path.splitext(file.filename)[0]
        media = Media(
            name=name,
            silo_id=silo_id,
            repository_id=repository_id,
            folder_id=folder_id,
            source_type='upload',
            status='pending',
            custom_metadata=custom_metadata,
            forced_language=forced_language,
            chunk_min_duration=chunk_min_duration,
            chunk_max_duration=chunk_max_duration,
            chunk_overlap=chunk_overlap
        )

        # Read before locking: the repository lock is never held across an await.
        content = await file.read()
        # In a worker thread: waiting for the lock blocks. The session is not used meanwhile.
        await asyncio.to_thread(MediaService._store_upload, media, file_extension, content, db)

        # Schedule background task
        from tasks.media_tasks import process_media_task_sync
        background_tasks.add_task(process_media_task_sync, media.media_id)

        logger.info(f"Created media {media.media_id} from file upload: {file.filename}")
        return media

    @staticmethod
    def _store_upload(media: Media, extension: str, content: bytes, db: Session) -> None:
        """Save a new media row and its file, never overwriting an existing one."""
        from tasks.media_tasks import media_storage_folder

        repository_id = media.repository_id
        # Silo media has its own directory, which no folder operation touches.
        lock = repository_lock(db, repository_id) if repository_id else nullcontext()
        with lock:
            file_path = None
            try:
                db.add(media)
                db.flush()  # Get media_id without committing

                media_folder = media_storage_folder(media)
                os.makedirs(media_folder, exist_ok=True)
                used = names_in_use(db, repository_id, None, media_folder) if repository_id else set()
                file_name = place_new_file(
                    media_folder,
                    f"{media.media_id}{extension}",
                    lambda output: output.write(content),
                    is_taken=MediaService._media_name_taken(media_folder, used),
                )
                file_path = os.path.join(media_folder, file_name)

                media.file_path = file_path
                db.flush()
            except Exception:
                if file_path:
                    remove_files([file_path])
                db.rollback()
                raise
            with removing_files_if_refused([file_path]):
                db.commit()
        db.refresh(media)

    @staticmethod
    async def create_media_from_youtube(
        url: str,
        repository_id: int,
        folder_id: Optional[int],
        db: Session,
        background_tasks: BackgroundTasks,
        forced_language: Optional[str] = None,
        chunk_min_duration: Optional[int] = None,
        chunk_max_duration: Optional[int] = None,
        chunk_overlap: Optional[int] = None,
    ) -> Media:
        """Create media from a YouTube URL in a repository."""
        # Convert 0 to None for root folder
        if folder_id == 0:
            folder_id = None
        # In a worker thread: waiting for the lock blocks. The session is not used meanwhile.
        return await asyncio.to_thread(
            MediaService._create_youtube,
            url, db, background_tasks,
            silo_id=MediaService._repository_silo_id(repository_id, db),
            repository_id=repository_id, folder_id=folder_id,
            forced_language=forced_language, chunk_min_duration=chunk_min_duration,
            chunk_max_duration=chunk_max_duration, chunk_overlap=chunk_overlap,
        )

    @staticmethod
    async def create_silo_media_from_youtube(
        url: str,
        silo,
        db: Session,
        background_tasks: BackgroundTasks,
        metadata: Optional[dict] = None,
        forced_language: Optional[str] = None,
        chunk_min_duration: Optional[int] = None,
        chunk_max_duration: Optional[int] = None,
        chunk_overlap: Optional[int] = None,
    ) -> Media:
        """Index a YouTube video straight into a silo (no repository), asynchronously."""
        MediaService.check_silo_accepts_media(silo)
        return await asyncio.to_thread(
            MediaService._create_youtube,
            url, db, background_tasks,
            silo_id=silo.silo_id, repository_id=None, folder_id=None, custom_metadata=metadata or None,
            forced_language=forced_language, chunk_min_duration=chunk_min_duration,
            chunk_max_duration=chunk_max_duration, chunk_overlap=chunk_overlap,
        )

    @staticmethod
    def _create_youtube(
        url: str,
        db: Session,
        background_tasks: BackgroundTasks,
        *,
        silo_id: int,
        repository_id: Optional[int],
        folder_id: Optional[int],
        custom_metadata: Optional[dict] = None,
        forced_language: Optional[str] = None,
        chunk_min_duration: Optional[int] = None,
        chunk_max_duration: Optional[int] = None,
        chunk_overlap: Optional[int] = None,
    ) -> Media:
        import re

        # Validate YouTube URL
        youtube_regex = r'(https?://)?(www\.)?(youtube\.com|youtu\.be)/.+'
        if not re.match(youtube_regex, url):
            raise ValueError("Invalid YouTube URL")

        # Extract video title (basic extraction from URL)
        name = f"YouTube: {url.split('/')[-1][:30]}"

        media = Media(
            name=name,
            silo_id=silo_id,
            repository_id=repository_id,
            folder_id=folder_id,
            source_type='youtube',
            source_url=url,
            status='pending',
            custom_metadata=custom_metadata,
            forced_language=forced_language,
            chunk_min_duration=chunk_min_duration,
            chunk_max_duration=chunk_max_duration,
            chunk_overlap=chunk_overlap
        )

        lock = repository_lock(db, repository_id) if repository_id else nullcontext()
        with lock:
            # Under the lock: a folder that was deleted meanwhile takes no new media.
            if repository_id:
                MediaService._validate_folder_in_repository(folder_id, repository_id, db)
            # Check for duplicate URL in the same repository (or, without one, the same silo)
            scope = (Media.repository_id == repository_id) if repository_id else (Media.silo_id == silo_id)
            existing_media = db.query(Media).filter(
                and_(scope, Media.source_url == url, Media.source_type == 'youtube')
            ).first()
            if existing_media:
                where = "repository" if repository_id else "silo"
                raise ValueError(
                    f"This YouTube URL already exists in this {where} (Media ID: {existing_media.media_id})"
                )
            db.add(media)
            db.commit()
        db.refresh(media)

        # Schedule background task
        from tasks.media_tasks import process_media_task_sync
        background_tasks.add_task(process_media_task_sync, media.media_id)

        logger.info(f"Created media {media.media_id} from YouTube URL: {url}")
        return media