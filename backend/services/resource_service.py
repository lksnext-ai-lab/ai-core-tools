from models.resource import Resource, RESOURCE_STATUS_INDEXED, RESOURCE_STATUS_NOT_INDEXED
from repositories.repository_repository import RepositoryRepository
from repositories.resource_repository import ResourceRepository
from services.folder_service import UNSAFE_FOLDER_MSG, FolderService
from services.repository_storage import (
    check_folder_not_being_deleted,
    check_repository_is_free,
    names_in_use,
    remove_files,
    remove_unreferenced_files,
    removing_files_if_refused,
    repository_lock,
    stored_path,
)
from typing import BinaryIO, Callable, List, Tuple, Optional
import os
import shutil
from services.silo_service import SiloService, remove_with_retries
from utils.logger import get_logger
from utils.path_safety import UnsafePathError, repository_entry_path, validate_path_name
from utils.repository_files import free_name, move_new_file, place_new_file, remove_if_present
from sqlalchemy.orm import Session
from fastapi import HTTPException, status, UploadFile

REPO_BASE_FOLDER = os.path.abspath(os.getenv('REPO_BASE_FOLDER'))
logger = get_logger(__name__)

UNSAFE_FILE_MSG = "The file has an invalid stored path, so it cannot be moved. You can delete it and upload it again"
_COPY_CHUNK_BYTES = 1024 * 1024
_MAX_NAME_CHARS = 255  # Resource.name
_DELETED_WHILE_INDEXING_MSG = "The file was deleted while it was being indexed"
DELETE_FAILED_MSG = "The file could not be deleted and is still in the repository. Try again"

