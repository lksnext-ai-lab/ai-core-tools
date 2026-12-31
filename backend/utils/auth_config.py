"""Authentication configuration loaded from environment variables."""

import os

from dotenv import load_dotenv

load_dotenv()

from utils.logger import get_logger  # noqa: E402

logger = get_logger(__name__)


class AuthConfig:
    """Login mode and session settings. The identity provider's own settings are in ``utils.oidc.settings``."""

    FRONTEND_URL: str = 'http://localhost:5173'

    JWT_ALGORITHM: str = "HS256"
    JWT_EXPIRATION_HOURS: int = 24

    LOGIN_MODE: str = "OIDC"

    @classmethod
    def load_config(cls):
        """Load configuration from environment variables"""
        cls.FRONTEND_URL = os.getenv('FRONTEND_URL', cls.FRONTEND_URL)

        cls.JWT_ALGORITHM = os.getenv('JWT_ALGORITHM', cls.JWT_ALGORITHM)
        cls.JWT_EXPIRATION_HOURS = int(os.getenv('JWT_EXPIRATION_HOURS', cls.JWT_EXPIRATION_HOURS))

        cls.LOGIN_MODE = os.getenv('AICT_LOGIN', 'OIDC').upper()
        if cls.LOGIN_MODE == 'FAKE':
            raise RuntimeError(
                "AICT_LOGIN=FAKE mode has been retired. "
                "Use AICT_LOGIN=LOCAL (self-hosted email+password) or AICT_LOGIN=OIDC."
            )
        if cls.LOGIN_MODE not in ['OIDC', 'LOCAL']:
            logger.warning(f"Invalid AICT_LOGIN value '{cls.LOGIN_MODE}', defaulting to OIDC")
            cls.LOGIN_MODE = 'OIDC'

        logger.info(f"[LOCK] Login mode: {cls.LOGIN_MODE}")


AuthConfig.load_config()
