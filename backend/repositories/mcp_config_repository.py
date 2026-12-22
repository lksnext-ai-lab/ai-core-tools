from typing import Optional, List
from sqlalchemy import func, select
from sqlalchemy.orm import Session
from models.mcp_config import MCPConfig, MCPToolProfile
from models.agent import AgentMCP, AgentMCPToolProfile, MCP_TOOLS_MODE_CUSTOM


class MCPConfigRepository:

    @staticmethod
    def lock_configs(db: Session, app_id: int, config_ids: set[int]) -> dict[int, MCPConfig]:
        if not config_ids:
            return {}
        stmt = (
            select(MCPConfig)
            .where(MCPConfig.app_id == app_id, MCPConfig.config_id.in_(config_ids))
            .order_by(MCPConfig.config_id)
            .with_for_update()
            .execution_options(populate_existing=True)
        )
        return {config.config_id: config for config in db.scalars(stmt)}

    @staticmethod
    def tool_profiles(
        db: Session, app_id: int, config_id: int, profile_ids: list[int] | None = None,
    ) -> list[tuple[MCPToolProfile, int]]:
        usage = (
            select(func.count())
            .where(
                AgentMCPToolProfile.config_id == MCPToolProfile.config_id,
                AgentMCPToolProfile.profile_id == MCPToolProfile.profile_id,
            )
            .correlate(MCPToolProfile)
            .scalar_subquery()
        )
        stmt = (
            select(MCPToolProfile, usage)
            .join(MCPConfig, MCPConfig.config_id == MCPToolProfile.config_id)
            .where(MCPConfig.app_id == app_id, MCPToolProfile.config_id == config_id)
            .order_by(MCPToolProfile.profile_id)
        )
        if profile_ids is not None:
            stmt = stmt.where(MCPToolProfile.profile_id.in_(profile_ids))
        return [(profile, count) for profile, count in db.execute(stmt)]

    @staticmethod
    def restricted_tool_refs(db: Session, config: MCPConfig) -> list[list[dict[str, str]]]:
        custom = select(AgentMCP.allowed_tools).where(
            AgentMCP.config_id == config.config_id, AgentMCP.tools_mode == MCP_TOOLS_MODE_CUSTOM,
        )
        profiles = select(MCPToolProfile.tools).where(MCPToolProfile.config_id == config.config_id)
        return [refs for stmt in (custom, profiles) for refs in db.scalars(stmt) if isinstance(refs, list)]
    
    @staticmethod
    def get_all_by_app_id(db: Session, app_id: int) -> List[MCPConfig]:
        """Get all MCP configs for a specific app"""
        return db.query(MCPConfig).filter(MCPConfig.app_id == app_id).all()

    @staticmethod
    def find_by_name(db: Session, name: str, app_id: int, *, lock: bool = False) -> list[MCPConfig]:
        stmt = select(MCPConfig).where(MCPConfig.name == name, MCPConfig.app_id == app_id)
        if lock:
            stmt = stmt.with_for_update().execution_options(populate_existing=True)
        return list(db.scalars(stmt.limit(2)))

    @staticmethod
    def get_by_id_and_app_id(db: Session, config_id: int, app_id: int) -> Optional[MCPConfig]:
        """Get a specific MCP config by ID and app ID"""
        return db.query(MCPConfig).filter(
            MCPConfig.config_id == config_id,
            MCPConfig.app_id == app_id
        ).first()

    @staticmethod
    def get_valid_config_ids_for_app(db: Session, config_ids: List[int], app_id: int) -> List[int]:
        """Filter ``config_ids`` down to those that exist and belong to ``app_id``.

        Used to scope agent-to-MCPConfig associations: without this filter, a caller
        could attach another tenant's MCP config to their own agent (IDOR).
        """
        if not config_ids:
            return []
        query = db.query(MCPConfig.config_id).filter(
            MCPConfig.config_id.in_(config_ids),
            MCPConfig.app_id == app_id
        )
        return [id for (id,) in query]

    @staticmethod
    def lock_for_catalog_publish(db: Session, app_id: int, config_id: int) -> MCPConfig | None:
        return MCPConfigRepository.lock_configs(db, app_id, {config_id}).get(config_id)

    @staticmethod
    def create(db: Session, config: MCPConfig) -> MCPConfig:
        """Create a new MCP config"""
        db.add(config)
        db.commit()
        db.refresh(config)
        return config

    @staticmethod
    def update(db: Session, config: MCPConfig) -> MCPConfig:
        """Update an existing MCP config"""
        db.add(config)
        db.commit()
        db.refresh(config)
        return config

    @staticmethod
    def save_with_tool_profiles(db: Session, config: MCPConfig, definitions: dict[str, list[dict[str, str]]]) -> MCPConfig:
        db.add(config)
        db.flush()
        db.add_all(MCPToolProfile(config_id=config.config_id, name=name, tools=tools) for name, tools in definitions.items())
        db.commit()
        db.refresh(config)
        return config

    @staticmethod
    def delete(db: Session, config: MCPConfig) -> None:
        """Delete an MCP config"""
        db.query(AgentMCP).filter(AgentMCP.config_id == config.config_id).delete(synchronize_session=False)
        db.delete(config)
        db.commit()

    @staticmethod
    def delete_by_id_and_app_id(db: Session, config_id: int, app_id: int) -> bool:
        """Delete an MCP config by ID and app ID"""
        config = MCPConfigRepository.lock_configs(db, app_id, {config_id}).get(config_id)
        if config:
            MCPConfigRepository.delete(db, config)
            return True
        return False