class ResourceService:

    # Supported file extensions
    SUPPORTED_EXTENSIONS = {'.pdf', '.docx', '.txt', '.md'}


    @staticmethod
    def get_resources_by_repo_id(repository_id: int, db: Session) -> List[Resource]:
        """
        Get all resources by repository ID
        
        Args:
            repository_id: Repository ID
            db: Database session
            
        Returns:
            List of Resource instances
        """
        return ResourceRepository.get_by_repository_id(db, repository_id)
    
    @staticmethod
    def get_resource(resource_id: int, db: Session) -> Optional[Resource]:
        """
        Get a resource by its ID
        
        Args:
            resource_id: The ID of the resource
            db: Database session
            
        Returns:
            The Resource instance or None if not found
        """
        return ResourceRepository.get_by_id(db, resource_id)
    
    @staticmethod
    def get_repository_resource(repository_id: int, resource_id: int, db: Session) -> Resource:
        """Return a resource that belongs to ``repository_id``.

        Raises:
            HTTPException: 404 if the resource does not exist or belongs to another repository.
        """
        resource = ResourceService.get_resource(resource_id, db)
        if not resource or resource.repository_id != repository_id:
            raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="Resource not found")
        return resource

    @staticmethod
    def move_resource_to_folder(resource_id: int, repository_id: int, new_folder_id: Optional[int], db: Session) -> dict:
        """
        Move a resource to a different folder within the same repository.
        Updates file system location, database record, and re-indexes in vector DB.

        A file of the same name in the target folder is kept: the moved one gets a numeric suffix.
        
        Args:
            resource_id: ID of the resource to move
            repository_id: Repository ID (for validation)
            new_folder_id: New folder ID (None for root)
            db: Database session
            
        Returns:
            dict: Result with success status and updated resource info (``uri`` is the final file name)

        Raises:
            HTTPException: 404 unknown resource, 400 unsafe stored path, 409 repository busy.
        """
        # Child must belong to the repository (404, no existence oracle)
        ResourceService.get_repository_resource(repository_id, resource_id, db)
        repository_path = os.path.join(REPO_BASE_FOLDER, str(repository_id))

        try:
            with repository_lock(db, repository_id):
                # Read again: another request may have moved or deleted it while we waited.
                resource = ResourceService.get_repository_resource(repository_id, resource_id, db)
                if new_folder_id is not None:
                    if not FolderService.validate_folder_access(new_folder_id, repository_id, db):
                        raise ValueError(f"Folder {new_folder_id} does not belong to repository {repository_id}")

                old_uri, old_folder_id = resource.uri, resource.folder_id
                check_folder_not_being_deleted(old_folder_id, db)
                old_path = ResourceService.get_resource_file_path(resource_id, db)
                if not old_path:
                    raise HTTPException(status_code=status.HTTP_400_BAD_REQUEST, detail=UNSAFE_FILE_MSG)
                target_path, new_uri, new_copies = ResourceService._move_file_and_row(
                    resource, old_path, repository_path, new_folder_id, db
                )
            logger.info(f"Updated resource {resource_id} folder_id to {new_folder_id}")

        except HTTPException:
            raise
        except UnsafePathError as e:
            logger.warning(f"Refused to move resource {resource_id}: {e}")
            raise HTTPException(status_code=status.HTTP_400_BAD_REQUEST, detail=UNSAFE_FOLDER_MSG) from e
        except Exception as e:
            logger.error(f"Error moving resource {resource_id}: {str(e)}")
            raise ValueError(f"Failed to move resource: {str(e)}")

        if new_copies:
            # Kept when another row shares the old file.
            remove_unreferenced_files(
                db, repository_id, repository_path,
                lambda: [stored_path(db, repository_path, old_folder_id, old_uri)],
            )

        # Update metadata in vector database without re-indexing content. The move is already committed.
        try:
            SiloService.update_resource_metadata(resource, db)
        except Exception as e:
            logger.warning(f"Resource {resource_id} was moved, but its search metadata was not updated: {e}")

        return {
            "success": True,
            "message": "Resource moved successfully",
            "resource_id": resource_id,
            "new_folder_id": new_folder_id,
            "new_path": os.path.join(target_path, new_uri),
            "uri": new_uri,
        }

    @staticmethod
    def _move_file_and_row(
        resource: Resource, old_path: str, repository_path: str, new_folder_id: Optional[int], db: Session
    ) -> Tuple[str, str, List[str]]:
        """Give the resource a file in the new folder and commit the row. Call it holding the repository's lock.

        Returns:
            The target directory, the final file name and the files created (empty if none was needed).
        """
        repository_id, resource_id, old_uri = resource.repository_id, resource.resource_id, resource.uri
        if new_folder_id:
            folder_path = FolderService.get_folder_path(new_folder_id, db)
            target_path = repository_entry_path(repository_path, folder_path)
        else:
            target_path = os.path.realpath(repository_path)
        os.makedirs(target_path, exist_ok=True)

        new_uri = os.path.basename(old_uri)
        used = names_in_use(db, repository_id, new_folder_id, target_path, exclude_resource_id=resource_id)
        new_copies = []
        try:
            if os.path.dirname(old_path) != target_path:
                if os.path.isfile(old_path):
                    # The old name stays until the commit, so the row always has its file.
                    new_uri = move_new_file(
                        old_path, target_path, new_uri, keep_source=True, is_taken=used.__contains__
                    )
                    new_copies.append(os.path.join(target_path, new_uri))
                else:
                    new_uri = free_name(target_path, new_uri, is_taken=used.__contains__)
            if resource.name == os.path.splitext(os.path.basename(old_uri))[0]:
                resource.name = os.path.splitext(new_uri)[0]
            resource.uri = new_uri
            resource.folder_id = new_folder_id
            db.add(resource)
            db.flush()
        except Exception:
            remove_files(new_copies)
            raise
        with removing_files_if_refused(new_copies):
            db.commit()
        return target_path, new_uri, new_copies

    @staticmethod
    def delete_resource(
        resource_id: int,
        db: Session,
        *,
        sweep_late_chunks: bool = True,
        before_row_removal: Optional[Callable[[], None]] = None,
    ) -> bool:
        """
        Delete a resource completely (file, database record, and silo indexing)

        Search content goes first, then the row, then the file: a failure never leaves searchable content
        without a row, and can be repeated. Only the file in the resource's own folder is removed, and only if
        no other row points at it. A file stored without indexing has no search content: the vector store is not
        called for it, so one that is down does not block the deletion.
        
        Args:
            resource_id: The ID of the resource to delete
            db: Database session
            sweep_late_chunks: False if the caller removes, for several resources at once, the chunks that an
                indexing may have written meanwhile (``remove_late_chunks``).
            before_row_removal: Called under the repository lock; an HTTPException it raises keeps the resource.
            
        Returns:
            True if the resource is gone, False if it was not found or could not be deleted (it is kept).

        Raises:
            HTTPException: 409 if the repository stays busy.
        """
        resource = ResourceRepository.get_by_id(db, resource_id)
        if not resource:
            logger.warning(f"Resource {resource_id} not found for deletion")
            return False
        
        try:
            repository_id = resource.repository_id
            # A busy repository is refused here, while the resource is still searchable.
            check_repository_is_free(db, repository_id)
            # Its commit expired the row: read it again, another request may have deleted it meanwhile.
            resource = ResourceRepository.get_by_id(db, resource_id)
            if not resource:
                return True
            silo_id = RepositoryRepository.get_silo_id(db, repository_id)
            indexable = resource.status != RESOURCE_STATUS_NOT_INDEXED
            # Release the session: the vector call takes connections of its own.
            ResourceRepository.commit(db)

            # Vectors first, then the row
            if indexable:
                SiloService.delete_resource(resource_id, silo_id)
                logger.info(f"Resource {resource_id} deleted from silo")

            with repository_lock(db, repository_id):
                # Read again: a move may have changed its folder or name while we waited.
                resource = ResourceRepository.get_by_id(db, resource_id)
                if not resource:
                    return True  # another request deleted it while we waited
                if before_row_removal:
                    before_row_removal()
                folder_id, uri = resource.folder_id, resource.uri
                ResourceRepository.delete(db, resource)
                ResourceRepository.commit(db)
            logger.info(f"Resource {resource_id} deleted from database")

            repository_path = os.path.join(REPO_BASE_FOLDER, str(repository_id))
            remove_unreferenced_files(
                db, repository_id, repository_path,
                lambda: [stored_path(db, repository_path, folder_id, uri)],
            )
            if sweep_late_chunks and indexable:
                ResourceService.remove_late_chunks(resource_id, silo_id)
            return True

        except HTTPException:
            raise
        except Exception as e:
            logger.error(f"Error deleting resource {resource_id}: {str(e)}")
            ResourceRepository.rollback(db)
            return False
    
    @staticmethod
    def remove_late_chunks(resource_ids: int | list[int], silo_id: int) -> None:
        """Second removal, after the rows are gone: an indexing may have written chunks meanwhile. Never raises."""
        remove_with_retries(
            lambda: SiloService.delete_resource(resource_ids, silo_id),
            f"Resources {resource_ids} are deleted, but chunks of them may remain in silo {silo_id}",
        )

    @staticmethod
    def get_resource_file_path(resource_id: int, db: Session) -> Optional[str]:
        """
        Get the file path for a resource
        
        Args:
            resource_id: The ID of the resource
            db: Database session
            
        Returns:
            The full file path or None if resource not found
        """
        resource = ResourceService.get_resource(resource_id, db)
        if not resource:
            return None
        
        # Build path including folder structure
        repository_path = os.path.join(REPO_BASE_FOLDER, str(resource.repository_id))
        return stored_path(db, repository_path, resource.folder_id, resource.uri)
    
    @staticmethod
    def create_multiple_resources(files: List, repository_id: int, db: Session, custom_names: dict = None, folder_id: Optional[int] = None) -> Tuple[List[Resource], List[dict]]:
        """
        Create multiple resources from uploaded files

        No existing file is overwritten: a name already in use gets a numeric suffix, stored in ``uri``.
        The session holds no connection while the files are indexed.
        
        Args:
            files: List of uploaded files
            repository_id: The ID of the repository
            db: Database session
            custom_names: Dictionary mapping file indices to custom names (without extensions)
            folder_id: Optional folder ID to upload files to
            
        Returns:
            The created resources as they are after indexing, and the failed files (which include those
            deleted by another request before indexing ended)
            
        Raises:
            ValueError: If any file is invalid or missing
            HTTPException: 400 unsafe stored folder, 409 repository busy.
        """
        if not files:
            raise ValueError("No files provided")
        
        if custom_names is None:
            custom_names = {}

        repository_path = os.path.join(REPO_BASE_FOLDER, str(repository_id))
        created_resources = []
        created_paths = []
        failed_files = []

        with repository_lock(db, repository_id):
            target_path = ResourceService._upload_directory(repository_id, repository_path, folder_id, db)
            os.makedirs(target_path, exist_ok=True)
            used_names = names_in_use(db, repository_id, folder_id, target_path)

            try:
                for index, file in enumerate(files):
                    custom_name = custom_names.get(index)
                    result = ResourceService._process_single_file(
                        file, repository_id, target_path, custom_name, folder_id, db, used_names
                    )
                    if isinstance(result, Resource):
                        created_resources.append(result)
                        created_paths.append(os.path.join(target_path, result.uri))
                        logger.info(f"Resource {result.name} prepared for indexing")
                    else:
                        failed_files.append(result)

                # Read before the commit expires them: reloading would take a connection for the whole indexing.
                created = [(resource.resource_id, resource.uri) for resource in created_resources]
            except Exception as e:
                logger.error(f"Error preparing resources: {str(e)}")
                remove_files(created_paths)
                raise

            if created:
                with removing_files_if_refused(created_paths):
                    ResourceRepository.commit(db)
                logger.info(f"Successfully saved {len(created)} resources to database")

        # Outside the lock: indexing is slow and calls the embedding service.
        if created:
            ResourceService._index_resources([resource_id for resource_id, _ in created])
            # Indexing stored each outcome in its own session, and a file may have been deleted meanwhile.
            remaining = []
            for resource, (_, uri) in zip(created_resources, created):
                if ResourceRepository.reload(db, resource):
                    remaining.append(resource)
                else:
                    failed_files.append({'filename': uri, 'error': _DELETED_WHILE_INDEXING_MSG})
            created_resources = remaining

        if failed_files:
            logger.warning(f"Failed to process {len(failed_files)} files: {failed_files}")

        return created_resources, failed_files

    @staticmethod
    def _upload_directory(repository_id: int, repository_path: str, folder_id: Optional[int], db: Session) -> str:
        """Directory an upload goes to, after checking that the folder belongs to the repository."""
        if folder_id is None:
            return repository_path
        if not FolderService.validate_folder_access(folder_id, repository_id, db):
            logger.error(f"Folder {folder_id} does not belong to repository {repository_id}")
            raise ValueError(f"Folder {folder_id} does not belong to repository {repository_id}")
        try:
            return repository_entry_path(repository_path, FolderService.get_folder_path(folder_id, db))
        except UnsafePathError as exc:
            raise HTTPException(status_code=status.HTTP_400_BAD_REQUEST, detail=UNSAFE_FOLDER_MSG) from exc

    @staticmethod
    def _process_single_file(
        file, repository_id: int, target_path: str, custom_name: str = None, folder_id: Optional[int] = None,
        db: Session = None, used_names: Optional[set] = None,
    ):
        """
        Process a single file upload
        
        Args:
            file: The uploaded file
            repository_id: The ID of the repository
            target_path: The path to save the file
            custom_name: Custom name for the resource (without extension)
            folder_id: Optional folder ID
            db: Database session to use
            used_names: File names held by rows of the target folder
            
        Returns:
            Resource instance if successful, error dict if failed
        """
        if not file or not hasattr(file, 'filename') or file.filename == '':
            return {'filename': 'Unknown', 'error': 'Empty filename'}
            
            
        file_extension = os.path.splitext(file.filename)[1].lower()
        if file_extension not in ResourceService.SUPPORTED_EXTENSIONS:
            supported = ', '.join(ResourceService.SUPPORTED_EXTENSIONS)
            return {
                'filename': file.filename,
                'error': f"Unsupported file type: {file_extension}. Supported: {supported}"
            }
        
        # Use custom name if provided, otherwise use original filename
        custom_name = custom_name.strip() if custom_name else None
        save_filename = f"{custom_name}{file_extension}" if custom_name else file.filename

        try:
            validate_path_name(save_filename)
        except UnsafePathError as exc:
            return {'filename': file.filename, 'error': f"Invalid file name: {exc}"}

        try:
            # FastAPI's UploadFile wraps the stream in .file
            stream = getattr(file, 'file', file)
            if hasattr(stream, 'seek'):
                stream.seek(0)
            resource = ResourceService.place_resource(
                db,
                target_path,
                save_filename,
                lambda output: shutil.copyfileobj(stream, output, _COPY_CHUNK_BYTES),
                lambda stored_name: Resource(
                    name=(custom_name or os.path.splitext(stored_name)[0])[:_MAX_NAME_CHARS],
                    uri=stored_name,
                    repository_id=repository_id,
                    folder_id=folder_id,
                    type=file_extension  # Set the file type based on extension
                ),
                is_taken=(used_names or set()).__contains__,
            )
            resource.original_filename = file.filename  # not a column: only for the upload's answer
            return resource

        except Exception as e:
            logger.error(f"Error processing file {file.filename}: {str(e)}")
            return {'filename': file.filename, 'error': str(e)}

    @staticmethod
    def place_resource(
        db: Session,
        directory: str,
        desired_name: str,
        write: Callable[[BinaryIO], None],
        new_row: Callable[[str], Resource],
        *,
        is_taken: Callable[[str], bool],
    ) -> Resource:
        """Place a new file in ``directory`` and add its row (flushed, not committed).

        ``new_row`` makes the row for the file's final name. If the row cannot be added, the file is removed.
        See ``utils.repository_files.place_new_file`` for the other arguments.
        """
        stored_name = place_new_file(directory, desired_name, write, is_taken=is_taken)
        try:
            resource = new_row(stored_name)
            ResourceRepository.create(db, resource)
        except Exception:
            remove_if_present(os.path.join(directory, stored_name))  # ours alone: just created, without a row
            raise
        return resource

    @staticmethod
    def _index_resources(resource_ids: List[int]):
        # Failures are not raised: index_resource stores them on the resource (status/error_message),
        # the file is kept and can be reindexed once the cause (e.g. a revoked API key) is fixed.
        indexed_count = 0
        for resource_id in resource_ids:
            try:
                SiloService.index_resource(resource_id)
                indexed_count += 1
            except Exception as e:
                logger.error(f"Failed to index resource {resource_id}: {str(e)}")
        logger.info(f"Successfully indexed {indexed_count}/{len(resource_ids)} resources")

    @staticmethod
    def indexing_failures(resources: List[Resource]) -> List[dict]:
        """One ``{resource_id, filename, error}`` per resource that should have been indexed and was not.

        Files stored without indexing by design are not failures.

        index_resource stores the outcome in its own session: refresh ``resources`` first.
        """
        return [
            {
                'resource_id': r.resource_id,
                'filename': r.uri,
                'error': r.error_message or 'Indexing failed',
            }
            for r in resources
            if r.status not in (RESOURCE_STATUS_INDEXED, RESOURCE_STATUS_NOT_INDEXED)
        ]

    # ==================== ROUTER SERVICE METHODS ====================
    
    @staticmethod
    def upload_resources_to_repository(
        app_id: int,
        repository_id: int,
        files: List[UploadFile],
        db: Session,
        folder_id: Optional[int] = None
    ) -> dict:
        """
        Upload multiple resources to a repository - business logic from router
        
        Args:
            app_id: Application ID
            repository_id: Repository ID
            files: List of uploaded files
            db: Database session
            folder_id: Optional folder ID to upload files to
            
        Returns:
            Dictionary with upload results
            
        Raises:
            HTTPException: If validation fails or repository not found
        """
        logger.info(f"Upload resources service called - app_id: {app_id}, repository_id: {repository_id}, files_count: {len(files)}")
        
        if not files:
            logger.warning("No files provided in upload request")
            raise HTTPException(
                status_code=status.HTTP_400_BAD_REQUEST,
                detail="No files provided"
            )


        # Validate repository exists
        repo = ResourceRepository.get_repository_by_id(db, repository_id)
        if not repo:
            logger.error(f"Repository {repository_id} not found")
            raise HTTPException(
                status_code=status.HTTP_404_NOT_FOUND,
                detail="Repository not found"
            )
        
        logger.info(f"Repository {repository_id} found, processing {len(files)} files")
        
        # Process files using create_multiple_resources method
        created_resources, failed_files = ResourceService.create_multiple_resources(
            files, repository_id, db, folder_id=folder_id
        )
        
        indexing_failures = ResourceService.indexing_failures(created_resources)
        logger.info(
            f"Upload completed - {len(created_resources)} resources created, {len(failed_files)} failed, "
            f"{len(indexing_failures)} with indexing errors"
        )

        message = f"Successfully uploaded {len(created_resources)} files to repository {repository_id}"
        if indexing_failures:
            message = (
                f"Uploaded {len(created_resources)} files to repository {repository_id}, "
                f"but {len(indexing_failures)} could not be indexed"
            )
        return {
            "message": message,
            "created_resources": [
                {
                    "resource_id": r.resource_id,
                    "uri": r.uri,
                    "original_filename": r.original_filename,
                    "repository_id": r.repository_id,
                    "create_date": r.create_date,
                    "size": None,
                    "content_type": r.type or "unknown",
                    "status": r.status,
                    "error_message": r.error_message,
                } for r in created_resources
            ],
            "failed_files": failed_files,
            "indexing_failures": indexing_failures,
        }
    
    @staticmethod
    def delete_resource_from_repository(
        app_id: int,
        repository_id: int,
        resource_id: int,
        db: Session
    ) -> dict:
        """
        Delete a specific resource from a repository - business logic from router
        
        Args:
            app_id: Application ID
            repository_id: Repository ID
            resource_id: Resource ID to delete
            db: Database session
            
        Returns:
            Dictionary with deletion result
            
        Raises:
            HTTPException: 404 resource not found, 409 repository busy, 500 it could not be deleted.
        """
        logger.info(f"Delete resource service called - app_id: {app_id}, repository_id: {repository_id}, resource_id: {resource_id}")
        
        ResourceService.get_repository_resource(repository_id, resource_id, db)

        # Use delete_resource method with database session
        success = ResourceService.delete_resource(resource_id, db)
        if not success:
            ResourceService.get_repository_resource(repository_id, resource_id, db)  # 404 if it is gone
            raise HTTPException(status_code=status.HTTP_500_INTERNAL_SERVER_ERROR, detail=DELETE_FAILED_MSG)
        
        logger.info(f"Resource {resource_id} deleted successfully")
        return {"message": "Resource deleted successfully"}
    
    @staticmethod
    def download_resource_from_repository(
        app_id: int,
        repository_id: int,
        resource_id: int,
        user_id: str,
        db: Session
    ) -> tuple:
        """
        Download a specific resource from a repository - business logic from router
        
        Args:
            app_id: Application ID
            repository_id: Repository ID
            resource_id: Resource ID to download
            user_id: User ID for logging
            db: Database session
            
        Returns:
            Tuple containing (file_path, filename) for FileResponse
            
        Raises:
            HTTPException: If resource not found or file doesn't exist
        """
        logger.info(f"Download request - app_id: {app_id}, repository_id: {repository_id}, resource_id: {resource_id}, user_id: {user_id}")
        
        # Get resource using method with database session
        resource = ResourceService.get_repository_resource(repository_id, resource_id, db)
        
        logger.info(f"Resource found: {resource.name}, uri: {resource.uri}, repository_id: {resource.repository_id}")
        
        # Get file path using method with database session
        file_path = ResourceService.get_resource_file_path(resource_id, db)
        logger.info(f"File path: {file_path}")
        
        if not file_path:
            logger.error(f"No file path returned for resource {resource_id}")
            raise HTTPException(
                status_code=status.HTTP_404_NOT_FOUND,
                detail="File path not found"
            )
        
        if not os.path.exists(file_path):
            logger.error(f"File does not exist at path: {file_path}")
            raise HTTPException(
                status_code=status.HTTP_404_NOT_FOUND,
                detail="File not found on disk"
            )
        
        logger.info(f"File exists, returning file info for: {file_path}")
        
        return file_path, resource.uri 