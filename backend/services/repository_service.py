from models.repository import PLAYGROUND_MEDIA_REPO_TYPE, Repository
from models.resource import Resource
from models.output_parser import OutputParser
from models.embedding_service import EmbeddingService
from db.database import SessionLocal
from sqlalchemy import select
from sqlalchemy.orm import Session
from typing import Optional, List, Dict, Any
import os
import shutil
from dotenv import load_dotenv
from fastapi import HTTPException
from services.silo_service import SiloService, remove_with_retries
from models.silo import SiloType
from models.media import Media
from models.resource import RESOURCE_STATUS_NOT_INDEXED
from services.output_parser_service import OutputParserService
from repositories.agent_repository import AgentRepository
from repositories.repository_repository import RepositoryRepository
from repositories.resource_repository import ResourceRepository
from repositories.embedding_service_repository import EmbeddingServiceRepository
from schemas.repository_schemas import RepositoryListItemSchema, RepositoryDetailSchema, CreateUpdateRepositorySchema, CreateRepositorySchema, UpdateRepositorySchema
from utils.vector_db_immutability import assert_vector_db_type_immutable, assert_embedding_service_immutable
from datetime import datetime
from utils.logger import get_logger
from utils.error_handlers import ValidationError
from utils.service_lifecycle import SERVICE_KIND_EMBEDDING, RetiredServiceAssignmentError, ensure_assignable
from services.service_lifecycle_service import ServiceLifecycleService
from tools.vector_store_factory import VectorStoreFactory

load_dotenv()
REPO_BASE_FOLDER = os.path.abspath(os.getenv("REPO_BASE_FOLDER"))
logger = get_logger(__name__)

CONTENT_REMOVED_MSG = "The search content was removed by a deletion that did not finish. Delete the repository again"

_REPOSITORY_NOT_FOUND = "Repository not found"
_RESERVED_TYPE = "This repository type is reserved"

