from typing import Iterable, List, Optional, Set
from sqlalchemy.orm import Session
from models.agent import AgentTool
from models.middleware import AgentMiddleware, Middleware, MiddlewareType
from models.ai_service import AIService


class MiddlewareRepository:
    """Data access for Middleware. Callers own the transaction (commit/rollback)."""

    @staticmethod
    def get_all_by_app_id(db: Session, app_id: int) -> List[Middleware]:
        return (
            db.query(Middleware)
            .filter(Middleware.app_id == app_id)
            .order_by(Middleware.name)
            .all()
        )

    @staticmethod
    def get_by_app_id_and_types(db: Session, app_id: int, types: Iterable[MiddlewareType]) -> List[Middleware]:
        return db.query(Middleware).filter(
            Middleware.app_id == app_id,
            Middleware.middleware_type.in_(list(types)),
        ).all()

    @staticmethod
    def parent_agent_ids(db: Session, tool_agent_id: int) -> List[int]:
        """Ids of the agents that use ``tool_agent_id`` as a tool."""
        return [row[0] for row in db.query(AgentTool.agent_id).filter(AgentTool.tool_id == tool_agent_id).all()]

    @staticmethod
    def get_attached_to_agents(
        db: Session, app_id: int, agent_ids: Iterable[int], types: Iterable[MiddlewareType],
        lock: bool = False,
    ) -> List[Middleware]:
        """The app's middlewares of the given types attached to at least one of the agents."""
        ids = list(agent_ids)
        if not ids:
            return []
        query = (
            db.query(Middleware)
            .join(AgentMiddleware, AgentMiddleware.middleware_id == Middleware.middleware_id)
            .filter(Middleware.app_id == app_id, AgentMiddleware.agent_id.in_(ids),
                    Middleware.middleware_type.in_(list(types)))
        )
        if lock:
            # Row lock on the middlewares (avoids a lost update with a concurrent edit); no DISTINCT with FOR UPDATE.
            rows = query.with_for_update(of=Middleware).all()
            return list({m.middleware_id: m for m in rows}.values())
        return query.distinct().all()

    @staticmethod
    def get_by_id_and_app_id(db: Session, middleware_id: int, app_id: int) -> Optional[Middleware]:
        return db.query(Middleware).filter(
            Middleware.middleware_id == middleware_id,
            Middleware.app_id == app_id,
        ).first()

    @staticmethod
    def get_by_ids_and_app_id(db: Session, middleware_ids: Iterable[int], app_id: int) -> List[Middleware]:
        ids = set(middleware_ids)
        if not ids:
            return []
        return db.query(Middleware).filter(
            Middleware.middleware_id.in_(ids),
            Middleware.app_id == app_id,
        ).all()

    @staticmethod
    def name_exists(db: Session, app_id: int, name: str, exclude_middleware_id: int = 0) -> bool:
        query = db.query(Middleware).filter(Middleware.app_id == app_id, Middleware.name == name)
        if exclude_middleware_id:
            query = query.filter(Middleware.middleware_id != exclude_middleware_id)
        return db.query(query.exists()).scalar()

    @staticmethod
    def get_existing_ai_service_ids_for_app(db: Session, service_ids: Iterable[int], app_id: int) -> Set[int]:
        ids = set(service_ids)
        if not ids:
            return set()
        rows = db.query(AIService.service_id).filter(
            AIService.service_id.in_(ids),
            AIService.app_id == app_id,
        ).all()
        return {r.service_id for r in rows}

    @staticmethod
    def add(db: Session, middleware: Middleware) -> Middleware:
        db.add(middleware)
        db.flush()
        return middleware

    @staticmethod
    def delete(db: Session, middleware: Middleware) -> None:
        # agent_middlewares rows go with it (ON DELETE CASCADE + passive_deletes).
        db.delete(middleware)
        db.flush()
