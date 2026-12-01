"""Platform-admin operations for blocking and deleting apps."""

from typing import Optional

from sqlalchemy.orm import Session

from models.app import App
from models.api_key import APIKey
from repositories.api_key_repository import APIKeyRepository
from repositories.app_repository import AppRepository
from utils.logger import get_logger

logger = get_logger(__name__)


def _set_api_keys_blocked(api_keys: list[APIKey], blocked: bool) -> None:
    for api_key in api_keys:
        if blocked and api_key.is_active:
            api_key.is_active = False
            api_key.disabled_by_app = True
        elif not blocked and api_key.disabled_by_app:
            api_key.is_active = True
            api_key.disabled_by_app = False


class AdminAppManagementService:
    def __init__(self, db: Session):
        self.db = db
        self.app_repository = AppRepository(db)
        self.api_key_repository = APIKeyRepository()

    def set_blocked(self, app_id: int, blocked: bool) -> Optional[App]:
        """Block/unblock app access and disable/restore its API keys atomically."""
        app = self.app_repository.get_by_id(app_id)
        if app is None:
            return None
        if app.is_admin_blocked == blocked:
            return app

        try:
            api_keys = self.api_key_repository.get_by_app_id(self.db, app_id)
            _set_api_keys_blocked(api_keys, blocked)

            app.is_admin_blocked = blocked
            self.db.add(app)
            self.db.commit()
            self.db.refresh(app)
        except Exception:
            self.db.rollback()
            logger.exception("Failed to change admin block status for app %s", app_id)
            raise

        logger.info("Admin %s app %s", "blocked" if blocked else "unblocked", app_id)
        return app

    def delete_app(self, app_id: int) -> Optional[bool]:
        """Block an app before invoking the existing cascade-delete workflow."""
        app = self.app_repository.get_by_id(app_id)
        if app is None:
            return None

        self.set_blocked(app_id, True)

        from services.app_service import AppService

        return AppService(self.db).delete_app(app_id)