class RepositoryService:

    # ==================== BASIC CRUD OPERATIONS ====================

    @staticmethod
    def get_repository(repository_id: int, db: Session) -> Optional[Repository]:
        """
        Get a repository by its ID
        
        Args:
            repository_id: Repository ID
            db: Database session
            
        Returns:
            Repository instance or None if not found
        """
        return RepositoryRepository.get_by_id(db, repository_id)
    
    @staticmethod
    def get_repositories_by_app_id(app_id: int, db: Session) -> List[Repository]:
        """
        Get all repositories by app ID
        
        Args:
            app_id: Application ID
            db: Database session
            
        Returns:
            List of Repository instances
        """
        return RepositoryRepository.get_by_app_id(db, app_id)
    
    @staticmethod
    def create_repository(
        repository: Repository,
        embedding_service_id: Optional[int] = None,
        vector_db_type: Optional[str] = None,
        db: Session = None,
        transcription_service_id: Optional[int] = None,
        video_ai_service_id: Optional[int] = None,
        indexing_settings: Optional[dict] = None,
    ) -> Repository:
        """
        Create a new repository with its associated silo
        
        Args:
            repository: Repository instance to create
            embedding_service_id: Optional embedding service ID for the silo
            db: Database session
            
        Returns:
            Created Repository instance
        """
        # First create the output parser for the repository
        output_parser_service = OutputParserService()
        parser_id = output_parser_service.create_default_filter_for_repo(db, repository)

        resolved_vector_db_type = (vector_db_type or 'PGVECTOR')
        if isinstance(resolved_vector_db_type, str):
            resolved_vector_db_type = resolved_vector_db_type.upper()
        
        # Create the silo with the correct metadata_definition_id
        silo_service = SiloService()
        silo_data = {
            'silo_id': 0,
            'name': 'silo for repository ' + repository.name,
            'description': 'silo for repository ' + repository.name,
            'status': 'active',
            'app_id': repository.app_id,
            'fixed_metadata': False,
            'metadata_definition_id': parser_id,
            'embedding_service_id': embedding_service_id,
            'vector_db_type': resolved_vector_db_type,
            # Media services are stored on the silo, which does the indexing.
            'transcription_service_id': transcription_service_id,
            'video_ai_service_id': video_ai_service_id,
            # chunking / PDF loader: stored on the silo too (omitted keys -> silo defaults)
            **(indexing_settings or {}),
        }
        silo = silo_service.create_or_update_silo(
            silo_data, SiloType.REPO, db, enforce_quota=repository.type != PLAYGROUND_MEDIA_REPO_TYPE
        )
        
        # Now create the repository with the silo_id
        repository.silo_id = silo.silo_id
        created_repository = RepositoryRepository.create(db, repository)
        
        # Create repository folder
        repo_folder = os.path.join(REPO_BASE_FOLDER, str(created_repository.repository_id))
        os.makedirs(repo_folder, exist_ok=True)
        
        return created_repository
    
    @staticmethod
    def update_repository(
        repository: Repository,
        embedding_service_id: Optional[int] = None,
        vector_db_type: Optional[str] = None,
        db: Session = None
    ) -> Repository:
        """
        Update an existing repository
        
        Args:
            repository: Repository instance to update
            embedding_service_id: Optional embedding service ID for the silo
            db: Database session
            
        Returns:
            Updated Repository instance
        """
        if repository.silo and embedding_service_id:
            assert_embedding_service_immutable(
                repository.silo.embedding_service_id, embedding_service_id, "repository"
            )
            if repository.silo.embedding_service_id != embedding_service_id:
                new_embedding = EmbeddingServiceRepository.get_by_id(db, embedding_service_id)
                SiloService.ensure_embedding_service_owned(new_embedding, repository.app_id)
                try:
                    ensure_assignable(
                        new_embedding, repository.silo.embedding_service_id,
                        'embedding_service_id', SERVICE_KIND_EMBEDDING,
                    )
                except RetiredServiceAssignmentError as exc:
                    raise ValidationError(str(exc)) from exc
            repository.silo.embedding_service_id = embedding_service_id

        if repository.silo:
            if vector_db_type is not None:
                normalized_type = vector_db_type.upper()
                assert_vector_db_type_immutable(
                    repository.silo.vector_db_type, normalized_type, "repository"
                )
                repository.silo.vector_db_type = normalized_type
            elif not repository.silo.vector_db_type:
                repository.silo.vector_db_type = 'PGVECTOR'

        return RepositoryRepository.update(db, repository)
    
    @staticmethod
    def delete_repository(repository: Repository, db: Session, keep_if_store_fails: bool = True):
        """
        Delete a repository and all its associated resources and data

        The searchable content goes first: if the vector store fails, the repository is kept and the deletion
        can be repeated.
        
        Args:
            repository: Repository instance to delete
            db: Database session
            keep_if_store_fails: False deletes the rest anyway, leaving chunks in the store without a silo to
                search them with. For repositories the user cannot see, so could not delete again.

        Raises:
            HTTPException: 409 if the repository stays busy.
            Exception: The database failed, or the vector store did with ``keep_if_store_fails``.
        """
        if not repository:
            return
        
        from services.repository_storage import check_repository_is_free, repository_lock

        repository_id = repository.repository_id
        repository_app_id = repository.app_id
        silo = repository.silo
        silo_id = silo.silo_id if silo else None
        vector_db_type = silo.vector_db_type if silo else None
        parser_id = silo.metadata_definition_id if silo else None
        store_failed = False
        
        db.commit()  # keep what the caller has not flushed: taking the lock expires it
        shares_silo = bool(silo) and RepositoryRepository.shares_silo(db, repository)
        content = RepositoryService._content_ids(db, repository_id) if shares_silo else None

        def remove_content():
            if shares_silo:
                SiloService.delete_chunks_of(silo_id, vector_db_type, *content)
            else:
                SiloService.remove_collection(silo_id, vector_db_type)

        if silo:
            # A busy repository is refused here, while its content is still searchable. It commits, so no
            # connection is held during the vector store call.
            check_repository_is_free(db, repository_id)
            try:
                remove_content()
            except Exception as exc:
                if keep_if_store_fails:
                    raise
                store_failed = True
                logger.warning(f"Deleting repository {repository_id} without its search content for now: {exc}")

        try:
            # Under the lock, so that no upload commits a row between the clean-up and the repository's own row.
            with repository_lock(db, repository_id):
                current = RepositoryRepository.get_by_id(db, repository_id)
                if not current:
                    return
                turned_off = []
                if shares_silo:  # with what was added since the first removal
                    content = RepositoryService._content_ids(db, repository_id)
                    # The silo stays: its next repository must not inherit write access.
                    turned_off = AgentRepository.turn_off_saving(db, {current.silo_id})
                RepositoryRepository.delete_resources_by_repository_id(db, repository_id)
                # The silo goes in the same transaction: a conversation's silo is only hidden while its repository
                # exists. This commits, which releases the lock.
                RepositoryRepository.delete(db, current, with_silo=bool(silo) and not shares_silo)
        except Exception:
            if silo and not store_failed:
                RepositoryService._show_content_as_removed(db, repository_id)
            raise

        if turned_off:
            logger.info(
                f"Turned off 'save files' on {len(turned_off)} agent attachment(s) of silo {silo_id}: "
                f"repository {repository_id} was deleted"
            )

        try:
            # Only when it belongs to the repository's app: never delete another tenant's parser.
            parser = db.get(OutputParser, parser_id) if parser_id and not shares_silo else None
            if parser is not None and parser.app_id == repository_app_id:
                RepositoryRepository.delete_output_parser_by_id(db, parser_id)
        except Exception as exc:  # noqa: BLE001  the repository is deleted: what is left is an orphan
            db.rollback()
            logger.warning(f"Could not remove the output parser of deleted repository {repository_id}: {exc}")

        # Files go only once the rows are gone: a failed commit keeps every file.
        repo_folder = os.path.join(REPO_BASE_FOLDER, str(repository_id))
        try:
            with repository_lock(db, repository_id):
                if os.path.exists(repo_folder):
                    shutil.rmtree(repo_folder)
        except Exception as exc:  # noqa: BLE001  the repository is deleted: what is left is an orphan
            logger.warning(f"Could not remove the files of deleted repository {repository_id}: {exc}")

        if silo:
            # Once more: an indexing may have written chunks meanwhile. Nothing is held while it waits.
            remove_with_retries(
                remove_content,
                f"Repository {repository_id} is deleted, but chunks may remain in the collection of silo {silo_id}",
                retry=not store_failed,
            )

    @staticmethod
    def _content_ids(db: Session, repository_id: int) -> tuple[list[int], list[int]]:
        """The ids of the documents and media of a repository that may have chunks."""
        return (
            [
                resource.resource_id
                for resource in ResourceRepository.get_by_repository_id(db, repository_id)
                if resource.status != RESOURCE_STATUS_NOT_INDEXED
            ],
            list(db.scalars(select(Media.media_id).where(Media.repository_id == repository_id))),
        )

    @staticmethod
    def _show_content_as_removed(db: Session, repository_id: int) -> None:
        """After a deletion that stopped once the search content was gone. Never raises."""
        try:
            RepositoryRepository.mark_content_as_removed(db, repository_id, CONTENT_REMOVED_MSG)
        except Exception as exc:  # noqa: BLE001  the caller raises what made it stop
            db.rollback()
            logger.error(f"Repository {repository_id} was kept, but its content is no longer searchable: {exc}")

    # ==================== ROUTER SERVICE METHODS ====================

    @staticmethod
    def get_repositories_list(app_id: int, db: Session) -> List[RepositoryListItemSchema]:
        """
        Get list of repositories for an app - business logic from router
        
        Args:
            app_id: Application ID
            db: Database session
            
        Returns:
            List of RepositoryListItemSchema instances
        """
        logger.info(f"List repositories service called for app_id: {app_id}")
        
        # Use repository to get repositories
        repositories = RepositoryRepository.get_by_app_id(db, app_id)

        # Dependency warnings (via each repository's silo): one lookup context for the whole list.
        lifecycle_ctx = ServiceLifecycleService.build_context(db, app_id)

        result = []
        for repo in repositories:
            resource_count = ResourceRepository.count_by_repository_id(db, repo.repository_id)
            
            if repo.silo and getattr(repo.silo, 'vector_db_type', None):
                repo_vector_db_type = repo.silo.vector_db_type
            else:
                repo_vector_db_type = 'PGVECTOR'

            result.append(RepositoryListItemSchema(
                repository_id=repo.repository_id,
                name=repo.name,
                type=repo.type,
                status=repo.status,
                created_at=repo.create_date,
                resource_count=resource_count,
                vector_db_type=repo_vector_db_type,
                lifecycle_warnings=ServiceLifecycleService.warnings_for_silo(
                    repo.silo.silo_id if repo.silo else None, lifecycle_ctx
                ),
            ))
        
        return result

    @staticmethod
    def _embedding_service_options(db: Session, app_id: int, warning_days: int) -> List[Dict[str, Any]]:
        """Embedding services (app + system) offered in the repository form, with lifecycle data."""
        app_es = EmbeddingServiceRepository.get_by_app_id(db, app_id)
        system_es = EmbeddingServiceRepository.get_system_services(db)
        return [
            {
                "service_id": s.service_id,
                "name": s.name,
                "is_system": is_system,
                **ServiceLifecycleService.option_fields(s, warning_days),
            }
            for is_system, services in ((False, app_es), (True, system_es))
            for s in services
        ]

    @staticmethod
    def _ai_service_options(db: Session, app_id: int, warning_days: int) -> List[Dict[str, Any]]:
        """AI services (app + system) offered as transcription / video services, with lifecycle data."""
        from repositories.ai_service_repository import AIServiceRepository
        services = AIServiceRepository.get_by_app_id(db, app_id) + AIServiceRepository.get_system_services(db)
        return [
            {
                "service_id": s.service_id,
                "name": s.name,
                "supports_video": s.supports_video,
                **ServiceLifecycleService.option_fields(s, warning_days),
            }
            for s in services
        ]

    @staticmethod
    def get_repository_detail(app_id: int, repository_id: int, db: Session) -> RepositoryDetailSchema:
        """
        Get detailed information about a repository - business logic from router
        
        Args:
            app_id: Application ID
            repository_id: Repository ID (0 for new repository)
            db: Database session
            
        Returns:
            RepositoryDetailSchema instance
            
        Raises:
            HTTPException: If repository not found
        """
        from fastapi import HTTPException, status
        
        if repository_id == 0:
            # New repository
            vector_db_options = VectorStoreFactory.get_available_type_options()
            warning_days = ServiceLifecycleService.warning_days(db)
            embedding_services = RepositoryService._embedding_service_options(db, app_id, warning_days)
            ai_services = RepositoryService._ai_service_options(db, app_id, warning_days)
            
            return RepositoryDetailSchema(
                repository_id=0,
                name="",
                type=None,
                status=None,
                created_at=None,
                resources=[],
                embedding_services=[],
                silo_id=None,
                metadata_fields=[],
                vector_db_type='PGVECTOR',
                vector_db_options=vector_db_options,
                media=[],
                ai_services=ai_services,
                transcription_service_id=None,
                video_ai_service_id=None,
                **SiloService.indexing_detail_fields(None),
            )
        
        # Existing repository
        repo = RepositoryRepository.get_by_id(db, repository_id)
        if not repo:
            raise HTTPException(
                status_code=status.HTTP_404_NOT_FOUND,
                detail=_REPOSITORY_NOT_FOUND
            )
        
        # Get resources
        resources_query = ResourceRepository.get_by_repository_id(db, repository_id)
        resources = []
        for resource in resources_query:
            resources.append({
                "resource_id": resource.resource_id,
                "name": resource.name,
                "uri": resource.uri,
                "file_type": resource.type or "unknown",
                "created_at": resource.create_date,
                "folder_id": resource.folder_id,
                "status": resource.status,
                "error_message": resource.error_message,
                "indexing_pending": resource.indexing_pending,
            })
        
        # One warning-days read and one lookup context for the whole detail
        lifecycle_ctx = ServiceLifecycleService.build_context(db, app_id)
        warning_days = lifecycle_ctx.warning_days

        # Service options for the form (with their end-of-service data)
        embedding_services = RepositoryService._embedding_service_options(db, app_id, warning_days)
        ai_services = RepositoryService._ai_service_options(db, app_id, warning_days)
        
        # Get folders for the repository
        from services.folder_service import FolderService
        folders_query = FolderService.get_all_folders_in_repository(repository_id, db)
        folders = [{"folder_id": f.folder_id, "name": f.name, "parent_folder_id": f.parent_folder_id} for f in folders_query]
        
        # Get media for the repository
        media_query = db.query(Media).filter(Media.repository_id == repository_id).all()
        media_list = []
        for m in media_query:
            media_dict = {
                'media_id': m.media_id,
                'name': m.name,
                'source_type': m.source_type,
                'source_url': m.source_url,
                'duration': m.duration,
                'language': m.language,
                'status': m.status,
                'error_message': m.error_message,
                'create_date': m.create_date,
                'processed_at': m.processed_at,
                'folder_id': m.folder_id
            }
            media_list.append(media_dict)

        # Get the current embedding service ID from the repository's silo
        embedding_service_id = None
        silo_id = None
        metadata_fields = []
        
        if repo.silo:
            silo_id = repo.silo.silo_id
            if repo.silo.embedding_service:
                embedding_service_id = repo.silo.embedding_service.service_id
            
            # Get metadata fields from silo's metadata definition (OutputParser)
            if (repo.silo.metadata_definition and repo.silo.metadata_definition.app_id == repo.app_id
                    and repo.silo.metadata_definition.fields):
                try:
                    parser_fields = repo.silo.metadata_definition.fields
                    if isinstance(parser_fields, dict) and 'fields' in parser_fields:
                        for field_data in parser_fields['fields']:
                            if isinstance(field_data, dict):
                                metadata_fields.append({
                                    "name": field_data.get('name', ''),
                                    "type": field_data.get('type', 'string'),
                                    "description": field_data.get('description', '')
                                })
                except Exception as e:
                    logger.warning(f"Error parsing metadata fields for repository {repository_id}: {str(e)}")
        
        vector_db_options = VectorStoreFactory.get_available_type_options()
        if repo.silo and getattr(repo.silo, 'vector_db_type', None):
            vector_db_type = repo.silo.vector_db_type
        else:
            vector_db_type = 'PGVECTOR'
        return RepositoryDetailSchema(
            repository_id=repo.repository_id,
            name=repo.name,
            type=repo.type,
            status=repo.status,
            created_at=repo.create_date,
            resources=resources,
            folders=folders,
            embedding_services=embedding_services,
            embedding_service_id=embedding_service_id,
            silo_id=silo_id,
            metadata_fields=metadata_fields,
            vector_db_type=vector_db_type,
            vector_db_options=vector_db_options,
            media=media_list,
            ai_services=ai_services,
            transcription_service_id=repo.transcription_service_id,
            video_ai_service_id=repo.video_ai_service_id,
            **SiloService.indexing_detail_fields(repo.silo),
            service_warnings=SiloService.service_warnings(repo.silo),
            lifecycle_warnings=ServiceLifecycleService.warnings_for_silo(silo_id, lifecycle_ctx),
        )

    @staticmethod
    def create_repository_router(
        app_id: int,
        repo_data: CreateRepositorySchema,
        db: Session,
    ) -> Repository:
        """
        Create a new repository — business logic called by POST / router endpoint.
        """
        from fastapi import HTTPException, status

        normalized_vector_db_type = None
        if repo_data.vector_db_type is not None:
            if not isinstance(repo_data.vector_db_type, str):
                raise HTTPException(
                    status_code=status.HTTP_422_UNPROCESSABLE_ENTITY,
                    detail="vector_db_type must be a string",
                )
            candidate_type = repo_data.vector_db_type.strip().upper()
            if candidate_type and candidate_type not in VectorStoreFactory.IMPLEMENTED_TYPES:
                raise HTTPException(
                    status_code=status.HTTP_422_UNPROCESSABLE_ENTITY,
                    detail=f"Unsupported vector_db_type '{candidate_type}'",
                )
            normalized_vector_db_type = candidate_type or None

        if repo_data.type == PLAYGROUND_MEDIA_REPO_TYPE:
            raise HTTPException(status_code=status.HTTP_422_UNPROCESSABLE_ENTITY, detail=_RESERVED_TYPE)

        repo = Repository()
        repo.app_id = app_id
        repo.name = repo_data.name
        repo.type = repo_data.type
        repo.status = repo_data.status or 'active'
        repo.create_date = datetime.now()

        return RepositoryService.create_repository(
            repo,
            repo_data.embedding_service_id,
            normalized_vector_db_type,
            db,
            transcription_service_id=repo_data.transcription_service_id,
            video_ai_service_id=repo_data.video_ai_service_id,
            indexing_settings=repo_data.indexing_settings(),
        )

    @staticmethod
    def update_repository_router(
        app_id: int,
        repository_id: int,
        repo_data: UpdateRepositorySchema,
        db: Session,
    ) -> Repository:
        """
        Update an existing repository — business logic called by PUT /{repository_id} router endpoint.
        vector_db_type is immutable after creation and is intentionally not part of UpdateRepositorySchema.
        """
        from fastapi import HTTPException, status

        repo = RepositoryRepository.get_by_id(db, repository_id)
        if not repo:
            raise HTTPException(
                status_code=status.HTTP_404_NOT_FOUND,
                detail=_REPOSITORY_NOT_FOUND,
            )

        if repo_data.type == PLAYGROUND_MEDIA_REPO_TYPE:
            raise HTTPException(status_code=status.HTTP_422_UNPROCESSABLE_ENTITY, detail=_RESERVED_TYPE)

        repo.name = repo_data.name
        if repo_data.type is not None:
            repo.type = repo_data.type
        if repo_data.status is not None:
            repo.status = repo_data.status
        if repo.silo:
            SiloService.apply_media_services(
                repo.silo, repo_data.transcription_service_id, repo_data.video_ai_service_id, app_id, db,
            )
            SiloService.apply_indexing_settings(repo.silo, repo_data.indexing_settings())

        return RepositoryService.update_repository(
            repo,
            repo_data.embedding_service_id,
            None,
            db,
        )

    @staticmethod
    def create_or_update_repository_router(
        app_id: int,
        repository_id: int,
        repo_data: CreateUpdateRepositorySchema,
        db: Session,
    ) -> Repository:
        """
        Create or update a repository — kept for backward compatibility.
        New callers should use create_repository_router / update_repository_router.
        """
        if repository_id == 0:
            return RepositoryService.create_repository_router(app_id, repo_data, db)
        return RepositoryService.update_repository_router(app_id, repository_id, repo_data, db)

    @staticmethod
    def delete_repository_router(repository_id: int, db: Session) -> bool:
        """
        Delete a repository using the router service layer
        
        Args:
            repository_id: Repository ID to delete
            db: Database session
            
        Returns:
            True if deletion was successful, False otherwise
        """
        repository = RepositoryRepository.get_by_id(db, repository_id)
        if not repository:
            return False
        
        try:
            RepositoryService.delete_repository(repository, db)
            return True
        except HTTPException:
            raise  # a busy repository answers 409
        except Exception as e:
            logger.error(f"Error deleting repository {repository_id}: {str(e)}")
            return False

    @staticmethod
    def search_repository_documents_router(
        repository_id: int,
        query: str,
        filter_metadata: Optional[Dict[str, Any]] = None,
        limit: int = 10,
        db: Session = None
    ) -> Dict[str, Any]:
        """
        Search documents in a repository by leveraging its associated silo
        
        Args:
            repository_id: Repository ID to search in
            query: Search query text
            filter_metadata: Optional metadata filters
            limit: Maximum number of results to return
            db: Database session
            
        Returns:
            Dictionary containing search results
            
        Raises:
            HTTPException: If repository or silo not found
        """
        # Get the repository
        repository = RepositoryRepository.get_by_id(db, repository_id)
        if not repository:
            from fastapi import HTTPException, status
            raise HTTPException(
                status_code=status.HTTP_404_NOT_FOUND,
                detail=f"Repository {repository_id} not found"
            )
        
        # Check if repository has an associated silo
        if not repository.silo_id:
            from fastapi import HTTPException, status
            raise HTTPException(
                status_code=status.HTTP_400_BAD_REQUEST,
                detail=f"Repository {repository_id} has no associated silo for searching"
            )
        
        # Use SiloService to perform the search
        from services.silo_service import SiloService
        
        try:
            # Get the silo to validate it exists
            silo = SiloService.get_silo(repository.silo_id, db)
            if not silo:
                from fastapi import HTTPException, status
                raise HTTPException(
                    status_code=status.HTTP_404_NOT_FOUND,
                    detail=f"Associated silo {repository.silo_id} not found"
                )
            
            # Perform the search using SiloService
            documents = SiloService.search_in_silo(
                silo_id=repository.silo_id,
                query=query,
                filter_metadata=filter_metadata,
                limit=limit,
                db=db
            )
            
            # Format results similar to silo search
            results = []
            for doc in documents:
                # Extract score from metadata if available
                score = doc.metadata.pop('_score', None) if '_score' in doc.metadata else None
                result = {
                    "page_content": doc.page_content,
                    "metadata": doc.metadata,
                    "score": score
                }
                results.append(result)
            
            return {
                "results": results,
                "total_count": len(results),
                "query": query,
                "repository_id": repository_id,
                "silo_id": repository.silo_id
            }
            
        except Exception as e:
            logger.error(f"Error searching repository {repository_id}: {str(e)}")
            from fastapi import HTTPException, status
            raise HTTPException(
                status_code=status.HTTP_500_INTERNAL_SERVER_ERROR,
                detail=f"Error searching repository: {str(e)}"
            ) 