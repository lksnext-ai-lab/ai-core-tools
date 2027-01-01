from sqlalchemy import Connection, func, or_, select, update
from sqlalchemy.exc import InvalidRequestError
from sqlalchemy.orm import Session
from models.resource import RESOURCE_STATUS_NOT_INDEXED, Resource
from models.repository import Repository
from typing import List, Optional

# Namespace (first int4 key) of the per-document reindex advisory lock: 'REIX'.
_REINDEX_LOCK_NAMESPACE = 0x52454958


class ResourceRepository:

    @staticmethod
    def try_lock_reindex(connection: Connection, resource_id: int) -> bool:
        """Take the document's reindex lock without waiting. It lasts as long as the connection or until
        ``unlock_reindex``; a commit or rollback does not release it."""
        return connection.scalar(select(func.pg_try_advisory_lock(_REINDEX_LOCK_NAMESPACE, resource_id)))

    @staticmethod
    def unlock_reindex(connection: Connection, resource_id: int) -> None:
        connection.execute(select(func.pg_advisory_unlock(_REINDEX_LOCK_NAMESPACE, resource_id)))

    @staticmethod
    def check_connection(connection: Connection) -> None:
        """Raise a ``DBAPIError`` if the connection, and so any lock it held, is gone."""
        connection.execute(select(1))
    
    @staticmethod
    def replace_error_message(db: Session, resource_id: int, expected: str, message: str) -> None:
        """Replace a document's error message, only if it still is ``expected``. The caller commits."""
        db.execute(
            update(Resource)
            .where(Resource.resource_id == resource_id, Resource.error_message == expected)
            .values(error_message=message)
        )

    @staticmethod
    def get_by_repository_id(db: Session, repository_id: int) -> List[Resource]:
        """
        Get all resources by repository ID
        
        Args:
            db: Database session
            repository_id: Repository ID
            
        Returns:
            List of Resource instances
        """
        return db.query(Resource).filter(Resource.repository_id == repository_id).all()
    
    @staticmethod
    def get_by_id(db: Session, resource_id: int) -> Optional[Resource]:
        """
        Get a resource by its ID
        
        Args:
            db: Database session
            resource_id: Resource ID
            
        Returns:
            Resource instance or None if not found
        """
        return db.query(Resource).filter(Resource.resource_id == resource_id).first()
    
    @staticmethod
    def get_uris_in_folder(
        db: Session, repository_id: int, folder_id: Optional[int], exclude_resource_id: Optional[int] = None
    ) -> List[str]:
        """File names held by the rows of one folder (``folder_id`` None is the repository root)."""
        statement = select(Resource.uri).where(
            Resource.repository_id == repository_id, Resource.folder_id == folder_id
        )
        if exclude_resource_id is not None:
            statement = statement.where(Resource.resource_id != exclude_resource_id)
        return list(db.scalars(statement))

    @staticmethod
    def get_ids_in_folders(db: Session, folder_ids: List[int]) -> List[int]:
        """Ids of the resources in any of the folders."""
        statement = select(Resource.resource_id).where(Resource.folder_id.in_(folder_ids))
        return list(db.scalars(statement.order_by(Resource.resource_id)))

    @staticmethod
    def get_not_indexed_ids(db: Session, resource_ids: List[int]) -> set[int]:
        """The ids, among these, of the resources stored without indexing."""
        statement = select(Resource.resource_id).where(
            Resource.resource_id.in_(resource_ids), Resource.status == RESOURCE_STATUS_NOT_INDEXED
        )
        return set(db.scalars(statement))

    @staticmethod
    def get_by_file_name(db: Session, repository_id: int, file_name: str) -> List[Resource]:
        """Rows of a repository whose ``uri`` is ``file_name``, or a stored path that ends with it."""
        statement = select(Resource).where(
            Resource.repository_id == repository_id,
            or_(Resource.uri == file_name, Resource.uri.endswith(f"/{file_name}", autoescape=True)),
        )
        return list(db.scalars(statement))

    @staticmethod
    def reload(db: Session, resource: Resource) -> bool:
        """Read the row of ``resource`` again. False if it has been deleted meanwhile."""
        try:
            db.refresh(resource)
        except InvalidRequestError:
            return False
        return True

    @staticmethod
    def create(db: Session, resource: Resource) -> Resource:
        """
        Create a new resource
        
        Args:
            db: Database session
            resource: Resource instance to create
            
        Returns:
            Created Resource instance
        """
        db.add(resource)
        db.flush()
        return resource
    
    @staticmethod
    def create_multiple(db: Session, resources: List[Resource]) -> List[Resource]:
        """
        Create multiple resources
        
        Args:
            db: Database session
            resources: List of Resource instances to create
            
        Returns:
            List of created Resource instances
        """
        db.add_all(resources)
        db.flush()
        return resources
    
    @staticmethod
    def delete(db: Session, resource: Resource) -> None:
        """
        Delete a resource
        
        Args:
            db: Database session
            resource: Resource instance to delete
        """
        db.delete(resource)
    
    @staticmethod
    def commit(db: Session) -> None:
        """
        Commit the current transaction
        
        Args:
            db: Database session
        """
        db.commit()
    
    @staticmethod
    def rollback(db: Session) -> None:
        """
        Rollback the current transaction
        
        Args:
            db: Database session
        """
        db.rollback()
    
    @staticmethod
    def count_by_repository_id(db: Session, repository_id: int) -> int:
        """
        Count resources by repository ID
        
        Args:
            db: Database session
            repository_id: Repository ID
            
        Returns:
            Number of resources in the repository
        """
        return db.query(Resource).filter(Resource.repository_id == repository_id).count()
    
    @staticmethod
    def get_repository_by_id(db: Session, repository_id: int) -> Optional[Repository]:
        """
        Get a repository by its ID using RepositoryRepository
        
        Args:
            db: Database session
            repository_id: Repository ID
            
        Returns:
            Repository instance or None if not found
        """
        from repositories.repository_repository import RepositoryRepository
        return RepositoryRepository.get_by_id(db, repository_id)
