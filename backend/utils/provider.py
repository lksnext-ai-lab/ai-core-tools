"""Singleton access to the OIDC provider of the login IdP.

Only initialized when AICT_LOGIN=OIDC. In LOCAL mode the provider is not used.
"""

import os
from typing import Optional

from utils.log_safety import sanitize_for_log
from utils.logger import get_logger
from utils.oidc.keys import safe_url
from utils.oidc.provider import OIDCProvider
from utils.oidc.settings import OIDCSettings, load_login_settings, startup_warnings

logger = get_logger(__name__)

_provider_instance: Optional[OIDCProvider] = None


def load_provider_settings() -> Optional[OIDCSettings]:
    """Read and check the settings of the login IdP, logging the startup warnings.

    Returns:
        The settings, or None in LOCAL mode, where no OIDC_* or ENTRA_* variable is read.

    Raises:
        OIDCConfigurationError: Both providers configured, a setting missing or invalid.
    """
    # The same rule as AuthConfig: every value other than LOCAL means OIDC.
    if os.getenv("AICT_LOGIN", "OIDC").upper() == "LOCAL":
        return None
    settings = load_login_settings(os.environ)
    for warning in startup_warnings(os.environ, settings):
        logger.warning(warning)
    return settings


async def initialize_provider(settings: OIDCSettings) -> OIDCProvider:
    """Initialize the provider singleton; call during app startup.

    It does not wait for the IdP, so an unreachable one does not stop startup.
    """
    global _provider_instance

    if _provider_instance is not None:
        logger.warning("Provider already initialized, skipping re-initialization")
        return _provider_instance

    provider = OIDCProvider(settings)
    await provider.start()

    _provider_instance = provider
    # Not secret. They are what an operator compares with the browser's settings when tokens are refused.
    logger.info(
        "OIDC provider: kind=%s issuer=%s client_id=%s discovery=%s leeway=%ds require_verified_email=%s",
        settings.kind.value,
        safe_url(settings.issuer),
        sanitize_for_log(settings.client_id),
        safe_url(settings.discovery_url),
        settings.leeway_seconds,
        settings.require_verified_email,
    )
    return provider


async def shutdown_provider() -> None:
    """Shut down the provider singleton; call during app shutdown."""
    global _provider_instance

    if _provider_instance is None:
        logger.warning("No provider instance to shutdown")
        return

    try:
        await _provider_instance.aclose()
        logger.info("OIDC provider shutdown complete")
    except Exception as e:
        logger.error("Error shutting down provider: %s", type(e).__name__)
    finally:
        _provider_instance = None


def get_provider() -> OIDCProvider:
    """Return the provider singleton for use as a FastAPI dependency.

    Raises:
        RuntimeError: If ``initialize_provider()`` has not been called.
    """
    if _provider_instance is None:
        raise RuntimeError(
            "Provider not initialized. Call initialize_provider() during startup."
        )

    return _provider_instance
