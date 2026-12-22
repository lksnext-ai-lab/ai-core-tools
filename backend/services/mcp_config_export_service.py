"""Service for exporting MCP Configurations."""

import json
from typing import Any, Optional
from sqlalchemy.orm import Session
from core.export_constants import MCP_PROFILE_EXPORT_VERSION
from models.mcp_config import MCPConfig
from schemas.export_schemas import (
    ExportMCPConfigSchema,
    MCPConfigExportFileSchema,
)
from services.base_export_service import BaseExportService
from repositories.mcp_config_repository import MCPConfigRepository
import logging

logger = logging.getLogger(__name__)


class MCPConfigExportService(BaseExportService):
    """Service for exporting MCP Configurations."""

    # Sensitive keys to remove during export (case-insensitive)
    SENSITIVE_KEYS = [
        'api_key', 'apikey', 'api-key',
        'token', 'access_token', 'accesstoken', 'bearer', 'bearer_token',
        'password', 'pass', 'pwd',
        'secret', 'client_secret', 'clientsecret',
        'auth', 'authorization', 'auth_token',
        'credential', 'credentials', 'creds',
        'private_key', 'privatekey'
    ]

    def __init__(self, session: Session):
        """Initialize MCP Config export service.

        Args:
            session: SQLAlchemy database session
        """
        super().__init__(session)
        self.mcp_config_repo = MCPConfigRepository()

    @classmethod
    def _sanitize_config_json(cls, value: Any) -> Any:
        """Copy MCP configuration JSON without sensitive keys."""
        if isinstance(value, dict):
            return cls.sanitize_connections(value)
        if isinstance(value, list):
            return [cls._sanitize_config_json(item) for item in value]
        return value

    @classmethod
    def sanitize_connections(cls, connections: dict) -> dict:
        return {
            key: cls._sanitize_config_json(value)
            for key, value in connections.items()
            if key.lower() not in cls.SENSITIVE_KEYS
        }

    def export_mcp_config(
        self, config_id: int, app_id: int, user_id: Optional[int] = None
    ) -> MCPConfigExportFileSchema:
        """Export MCP Configuration to JSON structure.

        Args:
            config_id: ID of MCP config to export
            app_id: App ID (for permission check)
            user_id: User ID (for permission check, optional)

        Returns:
            MCPConfigExportFileSchema: Export file structure

        Raises:
            ValueError: If config not found or permission denied
        """
        # Load MCP config
        mcp_config = self.mcp_config_repo.get_by_id_and_app_id(
            self.session, config_id, app_id
        )
        if not mcp_config:
            raise ValueError(
                f"MCP Config with ID {config_id} not found in app {app_id}"
            )

        from services.mcp_policy_portability import export_profile_definitions, read_profile_definitions

        profiles = export_profile_definitions(self.session, mcp_config, app_id)

        # Sanitize config JSON
        config_str = None
        if mcp_config.config:
            try:
                # Parse JSON from database
                if isinstance(mcp_config.config, str):
                    config_dict = json.loads(mcp_config.config)
                else:
                    config_dict = mcp_config.config

                # Sanitize sensitive keys
                sanitized_config = self._sanitize_config_json(config_dict)

                # Convert back to JSON string
                config_str = json.dumps(sanitized_config)
            except (json.JSONDecodeError, TypeError) as e:
                logger.warning(
                    f"Failed to parse config JSON for MCP Config {config_id}: {e}"
                )
                # For safety, don't export unparseable config
                config_str = None

        # Create export schema
        export_config = ExportMCPConfigSchema(
            name=mcp_config.name,
            description=mcp_config.description,
            config=config_str,
            ssl_verify=mcp_config.ssl_verify is not False,
        )
        if profiles:
            export_config.tool_profiles = profiles
            read_profile_definitions(export_config, MCP_PROFILE_EXPORT_VERSION)

        # Create export file with metadata
        export_file = MCPConfigExportFileSchema(
            metadata=self.create_metadata(user_id, app_id),
            mcp_config=export_config,
        )
        if profiles:
            export_file.metadata.export_version = MCP_PROFILE_EXPORT_VERSION

        logger.info(
            f"Exported MCP Config '{mcp_config.name}' (ID: {config_id}) "
            f"from app {app_id}"
        )

        return export_file
