from typing import List, Optional
from utils import logger
from models.media import Media
from sqlalchemy import select
from sqlalchemy.orm import Session

class MediaRepository:
    @staticmethod
    def create(media: Media, db: Session) -> Media:
        db.add(media)
        db.flush()
        return media
    
    @staticmethod
    def get_by_id(media_id: int, db: Session) -> Optional[Media]:
        return db.query(Media).filter(Media.media_id == media_id).first()
    
    @staticmethod
    def get_by_repository_id(repository_id: int, db: Session) -> List[Media]:
        return db.query(Media).filter(Media.repository_id == repository_id).all()

    @staticmethod
    def get_ids_in_folders(db: Session, folder_ids: List[int]) -> List[int]:
        """Ids of the media items in any of the folders."""
        statement = select(Media.media_id).where(Media.folder_id.in_(folder_ids))
        return list(db.scalars(statement.order_by(Media.media_id)))

    @staticmethod
    def list_by_repository_and_folder(
        repository_id: int,
        folder_id: Optional[int],
        db: Session,
    ) -> List[Media]:
        """List media for a repository with optional folder filtering."""
        query = db.query(Media).filter(Media.repository_id == repository_id)

        if folder_id is not None:
            if folder_id == 0:
                query = query.filter(Media.folder_id.is_(None))
            else:
                query = query.filter(Media.folder_id == folder_id)

        return query.order_by(Media.create_date.desc()).all()

    @staticmethod
    def get_file_paths(db: Session, repository_id: int, exclude_media_id: Optional[int] = None) -> List[str]:
        """Stored file paths of a repository's media."""
        statement = select(Media.file_path).where(
            Media.repository_id == repository_id, Media.file_path.is_not(None)
        )
        if exclude_media_id is not None:
            statement = statement.where(Media.media_id != exclude_media_id)
        return list(db.scalars(statement))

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
    def update_status(media_id: int, status: str, db: Session):
        """Update media status"""
        media = db.query(Media).filter(Media.media_id == media_id).first()
        if media:
            media.status = status
            db.commit()
            logger.info(f"Updated media {media_id} status to: {status}")
    
    @staticmethod
    def delete(media: Media, db: Session):
        db.delete(media)
        db.commit()