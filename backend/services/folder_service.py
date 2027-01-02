from models.folder import Folder
from models.media import Media
from models.resource import Resource
from repositories.folder_repository import FolderRepository
from repositories.media_repository import MediaRepository
from repositories.repository_repository import RepositoryRepository
from repositories.resource_repository import ResourceRepository
from typing import List, Optional, Dict, Any, Tuple
from sqlalchemy.orm import Session
from fastapi import HTTPException, status
from utils.db_errors import commit_was_refused
from utils.logger import get_logger
from utils.path_safety import UnsafePathError, repository_entry_path, validate_path_name
import errno
import os
from time import monotonic

logger = get_logger(__name__)

# Constants
FOLDER_NOT_FOUND_MSG = "Folder not found"
UNSAFE_FOLDER_MSG = "The folder or one of its parents has an invalid name. Rename it and try again"
TARGET_EXISTS_MSG = "A file or folder with that name already exists on disk. Nothing was changed"
NESTED_FOLDER_MSG = (
    "Another folder keeps its files inside this one. Rename that folder first, or delete it if it is empty"
)
NAME_TOO_LONG_MSG = "The folder name is too long"
MAX_NAME_BYTES = 255
CONTENT_NOT_DELETED_MSG = (
    "Not everything in the folder could be deleted, so the folder was kept with what was left. Try again"
)
DELETION_TOO_SLOW_MSG = "Deleting the folder took too long and was stopped. Check what is left and try again"
CONTENT_ADDED_MSG = "Files were added to the folder while it was being deleted, so it was kept. Try again"


class _DeletionMark:
    """The mark of one deletion on its folder: while it is there, nothing can be moved out of the folder.

    The mark only counts deletions, so each one also times itself: its own part may have expired although
    another deletion has marked the folder since.
    """

    def __init__(self, folder_id: int, db: Session) -> None:
        self._folder_id = folder_id
        self._db = db

    def place(self) -> None:
        """Call under the repository lock, which commits."""
        self._last_sign = monotonic()
        FolderService._change_deletion_mark(self._folder_id, 1, self._db)

    def check(self) -> None:
        """Stop the deletion if its mark has expired: something may have been moved out meanwhile.

        Raises:
            HTTPException: 409.
        """
        if self._expired():
            self._stop()

    def renew(self) -> None:
        """Commit a new sign of life. Raises like :meth:`check`."""
        self.check()
        now = monotonic()
        if not FolderService._change_deletion_mark(self._folder_id, 0, self._db):
            self._stop()  # expired for the others only: the clock jumped, or the machine was suspended
        self._db.commit()
        self._last_sign = now

    def _stop(self) -> None:
        logger.error(f"The deletion of folder {self._folder_id} was too slow: its mark expired, so it stops")
        raise HTTPException(status_code=status.HTTP_409_CONFLICT, detail=DELETION_TOO_SLOW_MSG)

    def withdraw(self) -> None:
        """Take a deletion that failed off the mark, unless it expired: what is there is then not its own."""
        if not self._expired():
            FolderService._withdraw_deletion_mark(self._folder_id, self._db)

    def _expired(self) -> bool:
        from services.repository_storage import FOLDER_DELETION_MAX_SILENCE_SECONDS

        # A little earlier than for the others, who read a time in whole seconds.
        return monotonic() - self._last_sign > FOLDER_DELETION_MAX_SILENCE_SECONDS - 10


