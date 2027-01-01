from typing import Optional, List, Dict, Any, Set, Tuple
from sqlalchemy import update
from sqlalchemy.exc import SQLAlchemyError
from sqlalchemy.orm import Session, joinedload, selectinload
from repositories.a2a_connection_repository import A2AConnectionRepository
from models.agent import Agent, AgentMCP, AgentSilo, AgentTool, AgentSkill
from models.middleware import AgentMiddleware
from models.ocr_agent import OCRAgent
from models.ai_service import AIService
from models.sandbox_service import SandboxService
from models.silo import Silo
from models.output_parser import OutputParser
from models.mcp_config import MCPConfig
from models.skill import Skill
from repositories.ai_service_repository import AIServiceRepository
from repositories.sandbox_service_repository import SandboxServiceRepository
from repositories.silo_repository import SiloRepository
from repositories.output_parser_repository import OutputParserRepository
from repositories.mcp_config_repository import MCPConfigRepository
from repositories.skill_repository import SkillRepository
from repositories.middleware_repository import MiddlewareRepository
from utils.logger import get_logger
from utils.service_lifecycle import to_utc

logger = get_logger(__name__)


class AgentRepository:
    """Repository class for Agent database operations"""
    
    # ==================== BASIC AGENT OPERATIONS ====================

    @staticmethod
    def visible_agents_clause():
        """SQL clause selecting user-visible agents (excludes the hidden internal chat agent).

        Apply to every listing / lookup that must never expose the internal chat agent.
        """
        return Agent.visible_clause()

    @staticmethod
    def get_internal_chat_ids(db: Session, agent_ids: List[int]) -> Set[int]:
        """Return the subset of ``agent_ids`` that are hidden internal chat agents."""
        if not agent_ids:
            return set()
        rows = db.query(Agent.agent_id).filter(
            Agent.agent_id.in_(list(agent_ids)), Agent.internal_chat_clause()
        ).all()
        return {agent_id for (agent_id,) in rows}

    @staticmethod
    def get_by_id(db: Session, agent_id: int) -> Optional[Agent]:
        """Get agent by ID from Agent table.

        Raw lookup: it INCLUDES internal chat agents. Only for cascade deletion and code that
        is already protected by a visibility guard; prefer ``get_agent_by_id_and_type``.
        """
        return db.query(Agent).filter(Agent.agent_id == agent_id).first()
    
    @staticmethod
    def get_ocr_agent_by_id(db: Session, agent_id: int) -> Optional[OCRAgent]:
        """Get OCR agent by ID from OCRAgent table (raw; the internal chat agent is never an OCR agent)"""
        return db.query(OCRAgent).filter(OCRAgent.agent_id == agent_id).first()

    @staticmethod
    def existing_ids(db: Session, candidate_ids: list[int]) -> set[int]:
        """Returns the subset of `candidate_ids` that still exist in `Agent`.

        `OCRAgent` is single-table-inheritance-joined on `Agent.agent_id`
        (every `OCRAgent` row has a matching `Agent` row), so a plain
        `Agent.agent_id` lookup covers both. Used by the A2A maintenance
        worker's orphan sweep (step_018) via `asyncio.to_thread`.
        """
        if not candidate_ids:
            return set()
        rows = db.query(Agent.agent_id).filter(Agent.agent_id.in_(candidate_ids)).all()
        return {row[0] for row in rows}

    @staticmethod
    def any_exists(db: Session) -> bool:
        """True if at least one agent row exists (A2A orphan-sweep sanity guard)."""
        return db.query(Agent.agent_id).limit(1).first() is not None
    
    @staticmethod
    def get_agent_by_id_and_type(
        db: Session, agent_id: int, agent_type: str = 'basic', include_internal: bool = False
    ) -> Agent | OCRAgent:
        """Get agent by ID and type.

        Args:
            include_internal: when False (default) the internal chat agent is treated as not found
                (filtered in SQL, for both the Agent and the OCRAgent lookups).
        """
        def _basic() -> Optional[Agent]:
            query = db.query(Agent).filter(Agent.agent_id == agent_id)
            if not include_internal:
                query = query.filter(Agent.visible_clause())
            return query.first()

        def _ocr() -> Optional[OCRAgent]:
            query = db.query(OCRAgent).filter(OCRAgent.agent_id == agent_id)
            if not include_internal:
                query = query.filter(OCRAgent.visible_clause())
            return query.first()

        if agent_type == 'ocr' or agent_type == 'ocr_agent':
            return _ocr()
        if agent_type == 'basic' or agent_type == 'agent':
            return _basic()
        return _basic() or _ocr()

    @staticmethod
    def get_by_app_id(db: Session, app_id: int) -> List[Agent]:
        """Get all agents for a specific app"""
        return (
            db.query(Agent)
            .options(selectinload(Agent.silo_associations))
            .filter(Agent.app_id == app_id, AgentRepository.visible_agents_clause())
            .order_by(Agent.create_date.desc())
            .all()
        )
    
    @staticmethod
    def get_tool_agents_by_app_id(db: Session, app_id: int, exclude_agent_id: Optional[int] = None) -> List[Agent]:
        """Get agents that are marked as tools for a specific app"""
        query = db.query(Agent).filter(
            Agent.app_id == app_id,
            Agent.is_tool == True,
            AgentRepository.visible_agents_clause(),
        )
        if exclude_agent_id:
            query = query.filter(Agent.agent_id != exclude_agent_id)
        
        return query.all()
    
    @staticmethod
    def lock_for_update(db: Session, agent: Agent) -> None:
        """Lock the agent row until the transaction ends and reload the agent.

        ``FOR NO KEY UPDATE``: rows that only reference the agent (e.g. a new conversation) are not blocked.
        """
        db.refresh(agent, with_for_update={"key_share": True})

    @staticmethod
    def get_attached_silos(db: Session, agent_id: int) -> List[AgentSilo]:
        """The agent's silo associations in order, with what the agent form shows of each silo."""
        return (
            db.query(AgentSilo)
            .options(
                joinedload(AgentSilo.silo).joinedload(Silo.metadata_definition),
                joinedload(AgentSilo.silo).selectinload(Silo.repository),
            )
            .filter(AgentSilo.agent_id == agent_id)
            .order_by(AgentSilo.position, AgentSilo.silo_id)
            .all()
        )

    @staticmethod
    def turn_off_saving(db: Session, silo_ids: Set[int]) -> List[Tuple[str, str]]:
        """Turn "save files" off on every attachment of these silos. The caller commits.

        For when the repository of a silo changes: the setting was given for that repository only.

        Returns:
            ``(agent name, silo name)`` of the attachments that had it on.
        """
        # One statement: an attachment removed meanwhile is ignored instead of failing.
        rows = db.execute(
            update(AgentSilo)
            .where(
                AgentSilo.agent_id == Agent.agent_id,
                AgentSilo.silo_id == Silo.silo_id,
                AgentSilo.silo_id.in_(silo_ids),
                AgentSilo.can_save_files,
            )
            .values(can_save_files=False)
            .returning(AgentSilo.silo_id, AgentSilo.agent_id, Agent.name, Silo.name)
            .execution_options(synchronize_session="fetch")
        ).all()
        return [(agent_name, silo_name) for _, _, agent_name, silo_name in sorted(rows, key=lambda row: row[:2])]

    @staticmethod
    def get_silo_ids_of_agents(db: Session, agent_ids: List[int], app_id: Optional[int] = None) -> Set[int]:
        """Ids of the silos attached to any of the agents; with ``app_id``, only agents of that App count."""
        query = db.query(AgentSilo.silo_id).filter(AgentSilo.agent_id.in_(agent_ids))
        if app_id is not None:
            query = query.join(Agent, Agent.agent_id == AgentSilo.agent_id).filter(Agent.app_id == app_id)
        return {silo_id for (silo_id,) in query.all()}

    @staticmethod
    def create(db: Session, agent: Agent) -> Agent:
        """Create a new agent"""
        db.add(agent)
        db.commit()
        db.refresh(agent)
        return agent
    
    @staticmethod
    def update(db: Session, agent: Agent) -> Agent:
        """Update an existing agent"""
        db.add(agent)
        db.commit()
        db.refresh(agent)
        return agent
    
    @staticmethod
    def delete(db: Session, agent: Agent) -> bool:
        """Delete an agent"""
        try:
            return AgentRepository._delete_agent_with_associations(db, agent)
        except Exception:
            db.rollback()
            return False
    
    @staticmethod
    def delete_by_id(db: Session, agent_id: int) -> bool:
        """Delete an agent by its ID (checks both Agent and OCRAgent tables)"""
        try:
            # Check both Agent and OCRAgent tables
            agent = AgentRepository.get_by_id(db, agent_id)
            if not agent:
                agent = AgentRepository.get_ocr_agent_by_id(db, agent_id)
            
            if agent:
                return AgentRepository._delete_agent_with_associations(db, agent)
            return False
        except SQLAlchemyError:
            db.rollback()
            logger.exception("Could not delete agent %s", agent_id)
            return False

    @staticmethod
    def _delete_agent_with_associations(db: Session, agent: Agent | OCRAgent) -> bool:
        """Delete an agent and its association rows in a single transaction."""
        agent_id = agent.agent_id
        db.query(AgentMCP).filter(AgentMCP.agent_id == agent_id).delete(synchronize_session=False)
        db.query(AgentSkill).filter(AgentSkill.agent_id == agent_id).delete(synchronize_session=False)
        db.query(AgentTool).filter(AgentTool.agent_id == agent_id).delete(synchronize_session=False)
        # Remove all references to this agent as a tool (tool_id side).
        AgentRepository.remove_tool_references(db, agent_id)
        db.delete(agent)
        db.commit()
        return True
    
    # ==================== AGENT ASSOCIATIONS ====================
    
    @staticmethod
    def get_agent_tool_associations(db: Session, agent_id: int) -> List[AgentTool]:
        """Get all tool associations for an agent"""
        return db.query(AgentTool).filter(AgentTool.agent_id == agent_id).all()
    
    @staticmethod
    def get_agent_mcp_associations(db: Session, agent_id: int) -> List[AgentMCP]:
        """Get all MCP associations for an agent"""
        return db.query(AgentMCP).filter(AgentMCP.agent_id == agent_id).all()
    
    @staticmethod
    def delete_agent_tool_association(db: Session, association: AgentTool) -> None:
        """Delete an agent tool association"""
        db.delete(association)
    
    @staticmethod
    def delete_agent_mcp_association(db: Session, association: AgentMCP) -> None:
        """Delete an agent MCP association"""
        db.delete(association)

    @staticmethod
    def get_agent_skill_associations(db: Session, agent_id: int) -> List[AgentSkill]:
        """Get all skill associations for an agent"""
        return db.query(AgentSkill).filter(AgentSkill.agent_id == agent_id).all()

    @staticmethod
    def delete_agent_skill_association(db: Session, association: AgentSkill) -> None:
        """Delete an agent skill association"""
        db.delete(association)

    @staticmethod
    def create_agent_skill_association(db: Session, agent_id: int, skill_id: int, description: Optional[str] = None) -> AgentSkill:
        """Create a new agent skill association"""
        association = AgentSkill(
            agent_id=agent_id,
            skill_id=skill_id,
            description=description
        )
        db.add(association)
        return association

    @staticmethod
    def create_agent_tool_association(db: Session, agent_id: int, tool_id: int, description: Optional[str] = None) -> AgentTool:
        """Create a new agent tool association"""
        association = AgentTool(
            agent_id=agent_id,
            tool_id=tool_id,
            description=description
        )
        db.add(association)
        return association
    
    @staticmethod
    def create_agent_mcp_association(db: Session, agent_id: int, config_id: int, description: Optional[str] = None) -> AgentMCP:
        """Create a new agent MCP association"""
        association = AgentMCP(
            agent_id=agent_id,
            config_id=config_id,
            description=description
        )
        db.add(association)
        return association
    
    @staticmethod
    def remove_tool_references(db: Session, tool_id: int) -> None:
        """Remove all tool associations where this agent is used as a tool"""
        db.query(AgentTool).filter(AgentTool.tool_id == tool_id).delete()
        db.commit()
    
    @staticmethod
    def get_valid_tool_ids(db: Session, tool_ids: List[int], app_id: int) -> List[int]:
        """Get valid tool IDs: agents marked as tools AND belonging to ``app_id``.

        The ``app_id`` filter is mandatory — without it, a caller could attach another
        tenant's tool-agent to their own agent (cross-tenant tool invocation / IDOR).
        """
        tools_query = db.query(Agent.agent_id).filter(
            Agent.agent_id.in_(tool_ids),
            Agent.is_tool == True,
            Agent.app_id == app_id,
            AgentRepository.visible_agents_clause(),
        )
        return [id for (id,) in tools_query]
    
    # ==================== RELATED DATA QUERIES ====================
    
    @staticmethod
    def get_ai_services_by_app_id(db: Session, app_id: int) -> List[AIService]:
        """Get all AI services for a specific app, including system (app_id=NULL) services."""
        return AIServiceRepository.get_by_app_id(db, app_id) + AIServiceRepository.get_system_services(db)

    @staticmethod
    def get_ai_services_dict_by_app_id(db: Session, app_id: int) -> Dict[int, Dict[str, str]]:
        """Get AI services as a dictionary for quick lookup"""
        ai_services = AgentRepository.get_ai_services_by_app_id(db, app_id)
        return {
            s.service_id: {"name": s.name, "model_name": s.description, "provider": s.provider}
            for s in ai_services
        }

    @staticmethod
    def get_sandbox_services_by_app_id(db: Session, app_id: int) -> List[SandboxService]:
        """Get all sandbox services for a specific app, including system (app_id=NULL) services."""
        return SandboxServiceRepository.get_by_app_id(db, app_id) + SandboxServiceRepository.get_system_services(db)

    @staticmethod
    def get_sandbox_services_dict_by_app_id(db: Session, app_id: int) -> Dict[int, Dict[str, str]]:
        """Get sandbox services as a dictionary for quick lookup"""
        sandbox_services = AgentRepository.get_sandbox_services_by_app_id(db, app_id)
        return {
            s.service_id: {"name": s.name, "provider": s.provider}
            for s in sandbox_services
        }

    @staticmethod
    def get_silos_by_app_id(db: Session, app_id: int) -> List[Silo]:
        """Get all silos for a specific app"""
        return SiloRepository.get_by_app_id(app_id, db)
    
    @staticmethod
    def get_output_parsers_by_app_id(db: Session, app_id: int) -> List[OutputParser]:
        """Get all output parsers for a specific app"""
        parser_repo = OutputParserRepository()
        return parser_repo.get_by_app_id(db, app_id)
    
    @staticmethod
    def get_mcp_configs_by_app_id(db: Session, app_id: int) -> List[MCPConfig]:
        """Get all MCP configs for a specific app"""
        return MCPConfigRepository.get_all_by_app_id(db, app_id)

    @staticmethod
    def get_selectable_skills_for_app(db: Session, app_id: int, agent_id: Optional[int] = None) -> List[Skill]:
        """Skills selectable in an agent form: app skills plus enabled, non-colliding system skills.

        Delegates to ``SkillRepository.get_selectable_for_app`` (the single visibility predicate). System skills
        already attached to ``agent_id`` are kept even if disabled so the form can flag them.
        """
        return SkillRepository.get_selectable_for_app(db, app_id, agent_id)

    @staticmethod
    def get_silo_by_id(db: Session, silo_id: int) -> Optional[Silo]:
        """Get silo by ID"""
        return SiloRepository.get_by_id(silo_id, db)
    
    @staticmethod
    def get_output_parser_by_id(db: Session, parser_id: int) -> Optional[OutputParser]:
        """Get output parser by ID"""
        parser_repo = OutputParserRepository()
        return parser_repo.get_by_id(db, parser_id)
    
    @staticmethod
    def get_silo_with_metadata_definition(db: Session, silo_id: int) -> Optional[Dict[str, Any]]:
        """Get silo information with metadata definition"""
        silo = AgentRepository.get_silo_by_id(db, silo_id)
        if not silo:
            return None
        
        silo_info = {
            "silo_id": silo.silo_id,
            "name": silo.name,
            "vector_db_type": silo.vector_db_type,
            "metadata_definition": None
        }
        
        # Get metadata definition if it exists
        if silo.metadata_definition_id:
            metadata_parser = AgentRepository.get_output_parser_by_id(db, silo.metadata_definition_id)
            if metadata_parser and metadata_parser.app_id == silo.app_id and metadata_parser.fields:
                silo_info["metadata_definition"] = {
                    "fields": metadata_parser.fields
                }
        
        return silo_info
    
    @staticmethod
    def get_output_parser_info(db: Session, parser_id: int) -> Optional[Dict[str, Any]]:
        """Get output parser information"""
        output_parser = AgentRepository.get_output_parser_by_id(db, parser_id)
        if not output_parser:
            return None
        
        return {
            "parser_id": output_parser.parser_id,
            "name": output_parser.name,
            "description": output_parser.description,
            "fields": output_parser.fields if output_parser.fields else []
        }
    
    # ==================== FORM DATA HELPERS ====================
    
    @staticmethod
    def get_form_data_for_agent(db: Session, app_id: int, agent_id: int) -> Dict[str, List]:
        """Get form data needed for agent editing (consolidating multiple queries)"""
        # Get AI services
        ai_services = AgentRepository.get_ai_services_by_app_id(db, app_id)
        ai_services_list = [
            {
                "service_id": s.service_id,
                "name": f"[System] {s.name}" if s.app_id is None else s.name,
                "supports_video": s.supports_video,
                "end_of_service_at": to_utc(s.end_of_service_at),
                "deprecation_notice": s.deprecation_notice,
            }
            for s in ai_services
        ]
        
        # Get sandbox services
        sandbox_services = AgentRepository.get_sandbox_services_by_app_id(db, app_id)
        sandbox_services_list = [
            {
                "service_id": s.service_id,
                "name": f"[System] {s.name}" if s.app_id is None else s.name,
                "end_of_service_at": to_utc(s.end_of_service_at),
                "deprecation_notice": s.deprecation_notice,
            }
            for s in sandbox_services
        ]

        # Get silos
        silos = AgentRepository.get_silos_by_app_id(db, app_id)
        with_repository = SiloRepository.get_ids_with_repository([s.silo_id for s in silos], db)
        silos_list = [
            {"silo_id": s.silo_id, "name": s.name, "has_repository": s.silo_id in with_repository} for s in silos
        ]
        
        # Get output parsers
        output_parsers = AgentRepository.get_output_parsers_by_app_id(db, app_id)
        output_parsers_list = [{"parser_id": p.parser_id, "name": p.name} for p in output_parsers]
        
        # Get tools (agents that are marked as tools)
        tools = AgentRepository.get_tool_agents_by_app_id(db, app_id, exclude_agent_id=agent_id)
        tools_list = [{"agent_id": t.agent_id, "name": t.name} for t in tools]
        
        # Get MCP configs
        mcp_configs = AgentRepository.get_mcp_configs_by_app_id(db, app_id)
        mcp_configs_list = [{"config_id": c.config_id, "name": c.name} for c in mcp_configs]

        # Get skills
        skills = AgentRepository.get_selectable_skills_for_app(db, app_id, agent_id=agent_id)
        skills_list = [
            {
                "skill_id": s.skill_id,
                "name": s.name,
                "description": s.description,
                "is_system": s.is_system,
                "is_enabled": True if s.is_enabled is None else bool(s.is_enabled),
            }
            for s in skills
        ]

        # Get middlewares
        middlewares = MiddlewareRepository.get_all_by_app_id(db, app_id)
        middlewares_list = [
            {"middleware_id": m.middleware_id, "name": m.name, "description": m.description,
             "middleware_type": m.middleware_type.value}
            for m in middlewares
        ]

        return {
            'ai_services': ai_services_list,
            'sandbox_services': sandbox_services_list,
            'silos': silos_list,
            'output_parsers': output_parsers_list,
            'tools': tools_list,
            'mcp_configs': mcp_configs_list,
            'skills': skills_list,
            'middlewares': middlewares_list
        }
    
    @staticmethod
    def get_agent_associations_dict(db: Session, agent_id: int) -> Dict[str, List]:
        """Get agent's current associations as a dictionary"""
        if agent_id == 0:
            return {'tool_ids': [], 'mcp_ids': [], 'skill_ids': [], 'middleware_ids': [], 'a2a_connection_ids': []}

        # Get tool associations
        tool_assocs = AgentRepository.get_agent_tool_associations(db, agent_id)
        agent_tool_ids = [assoc.tool_id for assoc in tool_assocs]

        # Get MCP associations
        mcp_assocs = AgentRepository.get_agent_mcp_associations(db, agent_id)
        agent_mcp_ids = [assoc.config_id for assoc in mcp_assocs]

        # Get skill associations
        skill_assocs = AgentRepository.get_agent_skill_associations(db, agent_id)
        agent_skill_ids = [assoc.skill_id for assoc in skill_assocs]

        # Get middleware associations
        middleware_assocs = (
            db.query(AgentMiddleware)
            .filter(AgentMiddleware.agent_id == agent_id)
            .order_by(AgentMiddleware.order)
            .all()
        )
        agent_middleware_ids = [assoc.middleware_id for assoc in middleware_assocs]

        a2a_connection_ids = A2AConnectionRepository.links_for_agent(db, agent_id)

        return {
            'tool_ids': agent_tool_ids,
            'mcp_ids': agent_mcp_ids,
            'skill_ids': agent_skill_ids,
            'middleware_ids': agent_middleware_ids,
            'a2a_connection_ids': a2a_connection_ids,
        }
