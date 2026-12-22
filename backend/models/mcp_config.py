from sqlalchemy import Column, Integer, String, ForeignKey, DateTime, JSON, Boolean, UniqueConstraint
from sqlalchemy.orm import relationship
from db.database import Base
from datetime import datetime
import json

class MCPConfig(Base):
    """MCP Client Configuration model - Simplified"""
    __tablename__ = 'MCPConfig'

    config_id = Column(Integer, primary_key=True)
    name = Column(String(100), nullable=False)
    description = Column(String(1000))
    config = Column(JSON, nullable=False)  # Full MCP server config as JSON
    ssl_verify = Column(Boolean, default=True, nullable=False, server_default='true')  # Whether to verify SSL certificates
    # Admin-published snapshot with the saved connection identity and per-server results.
    tools_catalog = Column(JSON, nullable=True)
    tools_catalog_updated_at = Column(DateTime, nullable=True)
    
    # Timestamps
    create_date = Column(DateTime, default=datetime.now)
    update_date = Column(DateTime, default=datetime.now, onupdate=datetime.now)
    
    # Foreign keys and relationships
    app_id = Column(Integer, ForeignKey('App.app_id'))
    app = relationship('App', back_populates='mcp_configs')
    agent_associations = relationship('AgentMCP', back_populates='mcp')
    
    def get_associated_agents(self):
        """Retrieve all agents associated with this MCPConfig."""
        return [association.agent for association in self.agent_associations]

    def to_connection_dict(self) -> dict:
        """Convert the model to a connection dictionary format expected by MultiServerMCPClient
        
        The config field should contain the full MCP server configuration, e.g.:
        {
            "playwright": {
                "command": "npx",
                "args": ["@playwright/mcp@latest", "--isolated"]
            }
        }
        """
        if isinstance(self.config, dict):
            return self.config
        elif isinstance(self.config, str):
            return json.loads(self.config)
        return {}


class MCPToolProfile(Base):
    """Named selection of exact tool references on a saved MCP connection."""

    __tablename__ = 'mcp_tool_profiles'

    profile_id = Column(Integer, primary_key=True)
    config_id = Column(
        Integer, ForeignKey('MCPConfig.config_id', name='fk_mcp_tool_profiles_config', ondelete='CASCADE'),
        nullable=False,
    )
    name = Column(String(100), nullable=False)
    tools = Column(JSON, nullable=False)

    __table_args__ = (
        UniqueConstraint('config_id', 'name', name='uq_mcp_tool_profiles_config_name'),
        UniqueConstraint('config_id', 'profile_id', name='uq_mcp_tool_profiles_config_profile'),
    )