class FolderService:

    @staticmethod
    def _validated_name(name: str) -> str:
        """Stripped folder name; HTTP 400 when it could point outside its parent folder."""
        try:
            name = validate_path_name(name.strip())
        except UnsafePathError as exc:
            raise HTTPException(
                status_code=status.HTTP_400_BAD_REQUEST,
                detail=f"Invalid folder name: {exc}"
            ) from exc
        # The column holds 255 characters and a directory name 255 bytes; bytes are never fewer.
        if len(name.encode("utf-8", "surrogatepass")) > MAX_NAME_BYTES:
            raise HTTPException(status_code=status.HTTP_400_BAD_REQUEST, detail=NAME_TOO_LONG_MSG)
        return name

    @staticmethod
    def get_folder_by_id(folder_id: int, db: Session) -> Optional[Folder]:
        """
        Get a folder by its ID
        
        Args:
            folder_id: Folder ID
            db: Database session
            
        Returns:
            Folder instance or None if not found
        """
        return FolderRepository.get_by_id(db, folder_id)
    
    @staticmethod
    def get_root_folders(repository_id: int, db: Session) -> List[Folder]:
        """
        Get all root folders for a repository
        
        Args:
            repository_id: Repository ID
            db: Database session
            
        Returns:
            List of root Folder instances
        """
        return FolderRepository.get_by_repository_id(db, repository_id)

    @staticmethod
    def get_root_folders_with_counts(repository_id: int, db: Session) -> List[Dict[str, Any]]:
        """
        Get root folders plus subfolder/resource counts for list rendering.

        Args:
            repository_id: Repository ID
            db: Database session

        Returns:
            List of dictionaries with folder and count metadata
        """
        root_folders = FolderRepository.get_by_repository_id(db, repository_id)
        result = []

        for folder in root_folders:
            subfolder_count = len(FolderRepository.get_subfolders(db, folder.folder_id))
            resource_count = len(folder.resources)
            result.append(
                {
                    "folder": folder,
                    "subfolder_count": subfolder_count,
                    "resource_count": resource_count,
                }
            )

        return result
    
    @staticmethod
    def get_folder_tree(repository_id: int, db: Session) -> List[Dict[str, Any]]:
        """
        Get the complete folder tree structure for a repository
        
        Args:
            repository_id: Repository ID
            db: Database session
            
        Returns:
            List of folder dictionaries with nested subfolders
        """
        return FolderRepository.get_folder_tree(db, repository_id)
    
    @staticmethod
    def get_folder_path(folder_id: int, db: Session) -> str:
        """
        Get the full path from root to a folder
        
        Args:
            folder_id: Folder ID
            db: Database session
            
        Returns:
            Full path string (e.g., "docs/2024/reports")
        """
        return FolderRepository.get_folder_path(db, folder_id)
    
    @staticmethod
    def create_folder(
        repository_id: int, 
        name: str, 
        parent_folder_id: Optional[int], 
        db: Session
    ) -> Folder:
        """
        Create a new folder
        
        Args:
            repository_id: Repository ID
            name: Folder name
            parent_folder_id: Parent folder ID (None for root level)
            db: Database session
            
        Returns:
            Created Folder instance
            
        Raises:
            HTTPException: If validation fails
        """
        # Validate repository exists
        repository = RepositoryRepository.get_by_id(db, repository_id)
        if not repository:
            raise HTTPException(
                status_code=status.HTTP_404_NOT_FOUND,
                detail="Repository not found"
            )
        
        # Validate folder name
        if not name or not name.strip():
            raise HTTPException(
                status_code=status.HTTP_400_BAD_REQUEST,
                detail="Folder name cannot be empty"
            )
        
        name = FolderService._validated_name(name)

        from services.repository_storage import repository_lock

        try:
            # Under the lock: a rename or move must not take the name between the checks and the commit.
            with repository_lock(db, repository_id):
                # Check for name conflicts
                if FolderRepository.check_name_conflict(db, repository_id, name, parent_folder_id):
                    raise HTTPException(
                        status_code=status.HTTP_409_CONFLICT,
                        detail=f"Folder '{name}' already exists in this location"
                    )

                # Validate parent folder if specified
                if parent_folder_id is not None:
                    parent_folder = FolderRepository.get_by_id(db, parent_folder_id)
                    if not parent_folder:
                        raise HTTPException(
                            status_code=status.HTTP_404_NOT_FOUND,
                            detail="Parent folder not found"
                        )
                    if parent_folder.repository_id != repository_id:
                        raise HTTPException(
                            status_code=status.HTTP_400_BAD_REQUEST,
                            detail="Parent folder does not belong to this repository"
                        )

                # Create the folder
                folder = Folder(
                    name=name,
                    repository_id=repository_id,
                    parent_folder_id=parent_folder_id,
                    status='active'
                )
                created_folder = FolderRepository.create(db, folder)
            logger.info(f"Created folder '{name}' in repository {repository_id}")
            return created_folder
        except HTTPException:
            raise
        except Exception as e:
            logger.error(f"Error creating folder: {str(e)}")
            raise HTTPException(
                status_code=status.HTTP_500_INTERNAL_SERVER_ERROR,
                detail="Failed to create folder"
            )
    
    @staticmethod
    def update_folder(
        folder_id: int, 
        name: str, 
        db: Session
    ) -> Folder:
        """
        Rename a folder and its directory
        
        Args:
            folder_id: Folder ID
            name: New folder name
            db: Database session
            
        Returns:
            Updated Folder instance
            
        Raises:
            HTTPException: 400 invalid name, 404 unknown folder, 409 name in use (in the database or on disk),
                repository busy or media being processed.
        """
        folder = FolderRepository.get_by_id(db, folder_id)
        if not folder:
            raise HTTPException(
                status_code=status.HTTP_404_NOT_FOUND,
                detail=FOLDER_NOT_FOUND_MSG
            )
        
        # Validate folder name
        if not name or not name.strip():
            raise HTTPException(
                status_code=status.HTTP_400_BAD_REQUEST,
                detail="Folder name cannot be empty"
            )
        
        name = FolderService._validated_name(name)
        return FolderService._relocate_folder(folder.repository_id, folder_id, db, new_name=name)
    
    @staticmethod
    def delete_folder(folder_id: int, db: Session) -> None:
        """
        Delete a folder and all its contents (files, database records, and indexed data)

        The documents and media are deleted one by one, search content first; the folder's own row and
        directory go last, so a failed deletion keeps the folder and can be repeated. While it runs the folder
        is marked, and nothing can be moved out of it.
        
        Args:
            folder_id: Folder ID
            db: Database session
            
        Raises:
            HTTPException: 404 folder not found; 409 repository busy, another folder stored inside this one,
                files added meanwhile or the deletion took too long; 500 something in it could not be deleted.
        """
        folder = FolderRepository.get_by_id(db, folder_id)
        if not folder:
            raise HTTPException(
                status_code=status.HTTP_404_NOT_FOUND,
                detail=FOLDER_NOT_FOUND_MSG
            )
        
        from services.repository_storage import repository_lock

        repository_id = folder.repository_id
        directory = None
        marked = deleted = False
        mark = _DeletionMark(folder_id, db)
        try:
            # A busy repository, or another folder stored inside this one, is refused before anything is removed.
            with repository_lock(db, repository_id):
                FolderService._directory_to_remove(repository_id, folder_id, db)
                # Set under the lock that every move takes: what is read from here on stays in the folder.
                mark.place()
            marked = True  # only now is it committed

            # First, delete the documents and media of this folder and its subfolders properly
            FolderService._delete_all_resources_in_folder(folder_id, db, mark)
            
            with repository_lock(db, repository_id):
                # Read again: it may have been renamed, moved or deleted meanwhile.
                folder = FolderRepository.get_by_id(db, folder_id)
                if folder:
                    directory = FolderService._directory_to_remove(repository_id, folder_id, db)
                    # The rows' cascade would remove an item added meanwhile, but not its search content.
                    if any(FolderService._content_ids(folder_id, db)):
                        raise HTTPException(status_code=status.HTTP_409_CONFLICT, detail=CONTENT_ADDED_MSG)
                    FolderRepository.delete(db, folder)
            deleted = True
            # Only once the rows are gone: a failed commit keeps the files.
            if directory:
                FolderService._delete_folder_from_filesystem(repository_id, directory, db)
            logger.info(f"Deleted folder {folder_id} and all its contents")
        except HTTPException:
            raise
        except Exception as e:
            FolderRepository.rollback(db)
            logger.error(f"Error deleting folder: {str(e)}")
            raise HTTPException(
                status_code=status.HTTP_500_INTERNAL_SERVER_ERROR,
                detail="Failed to delete folder"
            )
        finally:
            if marked and not deleted:
                mark.withdraw()
    
    @staticmethod
    def move_folder(
        folder_id: int, 
        new_parent_folder_id: Optional[int], 
        db: Session
    ) -> Folder:
        """
        Move a folder to a new parent
        
        Args:
            folder_id: Folder ID to move
            new_parent_folder_id: New parent folder ID (None for root level)
            db: Database session
            
        Returns:
            Updated Folder instance
            
        Raises:
            HTTPException: 400 invalid target or unsafe stored name, 404 unknown folder, 409 name in use (in
                the database or on disk), repository busy or media being processed.
        """
        folder = FolderRepository.get_by_id(db, folder_id)
        if not folder:
            raise HTTPException(
                status_code=status.HTTP_404_NOT_FOUND,
                detail=FOLDER_NOT_FOUND_MSG
            )
        return FolderService._relocate_folder(
            folder.repository_id, folder_id, db, new_parent_id=new_parent_folder_id
        )

    @staticmethod
    def _relocate_folder(
        repository_id: int,
        folder_id: int,
        db: Session,
        *,
        new_name: Optional[str] = None,
        new_parent_id: Optional[int] = None,
    ) -> Folder:
        """Rename (``new_name``) or move (to ``new_parent_id``) a folder: its directory and its rows together.

        Under the repository's lock: claim the target directory, flush the rows, rename onto the claim, commit.
        A failure undoes only the steps done here. Search metadata is updated after the commit.
        """
        from services.repository_storage import (
            check_folder_not_being_deleted,
            check_media_not_processing,
            check_media_path_fits,
            repository_lock,
        )

        renamed = False
        source = target = before = after = None
        claimed: List[str] = []
        try:
            with repository_lock(db, repository_id):
                folder = FolderRepository.get_by_id(db, folder_id)
                if not folder:
                    raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail=FOLDER_NOT_FOUND_MSG)
                before = (folder.name, folder.parent_folder_id)
                after = (
                    (folder.name, new_parent_id) if new_name is None else (new_name, folder.parent_folder_id)
                )
                FolderService._check_destination(folder, *after, db)
                if new_name is None:  # a rename keeps the folder where it is
                    check_folder_not_being_deleted(folder_id, db)

                source, target = FolderService._directories(repository_id, folder_id, *after, db)
                if new_name is None and (source is None or target is None):
                    # Only a rename can fix a badly named folder, and it leaves the disk alone.
                    raise UnsafePathError(f"Unsafe stored folder path of folder {folder_id}")
                if after == before:
                    return folder

                subtree = [folder_id, *FolderService._get_all_subfolder_ids_recursive(folder_id, db)]
                media_items = MediaRepository.get_by_repository_id(repository_id, db)
                inside = {
                    media.media_id: os.path.realpath(media.file_path)
                    for media in media_items
                    if source and media.file_path and os.path.realpath(media.file_path).startswith(source + os.sep)
                }
                check_media_not_processing(
                    media for media in media_items if media.folder_id in subtree or media.media_id in inside
                )
                moved_paths = {}
                if source and target:
                    moved_paths = {media_id: target + path[len(source):] for media_id, path in inside.items()}
                for path in moved_paths.values():
                    check_media_path_fits(path)

                rename_directory = False
                if target and target != source:
                    if os.path.lexists(target):
                        raise HTTPException(status_code=status.HTTP_409_CONFLICT, detail=TARGET_EXISTS_MSG)
                    if source and os.path.isdir(source):
                        FolderService._check_no_other_folder_inside(repository_id, source, subtree, db)
                        rename_directory = True

                try:
                    if rename_directory:
                        FolderService._claim_directory(target, claimed)
                    for media in media_items:
                        if media.media_id in moved_paths:
                            media.file_path = moved_paths[media.media_id]
                    if new_name is None:
                        FolderRepository.move_folder(db, folder, new_parent_id)
                    else:
                        folder.name = new_name
                        FolderRepository.update(db, folder)
                    resource_ids = ResourceRepository.get_ids_in_folders(db, subtree)
                    media_ids = [media.media_id for media in media_items if media.folder_id in subtree]
                    if rename_directory:
                        logger.info(
                            f"Folder {folder_id} of repository {repository_id}: renaming {source} to {target}"
                        )
                        os.rename(source, target)  # replaces our own empty directory
                        renamed = True
                    elif source and source != target and resource_ids and not os.path.isdir(source):
                        logger.warning(
                            f"Folder {folder_id} of repository {repository_id} has documents, but its directory "
                            f"{source} is missing: only the database is changed"
                        )
                except BaseException:
                    FolderService._remove_claimed(claimed)
                    raise
                # repository_lock commits on leaving the block: nothing may follow the rename.
        except HTTPException:
            raise
        except UnsafePathError as e:
            logger.warning(f"Refused to move folder {folder_id}: {e}")
            raise HTTPException(status_code=status.HTTP_400_BAD_REQUEST, detail=UNSAFE_FOLDER_MSG) from e
        except Exception as e:
            applied = renamed and FolderService._settle_failed_commit(
                e, repository_id, folder_id, before, after, source, target, claimed, db
            )
            if not applied:
                raise FolderService._relocation_error(folder_id, new_name, e) from e

        logger.info(f"Folder {folder_id} of repository {repository_id}: {before} -> {after}")
        FolderService._update_search_metadata(resource_ids, media_ids)
        return FolderRepository.get_by_id(db, folder_id)

    @staticmethod
    def _check_destination(folder: Folder, name: str, parent_id: Optional[int], db: Session) -> None:
        """Validate the folder that ``folder`` would become (its new name or parent)."""
        if parent_id is not None and parent_id != folder.parent_folder_id:
            parent = FolderRepository.get_by_id(db, parent_id)
            if not parent:
                raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="New parent folder not found")
            if parent.repository_id != folder.repository_id:
                raise HTTPException(
                    status_code=status.HTTP_400_BAD_REQUEST,
                    detail="New parent folder does not belong to the same repository",
                )
            if FolderRepository.check_circular_reference(db, folder.folder_id, parent_id):
                raise HTTPException(
                    status_code=status.HTTP_400_BAD_REQUEST,
                    detail="Cannot move folder: would create circular reference",
                )
        if FolderRepository.check_name_conflict(
            db, folder.repository_id, name, parent_id, exclude_folder_id=folder.folder_id
        ):
            raise HTTPException(
                status_code=status.HTTP_409_CONFLICT, detail=f"Folder '{name}' already exists in this location"
            )

    @staticmethod
    def _directory_of(repository_id: int, folder_path: str) -> Optional[str]:
        """Resolved directory of a stored folder path, or None if the stored names are unsafe."""
        from services.resource_service import REPO_BASE_FOLDER

        try:
            return repository_entry_path(os.path.join(REPO_BASE_FOLDER, str(repository_id)), folder_path)
        except UnsafePathError:
            return None

    @staticmethod
    def _directories(
        repository_id: int, folder_id: int, name: str, parent_id: Optional[int], db: Session
    ) -> Tuple[Optional[str], Optional[str]]:
        """Current and future directory of the folder; None where a stored name is unsafe."""
        new_path = f"{FolderService.get_folder_path(parent_id, db)}/{name}" if parent_id else name
        return (
            FolderService._directory_of(repository_id, FolderService.get_folder_path(folder_id, db)),
            FolderService._directory_of(repository_id, new_path),
        )

    @staticmethod
    def _check_no_other_folder_inside(repository_id: int, source: str, subtree: List[int], db: Session) -> None:
        """An old name with a separator ("HR/2024") can put another folder's directory inside this one.

        Raises:
            HTTPException: 409, renaming ``source`` would take that folder's files away.
        """
        for directory in FolderService._other_directories(repository_id, subtree, db):
            if directory == source or directory.startswith(source + os.sep):
                raise HTTPException(status_code=status.HTTP_409_CONFLICT, detail=NESTED_FOLDER_MSG)

    @staticmethod
    def _other_directories(repository_id: int, subtree: List[int], db: Session) -> List[str]:
        """Resolved directories of the repository's folders that are not in ``subtree``."""
        directories = [
            FolderService._directory_of(repository_id, other.get_path())
            for other in FolderRepository.get_all_folders_in_repository(db, repository_id)
            if other.folder_id not in subtree
        ]
        return [directory for directory in directories if directory]

    @staticmethod
    def _directory_to_remove(repository_id: int, folder_id: int, db: Session) -> Optional[str]:
        """The directory that deleting the folder removes, or None to leave the disk alone. Call under the lock.

        Rows made before names were validated can have an unsafe path, which is how they are removed, or share a
        directory with another row, which then keeps it.

        Raises:
            HTTPException: 409, another folder keeps its files inside this one.
        """
        directory = FolderService._directory_of(repository_id, FolderService.get_folder_path(folder_id, db))
        if not directory:
            logger.warning(f"Folder {folder_id} of repository {repository_id}: unsafe path, the disk is not touched")
            return None
        subtree = [folder_id, *FolderService._get_all_subfolder_ids_recursive(folder_id, db)]
        others = FolderService._other_directories(repository_id, subtree, db)
        if directory in others:
            logger.warning(
                f"Folder {folder_id} of repository {repository_id}: another folder uses {directory}, it is kept"
            )
            return None
        if any(other.startswith(directory + os.sep) for other in others):
            raise HTTPException(status_code=status.HTTP_409_CONFLICT, detail=NESTED_FOLDER_MSG)
        return directory

    @staticmethod
    def _claim_directory(target: str, claimed: List[str]) -> None:
        """Create ``target``, which must not exist, and its missing parents, adding each one to ``claimed``."""
        missing = [target]
        while not os.path.isdir(os.path.dirname(missing[-1])):
            missing.append(os.path.dirname(missing[-1]))
        for directory in reversed(missing):
            os.mkdir(directory)
            claimed.append(directory)

    @staticmethod
    def _remove_claimed(claimed: List[str]) -> None:
        """Remove the directories made by :meth:`_claim_directory`, as long as they are empty. Never raises."""
        for directory in reversed(claimed):
            try:
                os.rmdir(directory)
            except OSError as exc:
                logger.warning(f"Could not remove the directory {directory}: {exc}")

    @staticmethod
    def _rename_back(source: str, target: str, claimed: List[str]) -> None:
        """Undo the rename of a folder's directory. Never raises."""
        try:
            os.rename(target, source)
        except OSError as exc:
            logger.error(f"Could not rename {target} back to {source}, do it by hand: {exc}")
            return
        FolderService._remove_claimed(claimed[:-1])  # the last one was the target itself

    @staticmethod
    def _settle_failed_commit(
        error: Exception,
        repository_id: int,
        folder_id: int,
        before: Tuple[str, Optional[int]],
        after: Tuple[str, Optional[int]],
        source: str,
        target: str,
        claimed: List[str],
        db: Session,
    ) -> bool:
        """Decide what to do with the renamed directory after a commit raised. True if the commit was applied.

        The row is read under the lock, which is free only once the failed transaction has ended. If it cannot
        be read, the directory goes back only if the server certainly refused the commit; otherwise it stays.
        """
        from services.repository_storage import repository_lock

        found = None
        try:
            db.rollback()
            with repository_lock(db, repository_id):
                folder = FolderRepository.get_by_id(db, folder_id)
                found = (folder.name, folder.parent_folder_id) if folder else ()
                if found == before:
                    FolderService._rename_back(source, target, claimed)
        except Exception as exc:  # noqa: BLE001
            logger.warning(f"Could not check folder {folder_id} after a failed commit: {type(exc).__name__}")

        if found == after:
            return True
        if found is None and commit_was_refused(error):
            FolderService._rename_back(source, target, claimed)
        elif found != before:
            logger.error(
                f"The outcome of a commit is unknown. Folder {folder_id} of repository {repository_id}: its "
                f"directory was left at {target}. If the row still has its old name or parent, rename it back "
                f"to {source}"
            )
        return False

    @staticmethod
    def _relocation_error(folder_id: int, new_name: Optional[str], error: Exception) -> HTTPException:
        action = "move" if new_name is None else "update"
        if isinstance(error, FileExistsError):
            return HTTPException(status_code=status.HTTP_409_CONFLICT, detail=TARGET_EXISTS_MSG)
        if isinstance(error, OSError) and error.errno == errno.ENAMETOOLONG:
            return HTTPException(status_code=status.HTTP_400_BAD_REQUEST, detail=NAME_TOO_LONG_MSG)
        logger.error(f"Error trying to {action} folder {folder_id}: {error}")
        return HTTPException(
            status_code=status.HTTP_500_INTERNAL_SERVER_ERROR, detail=f"Failed to {action} folder"
        )
    
    @staticmethod
    def get_folder_with_contents(folder_id: int, db: Session) -> Optional[Dict[str, Any]]:
        """
        Get a folder with its subfolders and resources
        
        Args:
            folder_id: Folder ID
            db: Database session
            
        Returns:
            Folder dictionary with subfolders and resources, or None if not found
        """
        folder = FolderRepository.get_by_id(db, folder_id)
        if not folder:
            return None
        
        return folder.to_dict(include_children=True)
    
    @staticmethod
    def validate_folder_access(folder_id: int, repository_id: int, db: Session) -> bool:
        """
        Validate that a folder belongs to the specified repository
        
        Args:
            folder_id: Folder ID
            repository_id: Repository ID
            db: Database session
            
        Returns:
            True if folder belongs to repository, False otherwise
        """
        folder = FolderRepository.get_by_id(db, folder_id)
        return folder is not None and folder.repository_id == repository_id
    
    @staticmethod
    def get_all_folders_in_repository(repository_id: int, db: Session) -> List[Folder]:
        """
        Get all folders in a repository (flat list)
        
        Args:
            repository_id: Repository ID
            db: Database session
            
        Returns:
            List of all Folder instances in the repository
        """
        return FolderRepository.get_all_folders_in_repository(db, repository_id)
    
    @staticmethod
    def _update_search_metadata(resource_ids: List[int], media_ids: List[int]) -> None:
        """Update the folder information of already committed rows in the vector store.

        Each call uses a session of its own, so the request holds no connection. A failure is logged and does
        not stop the others: the rename or move is done.
        """
        from services.silo_service import SiloService

        updates = [
            ("resource", resource_id, SiloService.update_resource_metadata, Resource(resource_id=resource_id))
            for resource_id in resource_ids
        ] + [
            ("media", media_id, SiloService.update_media_metadata, Media(media_id=media_id))
            for media_id in media_ids
        ]
        for kind, item_id, update, item in updates:
            try:
                update(item)
            except Exception as exc:  # noqa: BLE001
                logger.warning(f"Search metadata of {kind} {item_id} was not updated: {exc}")
    
    @staticmethod
    def _get_all_subfolder_ids_recursive(folder_id: int, db: Session) -> List[int]:
        """
        Get all subfolder IDs recursively for a given folder.
        
        Args:
            folder_id: ID of the parent folder
            db: Database session
            
        Returns:
            List of all subfolder IDs
        """
        all_subfolder_ids = []
        subfolders = FolderRepository.get_subfolders(db, folder_id)
        
        for subfolder in subfolders:
            all_subfolder_ids.append(subfolder.folder_id)
            # Recursively get subfolders of subfolders
            all_subfolder_ids.extend(FolderService._get_all_subfolder_ids_recursive(subfolder.folder_id, db))
        
        return all_subfolder_ids
    
    @staticmethod
    def _content_ids(folder_id: int, db: Session) -> Tuple[List[int], List[int]]:
        """Ids of the documents and of the media in the folder and its subfolders."""
        folder_ids = [folder_id, *FolderService._get_all_subfolder_ids_recursive(folder_id, db)]
        return (
            ResourceRepository.get_ids_in_folders(db, folder_ids),
            MediaRepository.get_ids_in_folders(db, folder_ids),
        )

    @staticmethod
    def _change_deletion_mark(folder_id: int, change: int, db: Session) -> bool:
        """Add ``change`` to the running deletions of a folder; 0 renews the mark. The caller commits.

        Returns:
            False if there was no mark to renew (it expired).
        """
        from services.repository_storage import folder_deletions_running, set_folder_deletions_running

        folder = FolderRepository.get_by_id_for_update(db, folder_id)
        if folder:
            running = folder_deletions_running(folder)
            if not change and not running:
                return False
            set_folder_deletions_running(folder, running + change)
        return True

    @staticmethod
    def _withdraw_deletion_mark(folder_id: int, db: Session) -> None:
        """Take a deletion that failed off the folder's mark. Never raises: a mark that stays expires.

        Only the folder's row is locked, so a busy repository does not leave the mark behind.
        """
        try:
            db.rollback()
            FolderService._change_deletion_mark(folder_id, -1, db)
            db.commit()
        except Exception as e:  # noqa: BLE001
            db.rollback()
            logger.warning(f"Folder {folder_id} stays marked as being deleted until the mark expires: {e}")

    @staticmethod
    def _delete_all_resources_in_folder(folder_id: int, db: Session, mark: _DeletionMark) -> None:
        """Delete the documents and media of a folder and its subfolders, with their files and search content.

        Args:
            folder_id: ID of the folder
            db: Database session
            mark: The mark of this deletion, renewed before each item

        Raises:
            HTTPException: At the first item that fails: 409 repository busy or too slow, 500 it could not be
                deleted. It and the items not reached yet are kept.
        """
        from services.media_service import MediaService
        from services.resource_service import ResourceService

        def kept(kind: str, item_id: int) -> HTTPException:
            logger.error(f"Folder {folder_id} is kept: {kind} {item_id} could not be deleted")
            return HTTPException(
                status_code=status.HTTP_500_INTERNAL_SERVER_ERROR, detail=CONTENT_NOT_DELETED_MSG
            )

        folder = FolderRepository.get_by_id(db, folder_id)
        if not folder:
            return
        silo_id = RepositoryRepository.get_silo_id(db, folder.repository_id)
        resource_ids, media_ids = FolderService._content_ids(folder_id, db)
        # Read while the rows are there: these have no search content.
        unindexed = ResourceRepository.get_not_indexed_ids(db, resource_ids)
        deleted_ids = []
        try:
            for resource_id in resource_ids:
                mark.renew()
                removed = ResourceService.delete_resource(
                    resource_id, db, sweep_late_chunks=False, before_row_removal=mark.check
                )
                # False is also the answer for an item that somebody else deleted meanwhile.
                if not removed and ResourceRepository.get_by_id(db, resource_id):
                    raise kept("document", resource_id)
                deleted_ids.append(resource_id)
        finally:
            # One removal for all the documents whose rows are gone, also when a later one failed.
            indexed_ids = [resource_id for resource_id in deleted_ids if resource_id not in unindexed]
            if indexed_ids:
                db.rollback()  # everything is committed: hold no connection during the vector call
                ResourceService.remove_late_chunks(indexed_ids, silo_id)
        for media_id in media_ids:
            mark.renew()
            media = MediaRepository.get_by_id(media_id, db)
            removed = not media or MediaService.delete_media_item(media, db, before_row_removal=mark.check)
            if not removed and MediaRepository.get_by_id(media_id, db):
                raise kept("media", media_id)

    @staticmethod
    def _delete_folder_from_filesystem(repository_id: int, directory: str, db: Session) -> None:
        """Remove the directory of a folder whose rows are deleted, unless something still uses it. Never raises."""
        from services.repository_storage import repository_lock

        try:
            with repository_lock(db, repository_id):
                # Since the commit, a new or renamed folder may have taken the path.
                # Folders renamed by older versions kept their media in the directory of the old name.
                in_use = FolderService._other_directories(repository_id, [], db)
                in_use += [os.path.realpath(path) for path in MediaRepository.get_file_paths(db, repository_id)]
                if any(path == directory or path.startswith(directory + os.sep) for path in in_use):
                    logger.warning(f"Not removing {directory}: repository {repository_id} still uses it")
                elif os.path.isdir(directory):
                    # Its own files went with their rows. Any other file may belong to a folder that an older
                    # version renamed only in the database, so it stays.
                    for path, _, _ in os.walk(directory, topdown=False):
                        if not os.listdir(path):
                            os.rmdir(path)
                    if os.path.isdir(directory):
                        logger.warning(f"Kept {directory} of repository {repository_id}: it has files without a row")
                else:
                    logger.warning(f"Folder path does not exist in filesystem: {directory}")
        except Exception as e:  # noqa: BLE001  the folder is deleted: what is left is an orphan
            logger.error(f"Error deleting folder from filesystem: {str(e)}")
