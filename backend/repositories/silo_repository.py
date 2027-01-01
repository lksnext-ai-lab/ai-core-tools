from typing import Dict, Optional, List, Set
from sqlalchemy import exists, select
from sqlalchemy.orm import Session
from models.repository import PLAYGROUND_MEDIA_REPO_TYPE, Repository
from models.silo import Silo
from models.output_parser import OutputParser
from models.embedding_service import EmbeddingService
from utils.logger import get_logger
from repositories.output_parser_repository import OutputParserRepository
from repositories.embedding_service_repository import EmbeddingServiceRepository

logger = get_logger(__name__)


class SiloRepository:
    """Repository class for Silo database operations"""
    
    @staticmethod
    def get_by_id(silo_id: int, db: Session) -> Optional[Silo]:
        """
        Retrieve a silo by its ID
        """
        return db.query(Silo).filter(Silo.silo_id == silo_id).first()
    
    @staticmethod
    def visible_clause():
        """SQL clause: the silo is NOT the hidden temp silo of a playground / Chat conversation.

        Temp silos (the silo of a ``Repository`` of type ``playground_media``) belong to ONE conversation of ONE user
        and are reachable only through ``PlaygroundMediaService``. Every App-scoped listing / lookup that a user, an
        API key or an agent form can reach must add this clause; internal paths (media service, cleanup, App delete
        cascade, lifecycle counts) deliberately do not.
        """
        return ~exists().where(
            Repository.silo_id == Silo.silo_id, Repository.type == PLAYGROUND_MEDIA_REPO_TYPE
        )

    @staticmethod
    def is_temp_silo(silo_id: int, db: Session) -> bool:
        """Whether ``silo_id`` is the hidden temp silo of a playground / Chat conversation."""
        return db.execute(
            select(
                exists().where(Repository.silo_id == silo_id, Repository.type == PLAYGROUND_MEDIA_REPO_TYPE)
            )
        ).scalar_one()

    @staticmethod
    def get_visible_by_id(silo_id: int, db: Session) -> Optional[Silo]:
        """A silo by id unless it is a hidden conversation temp silo (one query)."""
        return db.query(Silo).filter(Silo.silo_id == silo_id, SiloRepository.visible_clause()).first()

    @staticmethod
    def get_visible_ids_by_names(names: List[str], app_id: int, db: Session) -> Dict[str, int]:
        """Name -> id of the user-visible silos of the app with those names (one query).

        The oldest one when several share a name.
        """
        rows = (
            db.query(Silo.name, Silo.silo_id)
            .filter(Silo.name.in_(set(names)), Silo.app_id == app_id, SiloRepository.visible_clause())
            .order_by(Silo.silo_id.desc())  # The lowest id is written last and wins
            .all()
        )
        return {name: silo_id for name, silo_id in rows}

    @staticmethod
    def filter_visible_ids_of_app(silo_ids: Set[int], app_id: int, db: Session) -> Set[int]:
        """The ids that are user-visible silos of the app."""
        rows = db.query(Silo.silo_id).filter(
            Silo.silo_id.in_(silo_ids), Silo.app_id == app_id, SiloRepository.visible_clause()
        ).all()
        return {silo_id for (silo_id,) in rows}

    @staticmethod
    def get_ids_with_repository(silo_ids: List[int], db: Session) -> Set[int]:
        """The ids of the silos that belong to a repository (one query)."""
        rows = db.query(Repository.silo_id).filter(Repository.silo_id.in_(silo_ids)).all()
        return {silo_id for (silo_id,) in rows}

    @staticmethod
    def get_by_app_id(app_id: int, db: Session) -> List[Silo]:
        """
        Retrieve the user-visible silos of an app (hidden temp silos of conversations are excluded).
        """
        return db.query(Silo).filter(Silo.app_id == app_id, SiloRepository.visible_clause()).all()
    
    @staticmethod
    def create(silo: Silo, db: Session) -> Silo:
        """
        Create a new silo
        """
        db.add(silo)
        db.commit()
        db.refresh(silo)
        return silo
    
    @staticmethod
    def update(silo: Silo, db: Session) -> Silo:
        """
        Update an existing silo
        """
        db.add(silo)
        db.commit()
        db.refresh(silo)
        return silo
    
    @staticmethod
    def delete(silo_id: int, db: Session) -> bool:
        """
        Delete a silo by its ID
        """
        silo = db.query(Silo).filter(Silo.silo_id == silo_id).first()
        if not silo:
            return False
        db.delete(silo)
        db.commit()
        return True
    
    @staticmethod
    def get_output_parsers_by_app_id(app_id: int, db: Session) -> List[OutputParser]:
        """
        Get all output parsers for a specific app (using existing repository)
        """
        parser_repo = OutputParserRepository()
        return parser_repo.get_by_app_id(db, app_id)
    
    @staticmethod
    def get_embedding_services_by_app_id(app_id: int, db: Session) -> List[EmbeddingService]:
        """
        Get all embedding services for a specific app (using existing repository)
        """
        return EmbeddingServiceRepository.get_by_app_id(db, app_id)
    
    @staticmethod
    def get_output_parser_by_id(parser_id: int, db: Session) -> Optional[OutputParser]:
        """
        Get an output parser by its ID (using existing repository)
        """
        parser_repo = OutputParserRepository()
        return parser_repo.get_by_id(db, parser_id)
    
    @staticmethod
    def get_embedding_service_by_id(service_id: int, db: Session) -> Optional[EmbeddingService]:
        """
        Get an embedding service by its ID (using existing repository)
        """
        return EmbeddingServiceRepository.get_by_id(db, service_id)
    
    @staticmethod
    def get_form_data_for_silo(app_id: int, silo_id: int, db: Session) -> dict:
        """
        Get form data needed for silo editing (consolidating multiple queries)
        """
        output_parsers = SiloRepository.get_output_parsers_by_app_id(app_id, db)
        silo = SiloRepository.get_by_id(silo_id, db) if silo_id != 0 else None
        embedding_services = SiloRepository.get_embedding_services_by_app_id(app_id, db)
        system_embedding_services = EmbeddingServiceRepository.get_system_services(db)

        return {
            'output_parsers': output_parsers,
            'silo': silo,
            'embedding_services': embedding_services,
            'system_embedding_services': system_embedding_services,
        }
