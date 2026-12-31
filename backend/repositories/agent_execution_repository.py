from datetime import datetime
from typing import Optional
from sqlalchemy import func, update
from sqlalchemy.orm import Session, joinedload, selectinload
from models.middleware import AgentMiddleware
from models.agent import Agent, AgentSilo, AgentTool, AgentSkill, AgentMCP
from models.ocr_agent import OCRAgent
from models.silo import Silo
from models.output_parser import OutputParser
from repositories.agent_repository import AgentRepository
from repositories.output_parser_repository import OutputParserRepository
from utils.logger import get_logger

logger = get_logger(__name__)


def _with_silo_details(associations):
    """Extend a ``selectinload`` of ``Agent.silo_associations`` with what the search and file tools read of a silo.

    Only selectinload on the collections, so that several silos add no cartesian product.
    """
    return associations.joinedload(AgentSilo.silo).options(
        joinedload(Silo.embedding_service),
        joinedload(Silo.metadata_definition),
        selectinload(Silo.repository),
    )


class AgentExecutionRepository:
    """Repository class for Agent Execution database operations"""
    
    @staticmethod
    def get_agent_with_relationships(db: Session, agent_id: int, with_silos: bool = True) -> Optional[Agent]:
        """
        Get agent with all necessary relationships for execution.
        
        Uses eager loading to prevent:
        - N+1 query problems (multiple DB hits for related data)
        - DetachedInstanceError (when accessing relations after session closes)
        - Lazy loading issues in async contexts
        
        This is critical when agents use other agents as tools, as the tool agents
        also need their relationships (ai_service, silos, tool_associations,
        mcp_associations) loaded.

        ``with_silos=False`` skips the attached silos: a Chat turn brings its own silo and its hidden agent has
        none, so reading them would only cost queries.
        """
        silo_loads = (
            _with_silo_details(selectinload(Agent.silo_associations)),
            _with_silo_details(
                selectinload(Agent.tool_associations).joinedload(AgentTool.tool).selectinload(Agent.silo_associations)
            ),
        ) if with_silos else ()
        agent = db.query(Agent).options(
            *silo_loads,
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
            selectinload(Agent.tool_associations).joinedload(AgentTool.tool).joinedload(Agent.tool_associations)
        ).filter(Agent.agent_id == agent_id).first()
        
        return agent
    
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
