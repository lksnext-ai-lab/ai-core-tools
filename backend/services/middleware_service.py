from datetime import datetime
from typing import List, Optional

from pydantic import ValidationError
from sqlalchemy.exc import IntegrityError
from sqlalchemy.orm import Session

from models.middleware import Middleware, MiddlewareType
from services import hitl_approval_service as approvals
from repositories.middleware_repository import MiddlewareRepository
from schemas.middleware_schemas import (
    CreateUpdateMiddlewareSchema,
    MiddlewareDetailSchema,
    MiddlewareListItemSchema,
    AI_SERVICE_REFERENCING_TYPES,
    parse_middleware_config,
    referenced_ai_service_ids,
)
from utils.logger import get_logger
from utils.tool_policy_errors import ToolPolicyError
from utils.service_lifecycle import SERVICE_KIND_AI, RetiredServiceAssignmentError, ensure_assignable

logger = get_logger(__name__)


class MiddlewareValidationError(ValueError):
    """Business-rule violation the client can fix (mapped to HTTP 422)."""


def _to_detail(mw: Middleware) -> MiddlewareDetailSchema:
    return MiddlewareDetailSchema(
        middleware_id=mw.middleware_id,
        name=mw.name,
        description=mw.description or "",
        middleware_type=mw.middleware_type.value,
        config=mw.config,
        created_at=mw.create_date,
    )


def _raw_ai_service_ids(config: object) -> set:
    """Tolerant extraction of ``ai_service:<id>`` references from an unvalidated config dict."""
    found: set = set()

    def _walk(node: object) -> None:
        if isinstance(node, dict):
            for value in node.values():
                _walk(value)
        elif isinstance(node, (list, tuple)):
            for value in node:
                _walk(value)
        elif isinstance(node, str) and node.startswith("ai_service:"):
            tail = node.split(":", 1)[1]
            if tail.isdigit():
                found.add(int(tail))

    _walk(config)
    return found


