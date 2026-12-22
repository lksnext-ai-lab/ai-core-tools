"""Service for importing Middlewares."""

import copy
from datetime import datetime
from typing import Dict, List, Optional, Tuple

from pydantic import ValidationError
from sqlalchemy.orm import Session

from core.export_constants import validate_export_version
from models.ai_service import AIService
from models.middleware import Middleware, MiddlewareType
from schemas.export_schemas import ExportMiddlewareSchema, MiddlewareExportFileSchema
from schemas.import_schemas import ComponentType, ConflictMode, ImportSummarySchema
from schemas.middleware_schemas import (
    CreateUpdateMiddlewareSchema,
    SERVER_TOOL_PREFIX,
    parse_middleware_config,
    tool_policy_error_loc,
)
from services.middleware_export_service import AGENT_LLM, AI_SERVICE_CONFIG_PATHS, set_config_ref
from services.middleware_service import MiddlewareService
from tools.reserved_tool_names import is_reserved_tool_name_shape
from utils.logger import get_logger
from utils.tool_policy_errors import ToolPolicyConfigError

logger = get_logger(__name__)

NEXT_STEPS = ["Review the imported middleware", "Attach it to agents from their Advanced tab"]


class MiddlewareImportService:
    """Service for importing Middlewares."""

    def __init__(self, session: Session):
        self.session = session

    def get_by_name_and_app(self, name: str, app_id: int) -> Optional[Middleware]:
        return (
            self.session.query(Middleware)
            .filter(Middleware.name == name, Middleware.app_id == app_id)
            .first()
        )

    def import_middleware(
        self,
        export_data: MiddlewareExportFileSchema,
        app_id: int,
        conflict_mode: ConflictMode = ConflictMode.FAIL,
        new_name: Optional[str] = None,
    ) -> ImportSummarySchema:
        """Import a middleware file.

        Raises:
            ValueError: On a name conflict in FAIL mode or an invalid middleware
        """
        validate_export_version(export_data.metadata.export_version)
        return self.import_item(export_data.middleware, app_id, conflict_mode, new_name)

    def import_item(
        self,
        item: ExportMiddlewareSchema,
        app_id: int,
        conflict_mode: ConflictMode = ConflictMode.FAIL,
        new_name: Optional[str] = None,
        ai_service_id_map: Optional[Dict[str, int]] = None,
        reuse_identical: bool = False,
        tool_renames: Optional[Dict[str, str]] = None,
    ) -> ImportSummarySchema:
        """Create (or override) one middleware in the app.

        ``ai_service_id_map`` (name -> id of services imported in the same operation) takes
        precedence over the app's services. ``reuse_identical`` returns an existing middleware
        with the same name, type and config instead of creating a copy (bundled dependencies).
        ``tool_renames`` moves approval rules to the new names of tool agents renamed on import.
        """
        middleware_type = self._middleware_type(item)
        config, warnings = self._resolve_config(item, middleware_type, app_id, ai_service_id_map or {})
        config = self._validated_config(item, middleware_type, config, tool_renames)

        final_name, target_id = item.name, 0
        existing = self.get_by_name_and_app(item.name.strip(), app_id)
        if existing:
            if reuse_identical and existing.middleware_type == middleware_type and existing.config == config:
                return self._summary(existing.middleware_id, existing.name, conflict_mode, False, True, warnings)
            final_name, target_id = self._resolve_conflict(
                item, existing, middleware_type, app_id, conflict_mode, new_name
            )

        data = CreateUpdateMiddlewareSchema(
            name=final_name,
            # The create schema caps descriptions at 1000 characters; an exported one may be longer.
            description=(item.description or "")[:1000], middleware_type=middleware_type, config=config
        )
        detail = MiddlewareService.create_or_update_middleware(self.session, app_id, target_id, data)
        logger.info(f"Imported middleware '{detail.name}' (ID: {detail.middleware_id}) into app {app_id}")
        return self._summary(detail.middleware_id, detail.name, conflict_mode, target_id == 0, existing is not None, warnings)

    @staticmethod
    def _middleware_type(item: ExportMiddlewareSchema) -> MiddlewareType:
        try:
            return MiddlewareType(item.middleware_type)
        except ValueError:
            raise ValueError(f"Middleware '{item.name}' has an unknown type '{item.middleware_type}'") from None

    @staticmethod
    def _validated_config(
        item: ExportMiddlewareSchema,
        middleware_type: MiddlewareType,
        config: dict,
        tool_renames: Optional[Dict[str, str]],
    ) -> dict:
        """Apply tool renames to approval rules / tool policies and return the normalised, validated config."""
        if middleware_type == MiddlewareType.HUMAN_IN_THE_LOOP and tool_renames:
            config["interrupt_on"] = {
                tool_renames.get(tool, tool): rule for tool, rule in (config.get("interrupt_on") or {}).items()
            }
        if middleware_type == MiddlewareType.TOOL_AUTHORIZATION and tool_renames:
            config = MiddlewareImportService._rename_policy_tools(item, config, tool_renames)
        try:
            return parse_middleware_config(middleware_type, config).model_dump()
        except ValidationError as exc:
            first = exc.errors()[0]
            if middleware_type == MiddlewareType.TOOL_AUTHORIZATION:
                # Only loc + a fixed message: pydantic would echo the submitted value / rule tag.
                loc = tool_policy_error_loc(first["loc"]) or "config"
                msg = first["msg"]
                if first["type"] == "union_tag_invalid":
                    msg = "unknown rule type"
                cause = (first.get("ctx") or {}).get("error")
                if isinstance(cause, ToolPolicyConfigError):
                    loc, msg = cause.path, cause.reason
                raise ToolPolicyConfigError(loc, f"Middleware '{item.name}' is not valid: {msg}") from None
            raise ValueError(f"Middleware '{item.name}' is not valid: {first['msg']}") from None

    @staticmethod
    def _rename_policy_tools(item: ExportMiddlewareSchema, config: dict, tool_renames: Dict[str, str]) -> dict:
        """Move tool rules to the new names of tool agents renamed on import (``server:*`` keys are untouched).

        Fail closed (a rule is never dropped or left on a stale name): the RESULT must have no duplicate key (a swap
        or a chain of renames is fine), a new name must not be reserved, and a key that differs only in case from a
        renamed tool is rejected (tool names are exact at runtime, so it would not follow the rename).
        """
        tools = config.get("tools")
        if not isinstance(tools, dict):
            return config
        moved = {old: new for old, new in tool_renames.items() if old != new}
        moved_folded = {old.casefold() for old in moved}
        label = f"Middleware '{item.name}'"
        renamed: dict = {}
        for key, rule in tools.items():
            if not isinstance(key, str) or key.lower().startswith(SERVER_TOOL_PREFIX):
                new_key = key
            elif key in moved:
                new_key = moved[key]
                if is_reserved_tool_name_shape(new_key):
                    raise ToolPolicyConfigError(
                        "config.tools", f"{label}: tool renames collide with an existing tool rule")
            elif key.casefold() in moved_folded:
                raise ToolPolicyConfigError(
                    "config.tools", f"{label}: a tool rule differs only in case from a renamed tool")
            else:
                new_key = key
            if new_key in renamed:
                raise ToolPolicyConfigError(
                    "config.tools", f"{label}: tool renames collide with an existing tool rule")
            renamed[new_key] = rule
        return {**config, "tools": renamed}

    @staticmethod
    def validate_tool_policies(
        items: List[ExportMiddlewareSchema],
        tool_renames: Optional[Dict[str, str]] = None,
        agents: Optional[list] = None,
    ) -> None:
        """Validate every tool_authorization item WITHOUT persisting anything.

        Run before the first write of an import: raises ``ToolPolicyConfigError`` (invalid policy / rename clash /
        ambiguous names) or ``ToolPolicyError`` (engine unavailable), so a bad policy cannot leave a half-built import
        behind. Tool policies reference no AI service, so no app lookup is needed. Names are resolved by (stripped)
        name at import, so a policy sharing its name with another item, a blank-named policy, or an agent
        referencing two policies is rejected (a shadowed policy would silently not be imported).

        Accepted residual: rename collisions / case mismatches / reserved targets and the linked-policy check need
        the real tool renames, known only after bundled tool agents are imported (and committed). They still fail
        closed (422) but may leave those tool agents behind.
        """
        policy_type = MiddlewareType.TOOL_AUTHORIZATION.value
        names: Dict[str, List[str]] = {}
        for item in items:
            names.setdefault(item.name.strip(), []).append(item.middleware_type)
        policy_names = set()
        for name, types in names.items():
            if policy_type not in types:
                continue
            if not name or len(types) > 1:
                raise ToolPolicyConfigError("middlewares", "duplicate middleware name")
            policy_names.add(name)
        for agent in agents or []:
            referenced = [n.strip() for n in (agent.middleware_names or []) if n.strip() in policy_names]
            if len(set(referenced)) > 1:
                raise ToolPolicyConfigError("middlewares", "duplicate middleware name")
        for item in items:
            if item.middleware_type != policy_type:
                continue
            MiddlewareImportService._validated_config(
                item, MiddlewareType.TOOL_AUTHORIZATION, copy.deepcopy(item.config or {}), tool_renames
            )

    @staticmethod
    def check_linked_policy_follows_renames(existing: Middleware, tool_renames: Optional[Dict[str, str]]) -> None:
        """An existing app policy linked by name keeps its keys: reject it if a renamed tool has a rule in it."""
        if not tool_renames or existing.middleware_type != MiddlewareType.TOOL_AUTHORIZATION:
            return
        tools = (existing.config or {}).get("tools") or {}
        if any(old != new and old in tools for old, new in tool_renames.items()):
            raise ToolPolicyConfigError(
                "config.tools",
                f"Middleware '{existing.name}': its tool rules would not follow the renamed tool agents",
            )

    def _resolve_conflict(
        self,
        item: ExportMiddlewareSchema,
        existing: Middleware,
        middleware_type: MiddlewareType,
        app_id: int,
        conflict_mode: ConflictMode,
        new_name: Optional[str],
    ) -> Tuple[str, int]:
        """Name and target id (0 = create) for an import whose name is already taken."""
        if conflict_mode == ConflictMode.FAIL:
            raise ValueError(f"Middleware '{item.name}' already exists in app {app_id}")
        if conflict_mode == ConflictMode.OVERRIDE:
            if existing.middleware_type != middleware_type:
                raise ValueError(
                    f"Middleware '{item.name}' already exists with type "
                    f"'{existing.middleware_type.value}' and cannot be overridden by a '{middleware_type.value}'"
                )
            return item.name, existing.middleware_id
        return new_name or self._unique_name(item.name, app_id), 0

    def import_for_agent(
        self,
        items: List[ExportMiddlewareSchema],
        middleware_names: List[str],
        app_id: int,
        ai_service_id_map: Optional[Dict[str, int]] = None,
        tool_renames: Optional[Dict[str, str]] = None,
    ) -> Tuple[List[int], List[str]]:
        """Import an agent's bundled middlewares; return their ids in the agent's order and warnings."""
        by_name = {item.name: item for item in items}
        ids, warnings = [], []
        for name in middleware_names:
            item = by_name.get(name)
            if item is None:
                existing = self.get_by_name_and_app(name, app_id)
                if existing is None:
                    warnings.append(f"Middleware '{name}' was not in the export and does not exist in the app; skipped")
                    continue
                self.check_linked_policy_follows_renames(existing, tool_renames)
                ids.append(existing.middleware_id)
                continue
            try:
                summary = self.import_item(
                    item, app_id, ConflictMode.RENAME,
                    ai_service_id_map=ai_service_id_map, reuse_identical=True, tool_renames=tool_renames,
                )
            except ToolPolicyConfigError:
                raise  # skipping the policy would leave the agent unrestricted: fail the import
            except ValueError as exc:
                if item.middleware_type == MiddlewareType.TOOL_AUTHORIZATION.value:
                    # Fail closed by item type, whatever the cause (name clash, description too long...): a skipped
                    # policy would create the agent unrestricted (or drop the one it already had on OVERRIDE).
                    logger.warning(f"Tool authorization middleware import failed: {type(exc).__name__}")
                    raise ToolPolicyConfigError("middleware", f"Middleware '{item.name}' could not be imported") from None
                warnings.append(str(exc))
                continue
            ids.append(summary.component_id)
            warnings.extend(summary.warnings)
        return ids, warnings

    def _resolve_config(
        self, item: ExportMiddlewareSchema, middleware_type: MiddlewareType, app_id: int, ai_service_id_map: Dict[str, int]
    ) -> Tuple[dict, List[str]]:
        """Point the config's AI service reference at the target app's service with the exported name."""
        config = copy.deepcopy(item.config or {})
        path = AI_SERVICE_CONFIG_PATHS.get(middleware_type)
        if not path or not item.ai_service_name:
            return config, []
        service_id = ai_service_id_map.get(item.ai_service_name)
        if service_id is None:
            service = (
                self.session.query(AIService)
                .filter(AIService.name == item.ai_service_name, AIService.app_id == app_id)
                .first()
            )
            service_id = service.service_id if service else None
        if service_id is None:
            set_config_ref(config, path, AGENT_LLM)
            return config, [
                f"Middleware '{item.name}': AI service '{item.ai_service_name}' not found in this app; "
                "it will use the agent's model until you choose another one"
            ]
        set_config_ref(config, path, f"ai_service:{service_id}")
        return config, []

    def _unique_name(self, name: str, app_id: int) -> str:
        # Middleware names are at most 100 characters; leave room for the suffix.
        base = name[:70]
        date_str = datetime.now().strftime("%Y-%m-%d")
        candidate = f"{base} (imported {date_str})"
        counter = 1
        while self.get_by_name_and_app(candidate, app_id):
            candidate = f"{base} (imported {date_str} {counter})"
            counter += 1
        return candidate

    @staticmethod
    def _summary(
        component_id: int, name: str, mode: ConflictMode, created: bool, conflict: bool, warnings: List[str]
    ) -> ImportSummarySchema:
        return ImportSummarySchema(
            component_type=ComponentType.MIDDLEWARE,
            component_id=component_id,
            component_name=name,
            mode=mode,
            created=created,
            conflict_detected=conflict,
            warnings=warnings,
            next_steps=NEXT_STEPS,
        )
