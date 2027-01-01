from sqlalchemy.orm import Session, joinedload
from sqlalchemy import Row, exists, func, or_, select, update
from models.agent import AGENT_KIND_STANDARD, Agent, AgentSilo
from models.domain import Domain
from models.media import Media
from models.repository import PLAYGROUND_MEDIA_REPO_TYPE, Repository
from models.resource import RESOURCE_STATUS_ERROR, RESOURCE_STATUS_NOT_INDEXED, Resource
from models.sharepoint_source import SharePointSource
from models.silo import Silo, SiloType
from typing import List, Optional

# Namespace (first int4 key) of the per-repository advisory lock: 'REPO'.
_REPOSITORY_LOCK_NAMESPACE = 0x5245504F


class RepositoryRepository:

    @staticmethod
    def get_silo_id(db: Session, repository_id: int) -> int | None:
        """The id of the repository's silo, or None if there is no such repository."""
        return db.scalar(select(Repository.silo_id).where(Repository.repository_id == repository_id))

    @staticmethod
    def get_save_targets(db: Session, agent_id: int) -> list[Row]:
        """The repositories the agent may add files to, as committed now.

        Every repository of every attached silo with "save files" on, when the silo and the repository belong to
        the agent's App. Temporary repositories and the hidden App Chat agent never have one.

        Returns:
            ``(repository_id, repository_name, agent_name, app_id)`` rows, in the order of the agent's silos.
        """
        statement = (
            select(
                Repository.repository_id,
                Repository.name.label("repository_name"),
                Agent.name.label("agent_name"),
                Agent.app_id,
            )
            .join(Silo, Silo.silo_id == Repository.silo_id)
            .join(AgentSilo, AgentSilo.silo_id == Silo.silo_id)
            .join(Agent, Agent.agent_id == AgentSilo.agent_id)
            .where(
                Agent.agent_id == agent_id,
                Agent.kind == AGENT_KIND_STANDARD,
                AgentSilo.can_save_files,
                Silo.app_id == Agent.app_id,
                Repository.app_id == Agent.app_id,
                RepositoryRepository.visible_clause(),
            )
            .order_by(AgentSilo.position, Silo.silo_id, Repository.repository_id)
        )
        return list(db.execute(statement).all())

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
    def delete(db: Session, repository: Repository, with_silo: bool = False) -> None:
        """
        Delete a repository
        
        Args:
            db: Database session
            repository: Repository instance to delete
            with_silo: Delete its silo in the same transaction
        """
        silo = repository.silo if with_silo else None
        db.delete(repository)
        if silo:
            db.delete(silo)
        db.commit()
    
    @staticmethod
    def delete_resources_by_repository_id(db: Session, repository_id: int) -> None:
        """
        Delete all resources for a repository using ResourceRepository. Flushes; the caller commits.
        
        Args:
            db: Database session
            repository_id: Repository ID
        """
        from repositories.resource_repository import ResourceRepository
        resources = ResourceRepository.get_by_repository_id(db, repository_id)
        for resource in resources:
            ResourceRepository.delete(db, resource)
        db.flush()
    
    @staticmethod
    def shares_silo(db: Session, repository: Repository) -> bool:
        """Whether the repository's silo is not only its own: an import can reuse any silo with the same name."""
        silo_id = repository.silo_id
        if repository.silo.silo_type not in (None, '', SiloType.REPO.value):
            return True  # repositories create theirs as REPO
        return db.scalar(select(or_(
            exists().where(Repository.silo_id == silo_id, Repository.repository_id != repository.repository_id),
            exists().where(Domain.silo_id == silo_id),
            exists().where(SharePointSource.silo_id == silo_id),
        )))

    @staticmethod
    def mark_content_as_removed(db: Session, repository_id: int, reason: str) -> None:
        """Show the documents and media of a repository as not searchable. Commits.

        Files stored without indexing keep their state: they never had search content.
        """
        db.execute(update(Resource).where(
            Resource.repository_id == repository_id,
            Resource.status.is_distinct_from(RESOURCE_STATUS_NOT_INDEXED),
        ).values(status=RESOURCE_STATUS_ERROR, error_message=reason))
        db.execute(update(Media).where(Media.repository_id == repository_id, Media.status == 'ready').values(
            status='error', error_message=reason))
        db.commit()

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
