from sqlalchemy.orm import Session
from models.embedding_service import EmbeddingService, EmbeddingProvider
from repositories.embedding_service_repository import EmbeddingServiceRepository
from schemas.embedding_service_schemas import (
    EmbeddingServiceListItemSchema,
    EmbeddingServiceDetailSchema,
    CreateUpdateEmbeddingServiceSchema
)
from core.export_constants import PLACEHOLDER_API_KEY
from utils.secret_utils import mask_api_key, is_masked_key
from utils.stored_api_key import apply_submitted_api_key
from tools.aws_bedrock_utils import build_extra_config, parse_extra_config
from typing import List, Optional, Dict, Any
from datetime import datetime
from utils.service_lifecycle import SERVICE_KIND_EMBEDDING, compute_lifecycle_status, to_utc
from services.service_lifecycle_service import ServiceLifecycleService
from schemas.service_lifecycle_schemas import ServiceLifecycleFieldsMixin

class EmbeddingServiceService:

    @staticmethod
    def _to_list_item(
        service: "EmbeddingService", is_system: bool = False, *, warning_days: int
    ) -> EmbeddingServiceListItemSchema:
        """Convert an EmbeddingService ORM instance to a list item schema."""
        needs_api_key = (
            not service.api_key
            or service.api_key == PLACEHOLDER_API_KEY
        )
        return EmbeddingServiceListItemSchema(
            service_id=service.service_id,
            name=service.name,
            provider=service.provider.value if hasattr(service.provider, 'value') else service.provider,
            model_name=service.description or "",
            created_at=service.create_date,
            needs_api_key=needs_api_key,
            is_system=is_system,
            last_error=service.last_error,
            last_error_at=service.last_error_at,
            end_of_service_at=to_utc(service.end_of_service_at),
            deprecation_notice=service.deprecation_notice,
            lifecycle_status=compute_lifecycle_status(service.end_of_service_at, warning_days).value,
        )

    @staticmethod
    def to_detail(
        service: "EmbeddingService", warning_days: int, providers: Optional[List[Dict[str, Any]]] = None
    ) -> EmbeddingServiceDetailSchema:
        """Convert an EmbeddingService ORM instance to the detail schema (masked key, lifecycle status)."""
        needs_api_key = (
            not service.api_key
            or service.api_key == PLACEHOLDER_API_KEY
        )
        extra_cfg = parse_extra_config(service.extra_config)
        return EmbeddingServiceDetailSchema(
            service_id=service.service_id,
            name=service.name,
            provider=service.provider.value if hasattr(service.provider, 'value') else service.provider,
            model_name=service.description or "",
            api_key=mask_api_key(service.api_key),
            base_url=service.endpoint or "",
            api_version=service.api_version,
            created_at=service.create_date,
            available_providers=providers or [],
            needs_api_key=needs_api_key,
            aws_access_key_id=extra_cfg.get("aws_access_key_id"),
            aws_region=extra_cfg.get("aws_region"),
            last_error=service.last_error,
            last_error_at=service.last_error_at,
            end_of_service_at=to_utc(service.end_of_service_at),
            deprecation_notice=service.deprecation_notice,
            lifecycle_status=compute_lifecycle_status(service.end_of_service_at, warning_days).value,
        )

    @staticmethod
    def apply_lifecycle_fields(
        service: "EmbeddingService", data: ServiceLifecycleFieldsMixin, actor_id: Optional[int] = None
    ) -> None:
        """Apply the end-of-service fields present in ``data`` (absent ones keep their value)."""
        ServiceLifecycleService.apply_lifecycle_fields(service, SERVICE_KIND_EMBEDDING, data, actor_id)

    @staticmethod
    def get_embedding_services_list(db: Session, app_id: int) -> List[EmbeddingServiceListItemSchema]:
        """Get list of embedding services for an app, plus platform-level system services."""
        app_services = EmbeddingServiceRepository.get_by_app_id(db, app_id)
        system_services = EmbeddingServiceRepository.get_system_services(db)

        warning_days = ServiceLifecycleService.warning_days(db)

        result = [
            EmbeddingServiceService._to_list_item(svc, is_system=False, warning_days=warning_days)
            for svc in app_services
        ]
        result += [
            EmbeddingServiceService._to_list_item(svc, is_system=True, warning_days=warning_days)
            for svc in system_services
        ]
        return result

    @staticmethod
    def get_embedding_service_detail(db: Session, app_id: int, service_id: int) -> Optional[EmbeddingServiceDetailSchema]:
        """Get detailed embedding service information"""
        if service_id == 0:
            # New embedding service
            providers = [{"value": p.value, "name": p.value} for p in EmbeddingProvider]
            
            return EmbeddingServiceDetailSchema(
                service_id=0,
                name="",
                provider=None,
                model_name="",
                api_key="",
                base_url="",
                created_at=None,
                available_providers=providers
            )
        
        # Existing embedding service
        service = EmbeddingServiceRepository.get_by_id_and_app_id(db, service_id, app_id)
        
        if not service:
            return None
        
        # Get available providers for the form
        providers = [{"value": p.value, "name": p.value} for p in EmbeddingProvider]
        
        return EmbeddingServiceService.to_detail(service, ServiceLifecycleService.warning_days(db), providers)

    @staticmethod
    def create_or_update_embedding_service(
        db: Session, 
        app_id: int, 
        service_id: int, 
        service_data: CreateUpdateEmbeddingServiceSchema,
        actor_id: Optional[int] = None,
    ) -> Optional[EmbeddingService]:
        """Create or update an embedding service"""
        if service_id == 0:
            # Create new embedding service
            service = EmbeddingService()
            service.app_id = app_id
            service.create_date = datetime.now()
        else:
            # Update existing embedding service
            service = EmbeddingServiceRepository.get_by_id_and_app_id(db, service_id, app_id)
            
            if not service:
                return None
        
        # Before the new provider and URL are set: a masked key only stays with the stored ones.
        apply_submitted_api_key(service, service_data.api_key, service_data.provider, service_data.base_url)
        # Update service data
        service.name = service_data.name
        service.provider = service_data.provider
        service.description = service_data.model_name
        service.endpoint = service_data.base_url
        service.api_version = service_data.api_version
        # Persist provider-specific identifiers (AWS Bedrock) as JSON.
        service.extra_config = build_extra_config(
            service_data.aws_access_key_id,
            service_data.aws_region,
        )
        EmbeddingServiceService.apply_lifecycle_fields(
            service, service_data, actor_id
        )
        
        if service_id == 0:
            service = EmbeddingServiceRepository.create(db, service)
            if service.end_of_service_at is not None:
                ServiceLifecycleService.log_change(
                    service, SERVICE_KIND_EMBEDDING, None, service.end_of_service_at, actor_id
                )
            return service
        else:
            return EmbeddingServiceRepository.update(db, service)

    @staticmethod
    def delete_embedding_service(db: Session, app_id: int, service_id: int) -> bool:
        """Delete an embedding service"""
        service = EmbeddingServiceRepository.get_by_id_and_app_id(db, service_id, app_id)

        if not service:
            return False

        EmbeddingServiceRepository.delete(db, service)
        return True

    @staticmethod
    def test_connection_with_config(config: dict) -> dict:
        """Test connection to an embedding service using provided configuration.

        Mirrors :meth:`AIServiceService.test_connection_with_config`: builds an
        embeddings client with the given credentials and runs a single
        ``embed_query`` call. The credentials are NOT persisted.
        """
        from tools.embeddingTools import get_embeddings_model
        from utils.logger import get_logger
        logger = get_logger(__name__)

        api_key = (config.get("api_key") or "").strip()
        provider = config.get("provider") or ""
        model_name = config.get("description") or ""
        endpoint = (config.get("endpoint") or "").strip()

        if not provider:
            return {"status": "error", "message": "Provider is required"}
        if not model_name:
            return {"status": "error", "message": "Model name is required"}
        if provider == EmbeddingProvider.GoogleCloud.value and not endpoint:
            return {"status": "error", "message": "Project ID is required for Google Cloud provider"}

        # Ollama runs locally and may not need an API key; every other
        # provider requires one to talk to its remote endpoint.
        requires_api_key = provider != EmbeddingProvider.Ollama.value
        if requires_api_key and (
            not api_key
            or api_key == PLACEHOLDER_API_KEY
            or is_masked_key(api_key)
        ):
            return {
                "status": "error",
                "message": (
                    "API key is required. Please configure a valid API key "
                    "before testing the connection."
                ),
            }

        class _MockEmbeddingService:
            def __init__(self, data):
                self.provider = data.get("provider")
                self.name = data.get("name")
                self.description = data.get("description")
                self.api_key = data.get("api_key")
                self.endpoint = data.get("endpoint")
                self.api_version = data.get("api_version")
                self.extra_config = data.get("extra_config")

        try:
            embeddings = get_embeddings_model(_MockEmbeddingService(config))
            embeddings.embed_query("ping")
            return {
                "status": "success",
                "message": "Successfully connected to embedding service.",
            }
        except Exception as e:
            logger.error(
                "Error testing embedding service connection (provider: %s): %s",
                provider,
                type(e).__name__,
            )
            return {"status": "error", "message": str(e)}

    # Legacy methods for backward compatibility
    @staticmethod
    def get_embedding_services_by_app_id(app_id):
        from db.database import SessionLocal
        session = SessionLocal()
        try:
            return EmbeddingServiceRepository.get_by_app_id(session, app_id)
        finally:
            session.close()

    @staticmethod
    def get_embedding_services():
        from db.database import SessionLocal
        session = SessionLocal()
        try:
            return EmbeddingServiceRepository.get_all(session)
        finally:
            session.close()
    
    @staticmethod
    def get_embedding_service(embedding_service_id):
        from db.database import SessionLocal
        session = SessionLocal()
        try:
            return EmbeddingServiceRepository.get_by_id(session, embedding_service_id)
        finally:
            session.close()
    
    @staticmethod
    def create_embedding_service(embedding_service):
        from db.database import SessionLocal
        session = SessionLocal()
        try:
            return EmbeddingServiceRepository.create(session, embedding_service)
        finally:
            session.close()

    @staticmethod
    def delete_by_app_id(app_id):
        from db.database import SessionLocal
        session = SessionLocal()
        try:
            EmbeddingServiceRepository.delete_by_app_id(session, app_id)
        finally:
            session.close() 