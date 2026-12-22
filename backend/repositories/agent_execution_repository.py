from datetime import datetime
from typing import Optional
from sqlalchemy import func, update
from sqlalchemy.orm import Session, joinedload, load_only, selectinload
from models.middleware import AgentMiddleware
from models.agent import Agent, AgentTool, AgentSkill, AgentMCP
from models.a2a_connection import A2AConnection, AgentA2AConnection
from models.ai_service import AIService
from models.mcp_config import MCPConfig
from models.repository import Repository
from models.skill import Skill
from models.ocr_agent import OCRAgent
from models.silo import Silo
from models.output_parser import OutputParser
from repositories.agent_repository import AgentRepository
from repositories.output_parser_repository import OutputParserRepository
from utils.logger import get_logger

logger = get_logger(__name__)


class AgentExecutionRepository:
    """Repository class for Agent Execution database operations"""
    
    @staticmethod
    def get_agent_with_relationships(db: Session, agent_id: int) -> Optional[Agent]:
        """
        Get agent with all necessary relationships for execution.
        
        Uses eager loading to prevent:
        - N+1 query problems (multiple DB hits for related data)
        - DetachedInstanceError (when accessing relations after session closes)
        - Lazy loading issues in async contexts
        
        This is critical when agents use other agents as tools, as the tool agents
        also need their relationships (ai_service, silo, tool_associations,
        mcp_associations) loaded.
        """
        agent = db.query(Agent).options(
            # Main agent relationships
            joinedload(Agent.silo).joinedload(Silo.embedding_service),
            joinedload(Agent.mcp_associations).joinedload(AgentMCP.mcp),
            joinedload(Agent.ai_service),
            joinedload(Agent.output_parser),
            joinedload(Agent.app),
            # Skill associations with nested skill data
            selectinload(Agent.skill_associations).joinedload(AgentSkill.skill),
            # Middleware chain (ordered by AgentMiddleware.order on the relationship)
            selectinload(Agent.middleware_associations).joinedload(AgentMiddleware.middleware),
            # Tool agents and their relationships (critical for IACTTool)
            selectinload(Agent.tool_associations).joinedload(AgentTool.tool).joinedload(Agent.ai_service),
            selectinload(Agent.tool_associations).joinedload(AgentTool.tool).joinedload(Agent.silo),
            selectinload(Agent.tool_associations).joinedload(AgentTool.tool).selectinload(Agent.mcp_associations).joinedload(AgentMCP.mcp),
            selectinload(Agent.tool_associations).joinedload(AgentTool.tool).joinedload(Agent.tool_associations),
            # Sub-agents build their own middleware chain (tool policy, summarization) on the event loop
            selectinload(Agent.tool_associations).joinedload(AgentTool.tool).selectinload(Agent.middleware_associations).joinedload(AgentMiddleware.middleware),
        ).filter(Agent.agent_id == agent_id).first()
        
        return agent
    
    @staticmethod
    def get_agent_for_tool_catalog(db: Session, app_id: int, agent_id: int) -> Optional[Agent]:
        """The visible agent of ``app_id`` with everything its effective tool list needs (no execution).

        ``None`` when it does not exist, belongs to another App or is the hidden internal chat agent. One main
        query (joined: silo + repository, AI service, MCP configs) plus one SELECT IN per collection (skills,
        middlewares, sub-agents, A2A links with their connection).
        """
        return db.query(Agent).options(
            load_only(Agent.agent_id, Agent.app_id, Agent.name, Agent.kind, Agent.type, Agent.silo_id,
                      Agent.service_id, Agent.server_tools, Agent.enable_code_interpreter, Agent.is_tool),
            joinedload(Agent.silo).load_only(Silo.silo_id, Silo.name).selectinload(Silo.repository)
            .load_only(Repository.repository_id),
            joinedload(Agent.ai_service).load_only(AIService.service_id, AIService.provider),
            selectinload(Agent.mcp_associations).joinedload(AgentMCP.mcp)
            .load_only(MCPConfig.config_id, MCPConfig.name),
            selectinload(Agent.skill_associations).joinedload(AgentSkill.skill)
            .load_only(Skill.skill_id, Skill.name, Skill.app_id, Skill.is_enabled),
            selectinload(Agent.middleware_associations).joinedload(AgentMiddleware.middleware),
            selectinload(Agent.tool_associations).joinedload(AgentTool.tool)
            .load_only(Agent.agent_id, Agent.name, Agent.kind, Agent.type),
            # usability_of_row needs the card snapshot, the RPC target and the credentials' presence; the rest stays out.
            selectinload(Agent.a2a_associations).joinedload(AgentA2AConnection.connection).load_only(
                A2AConnection.id, A2AConnection.app_id, A2AConnection.name, A2AConnection.tool_name,
                A2AConnection.card_snapshot, A2AConnection.rpc_url, A2AConnection.rpc_binding,
                A2AConnection.auth_config, A2AConnection.card_fetched_at),
        ).filter(
            Agent.agent_id == agent_id, Agent.app_id == app_id, Agent.visible_clause()
        ).first()

    @staticmethod
    def get_ocr_agent_with_relationships(db: Session, agent_id: int) -> Optional[OCRAgent]:
        """Get OCR agent with all necessary relationships for execution"""
        return db.query(OCRAgent).options(
            joinedload(OCRAgent.ai_service),
            joinedload(OCRAgent.vision_service_rel),
            joinedload(OCRAgent.output_parser)
        ).filter(OCRAgent.agent_id == agent_id).first()
    
    @staticmethod
    def get_output_parser_by_id(db: Session, parser_id: int) -> Optional[OutputParser]:
        """Get output parser by ID - delegates to OutputParserRepository"""
        parser_repo = OutputParserRepository()
        return parser_repo.get_by_id(db, parser_id)
    
    @staticmethod
    def update_agent_request_count(db: Session, agent_id: int) -> bool:
        """Count one use of the agent: bump request_count and set last_used_date.

        A single atomic UPDATE (not read-modify-write), so concurrent runs of the same agent,
        e.g. a sub-agent called twice in parallel as a tool, never lose an increment.
        """
        try:
            result = db.execute(
                update(Agent)
                .where(Agent.agent_id == agent_id)
                .values(
                    request_count=func.coalesce(Agent.request_count, 0) + 1,
                    last_used_date=datetime.now(),
                )
                .execution_options(synchronize_session=False)
            )
            db.commit()
            return result.rowcount > 0
        except Exception as e:
            logger.warning(f"Failed to update request count for agent {agent_id}: {e}")
            db.rollback()
            return False
    
    @staticmethod
    def get_agent_by_id_and_type(db: Session, agent_id: int, agent_type: str = 'basic') -> Agent | OCRAgent:
        """Get agent by ID and type - delegates to AgentRepository"""
        return AgentRepository.get_agent_by_id_and_type(db, agent_id, agent_type)
