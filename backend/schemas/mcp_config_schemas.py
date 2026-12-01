from pydantic import BaseModel, ConfigDict, Field, field_validator
from typing import Optional, Literal
from datetime import datetime


# ==================== MCP CONFIG SCHEMAS ====================

class MCPConfigListItemSchema(BaseModel):
    """Schema for MCP config list items"""
    config_id: int
    name: str
    description: Optional[str] = ""
    created_at: Optional[datetime] = None
    
    model_config = ConfigDict(from_attributes=True)


class MCPConfigDetailSchema(BaseModel):
    """Schema for detailed MCP config information"""
    config_id: int
    name: str
    description: Optional[str] = ""
    config: str  # JSON string containing the full MCP server configuration
    ssl_verify: bool = True
    created_at: Optional[datetime] = None
    
    model_config = ConfigDict(from_attributes=True)


class CreateUpdateMCPConfigSchema(BaseModel):
    """Schema for creating or updating an MCP config"""
    name: str
    description: Optional[str] = ""
    config: str  # JSON string containing the full MCP server configuration
    ssl_verify: bool = True

    @field_validator("config", mode="before")
    @classmethod
    def _strip_config_envelope(cls, v):
        # Trim whitespace at both ends only — preserves the JSON structure
        # but cleans up trailing newlines from copy-paste of multi-line configs.
        # Inner credentials embedded in the JSON keep their original form.
        return v.strip() if isinstance(v, str) else v


class MCPCatalogToolSchema(BaseModel):
    name: str
    description: str = ""


class MCPCatalogServerSchema(BaseModel):
    server: str
    source: Literal["live", "published"]
    status: Literal["complete", "empty", "failed", "unpublished"]
    tools: list[MCPCatalogToolSchema] = Field(default_factory=list)


class MCPConfigCatalogSchema(BaseModel):
    config_id: int
    status: Literal["complete", "empty", "partial", "failed", "unpublished"]
    servers: list[MCPCatalogServerSchema]
    published_at: datetime | None = None