class MiddlewareService:
    @staticmethod
    def list_middlewares(db: Session, app_id: int) -> List[MiddlewareListItemSchema]:
        return [_to_detail(mw) for mw in MiddlewareRepository.get_all_by_app_id(db, app_id)]

    @staticmethod
    def get_middleware_detail(db: Session, app_id: int, middleware_id: int) -> Optional[MiddlewareDetailSchema]:
        middleware = MiddlewareRepository.get_by_id_and_app_id(db, middleware_id, app_id)
        return _to_detail(middleware) if middleware else None

    @staticmethod
    def create_or_update_middleware(
        db: Session,
        app_id: int,
        middleware_id: int,
        data: CreateUpdateMiddlewareSchema,
    ) -> Optional[MiddlewareDetailSchema]:
        """Create (middleware_id == 0) or update a middleware in one transaction.

        Returns None when the middleware does not exist in this app.
        Raises MiddlewareValidationError for rule violations the caller can fix.
        """
        if middleware_id == 0:
            middleware = Middleware(app_id=app_id, create_date=datetime.now())
        else:
            middleware = MiddlewareRepository.get_by_id_and_app_id(db, middleware_id, app_id)
            if not middleware:
                return None
            if middleware.middleware_type != data.middleware_type:
                raise MiddlewareValidationError("The type of an existing middleware cannot be changed")

        if MiddlewareRepository.name_exists(db, app_id, data.name, exclude_middleware_id=middleware_id):
            raise MiddlewareValidationError(f"A middleware named '{data.name}' already exists in this app")

        # Referenced AI services must belong to this app (tenant isolation).
        # Types that reference no AI service need no second parse (the schema already validated, and for
        # tool_authorization compiled, the config: re-parsing would repeat the work and load the policy engine).
        if data.middleware_type not in AI_SERVICE_REFERENCING_TYPES:
            service_ids: List[int] = []
        else:
            service_ids = referenced_ai_service_ids(parse_middleware_config(data.middleware_type, data.config))
        if service_ids:
            found = MiddlewareRepository.get_existing_ai_service_ids_for_app(db, service_ids, app_id)
            if set(service_ids) - found:
                raise MiddlewareValidationError("The selected AI service does not exist in this app")
            MiddlewareService._reject_new_retired_services(db, middleware, middleware_id, service_ids)

        if (
            middleware_id
            and data.middleware_type == MiddlewareType.HUMAN_IN_THE_LOOP
            and middleware.config != data.config
        ):
            approvals.cancel_pending_for_agents(
                db, [a.agent_id for a in middleware.agent_associations], reason="approval_rules_changed"
            )
        middleware.name = data.name
        middleware.description = data.description or ""
        middleware.middleware_type = data.middleware_type
        middleware.config = data.config
        try:
            MiddlewareRepository.add(db, middleware)
            db.commit()
        except IntegrityError:
            # Concurrent create with the same name hit uq_middleware_app_name.
            db.rollback()
            raise MiddlewareValidationError(f"A middleware named '{data.name}' already exists in this app")
        db.refresh(middleware)
        return _to_detail(middleware)

    @staticmethod
    def _reject_new_retired_services(
        db: Session, middleware: Middleware, middleware_id: int, new_ids: List[int]
    ) -> None:
        """Raise MiddlewareValidationError if a newly referenced AI service is retired.

        Services the stored config already referenced are kept as they are.
        """
        old_ids: set = set()
        if middleware_id and middleware.middleware_type in AI_SERVICE_REFERENCING_TYPES:
            try:
                old_config = parse_middleware_config(middleware.middleware_type, middleware.config)
                old_ids = set(referenced_ai_service_ids(old_config))
            except ValidationError:
                # Stored config no longer parses: still keep the refs it names so an unchanged
                # retired service is not rejected.
                old_ids = _raw_ai_service_ids(middleware.config)
        from repositories.ai_service_repository import AIServiceRepository
        for service_id in sorted(set(new_ids) - old_ids):
            service = AIServiceRepository.get_by_id(db, service_id)
            try:
                ensure_assignable(service, None, "AI service", SERVICE_KIND_AI)
            except RetiredServiceAssignmentError as exc:
                raise MiddlewareValidationError(str(exc)) from exc

    @staticmethod
    def using_ai_service(db: Session, app_id: int, service_id: int) -> List[Middleware]:
        """The app's middlewares whose config references this AI service (sorted by name)."""
        found = []
        types = (MiddlewareType.PII, MiddlewareType.SUMMARIZATION)
        for middleware in MiddlewareRepository.get_by_app_id_and_types(db, app_id, types):
            try:
                config = parse_middleware_config(middleware.middleware_type, middleware.config)
            except ValidationError:
                continue
            if service_id in referenced_ai_service_ids(config):
                found.append(middleware)
        return sorted(found, key=lambda m: m.name)

    @staticmethod
    def names_using_ai_service(db: Session, app_id: int, service_id: int) -> List[str]:
        """Names of the app's middlewares whose config references this AI service."""
        return [m.name for m in MiddlewareService.using_ai_service(db, app_id, service_id)]

    @staticmethod
    def apply_agent_tool_rename(
        db: Session, app_id: Optional[int], renamed_agent_id: int, old_name: str, new_name: str,
    ) -> List[int]:
        """Carry the rules written for an agent used as a tool over to its new tool name.

        Scope: ONLY the middlewares attached to agents that use the renamed agent as a tool (its parents).
        Other policies / approval rules that happen to contain the same key (e.g. a platform tool) are never
        touched, and nothing is moved for reserved platform names. A middleware attached ONLY to parents has its
        key moved. A tool policy shared with other agents rejects the rename (an administrator must update it); an
        approval-rule middleware shared with others keeps the old key too (a copy only adds an approval).

        It changes the session only (no commit): the caller commits it together with the agent rename, so name and
        rules never get out of sync. Raises ``ValueError`` (fixed messages) BEFORE changing anything when a tool
        policy already has a rule for the new name or the renamed policy would be invalid.

        Returns the ids of the agents whose human-approval rules changed (their pending approvals must be cancelled
        once the rename is committed).
        """
        from tools.reserved_tool_names import is_reserved_platform_name

        if not app_id or old_name == new_name or is_reserved_platform_name(old_name):
            return []
        parents = set(MiddlewareRepository.parent_agent_ids(db, renamed_agent_id))
        if not parents:
            return []

        def _exclusive(middleware) -> bool:
            return {a.agent_id for a in middleware.agent_associations} <= parents

        policy_updates = []
        for middleware in MiddlewareRepository.get_attached_to_agents(
                db, app_id, parents, (MiddlewareType.TOOL_AUTHORIZATION,), lock=True):
            tools = dict((middleware.config or {}).get("tools") or {})
            if new_name in tools:
                # Whether or not the old name has a rule here: the renamed tool would silently inherit it.
                raise ValueError("A tool policy already has a rule for that tool name")
            if old_name not in tools:
                continue
            if not _exclusive(middleware):
                # Copying the rule into a policy that other agents share could change what they are allowed to do.
                raise ValueError("The tool policy is shared with other agents; an administrator must update it")
            moved = dict(tools)
            moved[new_name] = moved.pop(old_name)
            try:
                renamed = parse_middleware_config(
                    MiddlewareType.TOOL_AUTHORIZATION, {**middleware.config, "tools": moved}).model_dump()
            except (ValidationError, ToolPolicyError):
                raise ValueError("The new tool name cannot be used in a tool policy") from None
            policy_updates.append((middleware, renamed))

        approval_updates = []
        for middleware in MiddlewareRepository.get_attached_to_agents(
                db, app_id, parents, (MiddlewareType.HUMAN_IN_THE_LOOP,), lock=True):
            interrupt_on = dict((middleware.config or {}).get("interrupt_on") or {})
            if old_name not in interrupt_on:
                continue
            rule = interrupt_on[old_name]
            if _exclusive(middleware):
                del interrupt_on[old_name]
            interrupt_on.setdefault(new_name, rule)
            approval_updates.append((middleware, {**middleware.config, "interrupt_on": interrupt_on}))

        for middleware, config in policy_updates + approval_updates:
            middleware.config = config
        if policy_updates or approval_updates:
            logger.info("Renamed tool %r to %r in %d tool polic(ies) and %d approval rule(s) of app %s",
                        old_name, new_name, len(policy_updates), len(approval_updates), app_id)
        return sorted({a.agent_id for m, _ in approval_updates for a in m.agent_associations})

    @staticmethod
    def cancel_approvals_after_rename(db: Session, agent_ids: List[int]) -> None:
        """Cancel the pending approvals of agents whose approval rules changed (call after the rename commit)."""
        if agent_ids:
            approvals.cancel_pending_for_agents(db, agent_ids, reason="approval_rules_changed")
            db.commit()

    @staticmethod
    def delete_middleware(db: Session, app_id: int, middleware_id: int) -> bool:
        middleware = MiddlewareRepository.get_by_id_and_app_id(db, middleware_id, app_id)
        if not middleware:
            return False
        if middleware.middleware_type == MiddlewareType.HUMAN_IN_THE_LOOP:
            approvals.cancel_pending_for_agents(
                db, [a.agent_id for a in middleware.agent_associations], reason="approval_rules_changed"
            )
        MiddlewareRepository.delete(db, middleware)
        db.commit()
        return True
