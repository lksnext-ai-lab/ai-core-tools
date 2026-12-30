from sqlalchemy.orm import Session, joinedload
from sqlalchemy import func, or_, select
from models.repository import PLAYGROUND_MEDIA_REPO_TYPE, Repository
from typing import List, Optional

# Namespace (first int4 key) of the per-repository advisory lock: 'REPO'.
_REPOSITORY_LOCK_NAMESPACE = 0x5245504F


class RepositoryRepository:

    @staticmethod
    def get_silo_id(db: Session, repository_id: int) -> int | None:
        """The id of the repository's silo, or None if there is no such repository."""
        return db.scalar(select(Repository.silo_id).where(Repository.repository_id == repository_id))

    @staticmethod
    def lock_repository(db: Session, repository_id: int, *, timeout_seconds: int) -> None:
        """Serialise file and folder operations of one repository with a transaction-scoped advisory lock.

        Released automatically at commit/rollback. ``timeout_seconds`` bounds the wait through a transaction
        local ``lock_timeout``; on expiry a ``DBAPIError`` (SQLSTATE 55P03) is raised.
        """
        db.execute(select(func.set_config('lock_timeout', f'{int(timeout_seconds)}s', True)))
        db.execute(select(func.pg_advisory_xact_lock(_REPOSITORY_LOCK_NAMESPACE, repository_id)))

    @staticmethod
    def visible_clause():
        """SQL clause: the repository is NOT the hidden temp repository of a playground / Chat conversation."""
        return or_(Repository.type.is_(None), Repository.type != PLAYGROUND_MEDIA_REPO_TYPE)

    @staticmethod
    def get_by_id(db: Session, repository_id: int) -> Optional[Repository]:
        """
        Get a repository by its ID
        
        Args:
            db: Database session
            repository_id: Repository ID
            
        Returns:
            Repository instance or None if not found
        """
        return (
            db.query(Repository)
            .options(joinedload(Repository.silo))
            .filter(Repository.repository_id == repository_id)
            .first()
        )
    
    @staticmethod
    def get_by_app_id(db: Session, app_id: int) -> List[Repository]:
        """
        Get the user-visible repositories of an app (hidden temp repositories of conversations are excluded)
        
        Args:
            db: Database session
            app_id: Application ID
            
        Returns:
            List of Repository instances
        """
        return (
            db.query(Repository)
            .options(joinedload(Repository.silo))
            .filter(Repository.app_id == app_id, RepositoryRepository.visible_clause())
            .all()
        )
    
    @staticmethod
    def create(db: Session, repository: Repository) -> Repository:
        """
        Create a new repository
        
        Args:
            db: Database session
            repository: Repository instance to create
            
        Returns:
            Created Repository instance
        """
        db.add(repository)
        db.commit()
        db.refresh(repository)
        return repository
    
    @staticmethod
    def update(db: Session, repository: Repository) -> Repository:
        """
        Update an existing repository
        
        Args:
            db: Database session
            repository: Repository instance to update
            
        Returns:
            Updated Repository instance
        """
        db.add(repository)
        db.commit()
        db.refresh(repository)
        return repository
    
    @staticmethod
    def delete(db: Session, repository: Repository) -> None:
        """
        Delete a repository
        
        Args:
            db: Database session
            repository: Repository instance to delete
        """
        db.delete(repository)
        db.commit()
    
    @staticmethod
    def delete_resources_by_repository_id(db: Session, repository_id: int) -> None:
        """
        Delete all resources for a repository using ResourceRepository
        
        Args:
            db: Database session
            repository_id: Repository ID
        """
        from repositories.resource_repository import ResourceRepository
        resources = ResourceRepository.get_by_repository_id(db, repository_id)
        for resource in resources:
            ResourceRepository.delete(db, resource)
        ResourceRepository.commit(db)
    
    @staticmethod
    def get_resources_by_repository_id(db: Session, repository_id: int):
        """
        Get all resources for a repository using ResourceRepository
        
        Args:
            db: Database session
            repository_id: Repository ID
            
        Returns:
            List of Resource instances for the repository
        """
        from repositories.resource_repository import ResourceRepository
        return ResourceRepository.get_by_repository_id(db, repository_id)
    
    @staticmethod
    def delete_output_parser_by_id(db: Session, parser_id: int) -> bool:
        """
        Delete an output parser by its ID using OutputParserRepository
        
        Args:
            db: Database session
            parser_id: Parser ID to delete
            
        Returns:
            True if deletion was successful, False otherwise
        """
        from repositories.output_parser_repository import OutputParserRepository
        parser_repo = OutputParserRepository()
        return parser_repo.delete_by_id(db, parser_id)
