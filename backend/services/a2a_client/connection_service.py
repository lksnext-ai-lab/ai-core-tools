"""``A2AConnectionService``: CRUD, secret merge/mask, discovery-backed save, test and refresh (AD-1, AD-4, AD-7).

FastAPI-free. Network work goes through the injected discovery service and adapter. No database transaction
is held across a network wait (``_release_transaction``), and every write that follows one is a
compare-and-set on ``update_date`` (``A2A_CONNECTION_CHANGED`` / 409 when someone else wrote meanwhile).
The ``last_verified_*`` columns are written only by ``create``, ``test``, ``refresh`` and a successful
re-discovery on a card URL change. Log lines carry action and outcome code only, never a URL.
"""

from __future__ import annotations

from collections.abc import Callable, Mapping, Sequence
from datetime import UTC, datetime
from typing import Any, Protocol

from models.a2a_connection import A2AConnection
from repositories.a2a_connection_repository import A2AConnectionRepository
from schemas.a2a_connection_schemas import (
    A2AConnectionCreate,
    A2AConnectionDetail,
    A2AConnectionListItem,
    A2AConnectionUpdate,
    ApiKeyAuthIn,
    ApiKeyAuthOut,
    AuthConfigIn,
    AuthConfigOut,
    BasicAuthIn,
    BasicAuthOut,
    BearerAuthIn,
    BearerAuthOut,
    DiscoverRequest,
    DiscoverResponse,
    NoAuthOut,
    RefreshDiffOut,
    RefreshResponse,
    TestResponse,
    UsageAgent,
    UsageResponse,
)
from services.a2a_client.card_policy import (
    RefreshDiff,
    SelectedInterface,
    UnusableReason,
    UsabilityError,
    build_preview,
    evaluate_security,
    origin,
    redact_url,
    resolve_card_url,
    retarget_requires_fresh_auth,
    rpc_origin_differs,
    same_origin,
    validate_card_url,
)
from services.a2a_client.discovery_service import DiscoveryResult
from services.a2a_client.errors import A2AClientAppError, A2AErrorCode
from services.a2a_client.runtime_specs import (
    auth_from_config,
    build_snapshot,
    snapshot_info,
    snapshot_remote_name,
    spec_from_connection,
    usability_of_row,
)
from services.a2a_client.tool_naming import tool_name_for
from services.a2a_client.types import (
    A2AConnectionSpec,
    AgentCardInfo,
    ConnectionAuth,
    ProbeResult,
)
from sqlalchemy.exc import DBAPIError, IntegrityError
from sqlalchemy.orm import Session
from utils.a2a_client_config import A2AClientConfig
from utils.db_errors import is_deadlock, is_foreign_key_violation, is_unique_violation
from utils.error_handlers import ConflictError, NotFoundError, ValidationError
from utils.logger import get_logger
from utils.secret_utils import is_masked_key, mask_api_key

logger = get_logger(__name__)

_NOT_FOUND = "Remote agent connection not found."
_MASK = "****"
_MASK_MIN_LEN = 13  # shorter secrets get the fixed mask: the last 4 characters would reveal too much
_NAME_CONSTRAINTS = ("uq_a2a_connection_app_name", "uq_a2a_connection_app_tool_name")


class DiscoveryPort(Protocol):
    async def discover(
        self,
        card_url: str,
        auth: ConnectionAuth,
        selected_skill_ids: Sequence[str] = (),
        *,
        confirmed_rpc_origin: str | None = None,
    ) -> DiscoveryResult: ...

    async def refresh(
        self,
        card_url: str,
        auth: ConnectionAuth,
        *,
        old_info: AgentCardInfo,
        old_rpc_url: str,
        selected_skill_ids: Sequence[str] = (),
    ) -> tuple[DiscoveryResult, RefreshDiff]: ...


class ProbePort(Protocol):
    async def probe(self, spec: A2AConnectionSpec) -> ProbeResult: ...


class _NoNetwork:
    """Placeholder discovery/adapter of a ``without_network`` service: every network call fails loudly."""

    async def _unavailable(self) -> Any:
        raise RuntimeError(
            "This A2AConnectionService was built with without_network(); "
            "build it with build_a2a_connection_service() for discover/create/update/test/refresh."
        )

    async def discover(self, *args: Any, **kwargs: Any) -> Any:
        return await self._unavailable()

    async def refresh(self, *args: Any, **kwargs: Any) -> Any:
        return await self._unavailable()

    async def probe(self, *args: Any, **kwargs: Any) -> Any:
        return await self._unavailable()


def _now() -> datetime:
    return datetime.now(UTC)


def _log(action: str, outcome: str) -> None:
    logger.info("a2a.client.admin action=%s outcome=%s", action, outcome)


# ------------------------------------------------------------ secret handling


def _is_masked(value: str | None) -> bool:
    return bool(value) and is_masked_key(value)


def _secret(value: Any) -> str | None:
    """Plain text of an incoming ``SecretStr`` (``None`` stays ``None``)."""
    return None if value is None else value.get_secret_value()


def _fresh_secret(incoming: str | None, what: str) -> str:
    """A secret for a brand-new auth config: a masked placeholder is never storable."""
    if _is_masked(incoming):
        raise ValidationError(
            f"The {what} is a masked placeholder; enter the real value."
        )
    return incoming or ""


def _has_secrets(config: Mapping[str, Any] | None) -> bool:
    cfg = config or {}
    return any(cfg.get(key) for key in ("value", "token", "password"))


def build_auth_config(
    auth_in: AuthConfigIn, stored: Mapping[str, Any] | None = None
) -> dict[str, Any]:
    """The ``auth_config`` JSON for ``auth_in``.

    With ``stored`` of the same scheme, secrets merge: ``None`` / a masked value keep, ``""`` clears, anything
    else replaces. A scheme change (or no ``stored``) starts clean, so old secrets are dropped. For an API
    key, changing the location or the name drops the stored value too: the new value must be entered.
    """
    base = dict(stored) if stored and stored.get("scheme") == auth_in.scheme else None
    retargeted_key = False
    if (
        base is not None
        and isinstance(auth_in, ApiKeyAuthIn)
        and (
            auth_in.location != base.get("location", "header")
            or auth_in.name != base.get("name")
        )
    ):
        base, retargeted_key = None, True

    def secret(incoming: Any, key: str, what: str) -> str:
        text = _secret(incoming)
        if retargeted_key and not text:
            raise ValidationError(
                "Changing the API key location or name requires entering the key again."
            )
        if base is None:
            return _fresh_secret(text, what)
        if text is None or _is_masked(text):
            return str(base.get(key) or "")
        return text

    config: dict[str, Any] = {
        "scheme": auth_in.scheme,
        "apply_to_card_fetch": auth_in.apply_to_card_fetch,
    }
    if isinstance(auth_in, ApiKeyAuthIn):
        config.update(
            location=auth_in.location,
            name=auth_in.name,
            value=secret(auth_in.value, "value", "API key"),
        )
    elif isinstance(auth_in, BearerAuthIn):
        config["token"] = secret(auth_in.token, "token", "token")
    elif isinstance(auth_in, BasicAuthIn):
        config.update(
            username=auth_in.username,
            password=secret(auth_in.password, "password", "password"),
        )
    return config


def _fresh_complete_auth(auth_in: AuthConfigIn | None) -> dict[str, Any]:
    """Credentials entered from scratch (no stored secret carried over); each secret must be real."""
    if auth_in is None:
        raise ValidationError(
            "The target changed: re-enter the credentials before saving."
        )
    config = build_auth_config(auth_in, None)
    key = {"api_key": "value", "bearer": "token", "basic": "password"}.get(
        config["scheme"]
    )
    if key is not None and not config.get(key):
        raise ValidationError(
            "The target changed: re-enter the credentials before saving."
        )
    return config


def _mask_secret(value: Any) -> str:
    text = str(value or "")
    if not text:
        return ""
    return mask_api_key(text) if len(text) >= _MASK_MIN_LEN else _MASK


def mask_auth_config(config: Mapping[str, Any] | None) -> AuthConfigOut:
    """The read model of a stored ``auth_config``: secrets masked, never the raw value."""
    cfg = config or {}
    scheme = cfg.get("scheme", "none")
    common = {"apply_to_card_fetch": bool(cfg.get("apply_to_card_fetch", False))}
    if scheme == "api_key":
        return ApiKeyAuthOut(
            location=cfg.get("location", "header"),
            name=str(cfg.get("name") or ""),
            value=_mask_secret(cfg.get("value")),
            **common,
        )
    if scheme == "bearer":
        return BearerAuthOut(token=_mask_secret(cfg.get("token")), **common)
    if scheme == "basic":
        return BasicAuthOut(
            username=str(cfg.get("username") or ""),
            password=_MASK if cfg.get("password") else "",
            **common,
        )
    return NoAuthOut(**common)


# ------------------------------------------------------------------- service


class A2AConnectionService:
    """Admin-side operations on A2A connections of one App. Raises ``A2AClientAppError``,
    ``NotFoundError``, ``ValidationError`` and ``ConflictError``; the router maps them to HTTP."""

    def __init__(
        self,
        db: Session,
        discovery: DiscoveryPort,
        adapter: ProbePort,
        cfg: A2AClientConfig,
    ):
        self.db = db
        self._discovery = discovery
        self._adapter = adapter
        self._cfg = cfg

    @classmethod
    def without_network(cls, db: Session, cfg: A2AClientConfig) -> A2AConnectionService:
        """Service for list/get/usage/delete/link/validate only; network methods raise ``RuntimeError``."""
        return cls(db, _NoNetwork(), _NoNetwork(), cfg)

    # ----------------------------------------------------------------- reads

    def list(self, app_id: int) -> list[A2AConnectionListItem]:
        rows = A2AConnectionRepository.list_by_app(self.db, app_id)
        counts = A2AConnectionRepository.usage_counts(self.db, app_id)
        return [self._list_item(row, counts.get(row.id, 0)) for row in rows]

    def get(self, app_id: int, connection_id: int) -> A2AConnectionDetail:
        return self._detail(self._require(app_id, connection_id))

    def usage(self, app_id: int, connection_id: int) -> UsageResponse:
        self._require(app_id, connection_id)
        agents = A2AConnectionRepository.used_by(self.db, app_id, connection_id)
        return UsageResponse(
            connection_id=connection_id,
            count=len(agents),
            agents=[UsageAgent(agent_id=a, name=n) for a, n in agents],
        )

    # --------------------------------------------------------- agent linking

    def validate_ids(self, app_id: int, ids: Sequence[int]) -> list[int]:
        """The de-duplicated ``ids`` when every one is a connection of ``app_id``.

        This is the single owner of the linking rule (AD-15): ``AgentService`` calls it before saving an
        agent so nothing is written for an unknown or foreign id.

        Raises:
            A2AClientAppError: ``A2A_CONNECTION_NOT_FOUND`` (HTTP 400).
        """
        wanted = list(dict.fromkeys(ids))
        if set(wanted) != A2AConnectionRepository.valid_ids_for_app(
            self.db, wanted, app_id
        ):
            raise A2AClientAppError(A2AErrorCode.A2A_CONNECTION_NOT_FOUND)
        return wanted

    def link_to_agent(self, agent_id: int, ids: Sequence[int]) -> list[int]:
        """Replace an agent's links with ``ids`` (connections of the agent's own App) and commit.

        Raises:
            NotFoundError: the agent does not exist.
            A2AClientAppError: ``A2A_CONNECTION_NOT_FOUND`` (400) for an unknown / foreign id, or one that
                vanished concurrently (FK violation). Nothing is written.
            ConflictError: a concurrent identical link insert (409).
        """
        app_id = A2AConnectionRepository.agent_app_id(self.db, agent_id)
        if app_id is None:
            raise NotFoundError("Agent not found.", "agent")
        wanted = self.validate_ids(app_id, ids)
        try:
            written = A2AConnectionRepository.replace_links_for_agent(
                self.db, agent_id, wanted
            )
        except DBAPIError as exc:
            if is_unique_violation(exc) or is_deadlock(exc):
                raise ConflictError(
                    "The agent links were changed concurrently.", "A2A_LINK_CONFLICT"
                ) from None
            raise
        if not written:
            raise A2AClientAppError(A2AErrorCode.A2A_CONNECTION_NOT_FOUND)
        self.db.commit()
        return wanted

    # ------------------------------------------------------------- discovery

    async def discover(self, app_id: int, data: DiscoverRequest) -> DiscoverResponse:
        """Preview a card without saving anything (the admin confirms the result in the UI)."""
        self._require_enabled()
        auth = auth_from_config(build_auth_config(data.auth))
        self._release_transaction()
        try:
            result = await self._discovery.discover(
                data.card_url, auth, data.selected_skill_ids
            )
        except A2AClientAppError as exc:
            _log("discover", str(exc.code))
            raise
        _log("discover", "ok" if result.usable else str(result.error))
        preview = dict(result.preview)
        return DiscoverResponse(
            usable=result.usable,
            unusable_reason=str(result.error) if result.error else None,
            rpc_origin=preview.get("rpc_origin"),
            rpc_origin_differs=bool(preview.get("rpc_origin_differs")),
            preview=preview,
            warnings=[str(w.code) for w in result.warnings],
        )

    # ---------------------------------------------------------------- create

    async def create(
        self, app_id: int, data: A2AConnectionCreate
    ) -> A2AConnectionDetail:
        self._require_enabled()
        card_url = _normalize_card_url(data.card_url)
        tool_name = tool_name_for(data.name)
        self._ensure_names_free(app_id, data.name, tool_name)
        auth_config = build_auth_config(data.auth)

        self._release_transaction()
        try:
            result = await self._discovery.discover(
                card_url,
                auth_from_config(auth_config),
                data.selected_skill_ids,
                confirmed_rpc_origin=data.confirmed_rpc_origin,
            )
        except A2AClientAppError as exc:
            _log("create", str(exc.code))
            raise
        selected = self._require_pinnable(result, "create")
        _check_skills(result.info, data.selected_skill_ids, ())

        now = _now()
        row = A2AConnection(
            app_id=app_id,
            name=data.name,
            tool_name=tool_name,
            card_url=result.input_url,
            auth_config=auth_config,
            selected_skill_ids=list(data.selected_skill_ids),
            description_override=data.description_override or None,
            send_files_enabled=data.send_files_enabled,
            **_snapshot_values(result, selected, pin=True, now=now),
            **_verified_values(now, None),
        )
        try:
            A2AConnectionRepository.create(self.db, row)
            self.db.commit()
        except IntegrityError as exc:
            self.db.rollback()
            self._raise_integrity(exc, "create")
        _log("create", "ok")
        return self._detail(row, warnings=[str(w.code) for w in result.warnings])

    # ---------------------------------------------------------------- update

    async def update(
        self,
        app_id: int,
        connection_id: int,
        data: A2AConnectionUpdate,
        before_network: Callable[[], None] | None = None,
    ) -> A2AConnectionDetail:
        """Partial update; only the fields the request carries (``model_fields_set``) are assigned.

        Only a ``card_url`` change touches the network (and honours the kill switch). Discovery runs before
        anything is written; the write is a compare-and-set on ``update_date``. If the target (card origin, or
        the pinned RPC origin) changes while a credential is stored, the stored secret is never carried over:
        ``auth`` must be sent with real secrets. ``before_network`` (e.g. a rate limiter) is called right before
        the discovery request, only when the normalized card URL really changed; it may raise to abort.
        """
        row = self._require(app_id, connection_id)
        captured = row.update_date
        fields = data.model_fields_set
        stored_rpc_url = row.rpc_url or ""

        new_card_url: str | None = None
        if "card_url" in fields and data.card_url is not None:
            candidate = _normalize_card_url(data.card_url)
            if candidate != row.card_url:
                new_card_url = candidate
                self._require_enabled()
        retarget = new_card_url is not None and retarget_requires_fresh_auth(
            new_card_url, row.card_url, stored_rpc_url, data.confirmed_rpc_origin
        )
        had_secrets = _has_secrets(row.auth_config)
        fresh_auth = retarget and had_secrets
        auth_config = self._auth_for_update(data, row, fresh_auth)

        discovered: tuple[DiscoveryResult, SelectedInterface] | None = None
        if new_card_url is not None:
            wanted = (
                data.selected_skill_ids
                if "selected_skill_ids" in fields
                else list(row.selected_skill_ids or ())
            )
            self._release_transaction()
            if before_network is not None:
                before_network()
            try:
                result = await self._discovery.discover(
                    new_card_url,
                    auth_from_config(auth_config),
                    wanted or [],
                    confirmed_rpc_origin=data.confirmed_rpc_origin,
                )
            except A2AClientAppError as exc:
                _log("update", str(exc.code))
                raise
            selected = self._require_pinnable(result, "update")
            if (
                not same_origin(selected.rpc_url, stored_rpc_url)
                and had_secrets
                and not fresh_auth
            ):
                raise ValidationError(
                    "The target changed: re-enter the credentials before saving."
                )
            discovered = (result, selected)
            row = self._require(
                app_id, connection_id
            )  # may have been deleted meanwhile
            if row.update_date != captured:
                raise A2AClientAppError(A2AErrorCode.A2A_CONNECTION_CHANGED)
            auth_config = self._auth_for_update(
                data, row, fresh_auth
            )  # re-applied onto the re-read row

        values: dict[str, Any] = {}
        if "name" in fields and data.name is not None and data.name != row.name:
            new_tool_name = tool_name_for(data.name)
            self._ensure_names_free(app_id, data.name, new_tool_name, exclude_id=row.id)
            values.update(name=data.name, tool_name=new_tool_name)
        if "auth" in fields and data.auth is not None or fresh_auth:
            values["auth_config"] = auth_config
        # An explicit null clears the override, an omitted field keeps it: only model_fields_set tells them apart.
        if "description_override" in fields:
            values["description_override"] = data.description_override or None
        if "send_files_enabled" in fields and data.send_files_enabled is not None:
            values["send_files_enabled"] = data.send_files_enabled
        if "selected_skill_ids" in fields and data.selected_skill_ids is not None:
            info = (
                discovered[0].info if discovered else snapshot_info(row.card_snapshot)
            )
            _check_skills(info, data.selected_skill_ids, row.selected_skill_ids or ())
            values["selected_skill_ids"] = list(data.selected_skill_ids)
        if discovered:
            now = _now()
            values["card_url"] = discovered[0].input_url
            values.update(
                _snapshot_values(discovered[0], discovered[1], pin=True, now=now)
            )
            values.update(_verified_values(now, None))

        if values:
            self._write(app_id, connection_id, captured, values, "update")
        _log("update", "ok")
        return self._detail(self._require(app_id, connection_id))

    def _auth_for_update(
        self, data: A2AConnectionUpdate, row: A2AConnection, fresh: bool
    ) -> dict[str, Any]:
        if fresh:
            return _fresh_complete_auth(data.auth)
        if data.auth is not None:
            return build_auth_config(data.auth, row.auth_config)
        return dict(row.auth_config or {})

    # ---------------------------------------------------------------- delete

    def delete(self, app_id: int, connection_id: int) -> None:
        """Delete the connection; agent links and context rows go by FK cascade."""
        row = self._require(app_id, connection_id)
        A2AConnectionRepository.delete(self.db, row)
        self.db.commit()
        _log("delete", "ok")

    # ------------------------------------------------------------------ test

    async def test(self, app_id: int, connection_id: int) -> TestResponse:
        """Re-fetch the card and probe the pinned RPC endpoint; records the result in ``last_verified_*``.

        The card re-fetch validates reachability and validity only: the stored snapshot is never changed
        here (that is ``refresh``). If the row changed or vanished meanwhile the result is returned but not
        persisted.
        """
        self._require_enabled()
        row = self._require(app_id, connection_id)
        captured = row.update_date
        spec = spec_from_connection(row)
        usable, reason = usability_of_row(row)
        code: A2AErrorCode | None = None
        if not usable or spec is None:
            code = UnusableReason(reason or UnusableReason.NO_SNAPSHOT).code
        else:
            card_url, auth = row.card_url, spec.auth
            self._release_transaction()
            try:
                result, _diff = await self._discovery.refresh(
                    card_url,
                    auth,
                    old_info=spec.card_info,
                    old_rpc_url=spec.rpc_url,
                    selected_skill_ids=spec.selected_skill_ids,
                )
                if not result.usable:
                    code = result.error
                else:
                    probe = await self._adapter.probe(spec)
                    code = (
                        None
                        if probe.ok
                        else (probe.error_code or A2AErrorCode.A2A_PROTOCOL_ERROR)
                    )
            except A2AClientAppError as exc:
                code = exc.code
            except Exception as exc:  # noqa: BLE001 - never leak or propagate foreign error text
                _log_unexpected("test", exc)
                code = A2AErrorCode.A2A_PROTOCOL_ERROR
        now = _now()
        try:
            self._write(
                app_id, connection_id, captured, _verified_values(now, code), "test"
            )
        except NotFoundError:
            pass  # deleted meanwhile: the result is returned, nothing to persist
        except A2AClientAppError as exc:
            if exc.code != A2AErrorCode.A2A_CONNECTION_CHANGED:
                raise
        _log("test", "ok" if code is None else str(code))
        return TestResponse(
            status="ok" if code is None else "error",
            error_code=str(code) if code else None,
            checked_at=now,
        )

    # --------------------------------------------------------------- refresh

    async def refresh(self, app_id: int, connection_id: int) -> RefreshResponse:
        """Re-fetch the card, store the new snapshot and report what changed (never drops selected skills).

        The pinned RPC interface may move within its origin only. A card that now serves from a different RPC
        origin changes nothing: the old snapshot stays, ``last_verification_error`` becomes
        ``A2A_RPC_ORIGIN_NOT_CONFIRMED`` and the diff is returned; the admin re-pins through ``update`` with
        the credentials re-entered.
        """
        self._require_enabled()
        row = self._require(app_id, connection_id)
        captured = row.update_date
        spec = spec_from_connection(row)
        if spec is None:
            self._record_failure(
                app_id,
                connection_id,
                captured,
                A2AErrorCode.A2A_INVALID_CARD,
                "refresh",
            )
            raise A2AClientAppError(A2AErrorCode.A2A_INVALID_CARD)
        card_url, auth = row.card_url, spec.auth
        self._release_transaction()
        try:
            result, diff = await self._discovery.refresh(
                card_url,
                auth,
                old_info=spec.card_info,
                old_rpc_url=spec.rpc_url,
                selected_skill_ids=spec.selected_skill_ids,
            )
        except A2AClientAppError as exc:
            self._record_failure(app_id, connection_id, captured, exc.code, "refresh")
            raise
        except Exception as exc:  # noqa: BLE001 - never leak or propagate foreign error text
            _log_unexpected("refresh", exc)
            self._record_failure(
                app_id,
                connection_id,
                captured,
                A2AErrorCode.A2A_PROTOCOL_ERROR,
                "refresh",
            )
            raise A2AClientAppError(A2AErrorCode.A2A_PROTOCOL_ERROR) from None

        selected = result.selected_interface
        if selected is None:
            code = result.error or A2AErrorCode.A2A_NO_COMPATIBLE_BINDING
            self._record_failure(app_id, connection_id, captured, code, "refresh")
            raise A2AClientAppError(code)

        diff_out = RefreshDiffOut(
            rpc_url_changed=diff.rpc_url_changed,
            rpc_origin_now_differs=diff.rpc_origin_now_differs,
            removed_selected_skills=list(diff.removed_selected_skills),
            security_changed=diff.security_changed,
            input_modes_changed=diff.input_modes_changed,
            has_changes=diff.has_changes,
        )
        if not same_origin(selected.rpc_url, spec.rpc_url):
            code = A2AErrorCode.A2A_RPC_ORIGIN_NOT_CONFIRMED
            self._record_failure(
                app_id, connection_id, captured, code, "refresh", swallow_changed=False
            )
            _log("refresh", str(code))
            return RefreshResponse(
                detail=self._detail(self._require(app_id, connection_id)), diff=diff_out
            )

        now = _now()
        values = {
            **_snapshot_values(result, selected, pin=True, now=now),
            **_verified_values(now, None),
        }
        self._write(app_id, connection_id, captured, values, "refresh")
        _log("refresh", "ok")
        detail = self._detail(
            self._require(app_id, connection_id),
            warnings=[str(w.code) for w in result.warnings],
        )
        return RefreshResponse(detail=detail, diff=diff_out)

    # --------------------------------------------------------------- helpers

    def _require_enabled(self) -> None:
        if not self._cfg.enabled:
            raise A2AClientAppError(A2AErrorCode.A2A_CLIENT_DISABLED)

    def _require(self, app_id: int, connection_id: int) -> A2AConnection:
        row = A2AConnectionRepository.get(self.db, app_id, connection_id)
        if row is None:
            raise NotFoundError(_NOT_FOUND, "a2a_connection")
        return row

    def _release_transaction(self) -> None:
        """End the read-only transaction before a network wait, returning the pool connection.

        Uses ``rollback`` (never ``commit``) so unrelated pending work is not flushed; pending changes
        here would be a programming error, so they are refused instead of being lost.
        """
        if self.db.new or self.db.dirty or self.db.deleted:
            raise RuntimeError(
                "pending ORM changes must not be held across a network wait"
            )
        self.db.rollback()

    def _write(
        self,
        app_id: int,
        connection_id: int,
        expected: datetime | None,
        values: dict[str, Any],
        action: str,
    ) -> None:
        """Compare-and-set write, then commit.

        Raises ``A2A_CONNECTION_CHANGED`` (409) when the row changed since ``expected``, ``NotFoundError``
        (404) when it no longer exists.
        """
        try:
            matched = A2AConnectionRepository.update_if_unchanged(
                self.db, app_id, connection_id, expected, values
            )
        except IntegrityError as exc:
            self._raise_integrity(exc, action)
        if matched != 1:
            if A2AConnectionRepository.get(self.db, app_id, connection_id) is None:
                raise NotFoundError(_NOT_FOUND, "a2a_connection")
            _log(action, str(A2AErrorCode.A2A_CONNECTION_CHANGED))
            raise A2AClientAppError(A2AErrorCode.A2A_CONNECTION_CHANGED)
        self.db.commit()
        self.db.expire_all()

    def _record_failure(
        self,
        app_id: int,
        connection_id: int,
        expected: datetime | None,
        code: A2AErrorCode,
        action: str,
        *,
        swallow_changed: bool = True,
    ) -> None:
        try:
            self._write(
                app_id, connection_id, expected, _verified_values(_now(), code), action
            )
        except NotFoundError:
            if not swallow_changed:
                raise
        except A2AClientAppError as exc:
            if not (
                swallow_changed and exc.code == A2AErrorCode.A2A_CONNECTION_CHANGED
            ):
                raise
        _log(action, str(code))

    @staticmethod
    def _raise_integrity(exc: IntegrityError, action: str) -> None:
        """Map a known integrity failure to its domain error; anything else is re-raised unchanged."""
        if is_unique_violation(exc, _NAME_CONSTRAINTS):
            _log(action, str(A2AErrorCode.A2A_NAME_CONFLICT))
            raise A2AClientAppError(A2AErrorCode.A2A_NAME_CONFLICT) from None
        if is_foreign_key_violation(exc):
            raise NotFoundError("The App no longer exists.", "app") from None
        raise exc

    def _ensure_names_free(
        self, app_id: int, name: str, tool_name: str, *, exclude_id: int | None = None
    ) -> None:
        for existing in (
            A2AConnectionRepository.get_by_name(self.db, app_id, name),
            A2AConnectionRepository.get_by_tool_name(self.db, app_id, tool_name),
        ):
            if existing is not None and existing.id != exclude_id:
                raise A2AClientAppError(A2AErrorCode.A2A_NAME_CONFLICT)

    @staticmethod
    def _require_pinnable(result: DiscoveryResult, action: str) -> SelectedInterface:
        """The usable interface, or the discovery error; a cross-origin RPC needs the admin's confirmation."""
        selected = result.selected_interface
        if selected is None:
            code = result.error or A2AErrorCode.A2A_NO_COMPATIBLE_BINDING
            _log(action, str(code))
            raise A2AClientAppError(code)
        if not result.rpc_origin_confirmed:
            _log(action, str(A2AErrorCode.A2A_RPC_ORIGIN_NOT_CONFIRMED))
            raise A2AClientAppError(A2AErrorCode.A2A_RPC_ORIGIN_NOT_CONFIRMED)
        return selected

    def _list_item(
        self, row: A2AConnection, used_by_count: int
    ) -> A2AConnectionListItem:
        usable, reason = usability_of_row(row)
        return A2AConnectionListItem(
            id=row.id,
            name=row.name,
            tool_name=row.tool_name,
            remote_name=snapshot_remote_name(row.card_snapshot),
            card_url=redact_url(row.card_url),
            last_verified_at=row.last_verified_at,
            last_verification_status=row.last_verification_status,
            usable=usable,
            unusable_reason=reason,
            send_files_enabled=bool(row.send_files_enabled),
            used_by_count=used_by_count,
        )

    def _detail(
        self, row: A2AConnection, warnings: Sequence[str] | None = None
    ) -> A2AConnectionDetail:
        base = self._list_item(
            row, A2AConnectionRepository.usage_count(self.db, row.app_id, row.id)
        )
        info = snapshot_info(row.card_snapshot)
        preview: dict[str, Any] | None = None
        rpc_origin = origin(row.rpc_url or "") or None
        if info is not None:
            selected = (
                SelectedInterface(
                    rpc_url=row.rpc_url,
                    binding=row.rpc_binding or "",
                    protocol_version=row.rpc_protocol_version or "",
                    tenant=row.rpc_tenant or "",
                )
                if row.rpc_url
                else UsabilityError(A2AErrorCode.A2A_NO_COMPATIBLE_BINDING)
            )
            preview = dict(
                build_preview(
                    info, row.card_url, selected, row.selected_skill_ids or ()
                )
            )
            if warnings is None:
                warnings = [
                    str(w.code)
                    for w in evaluate_security(info, auth_from_config(row.auth_config))
                ]
        return A2AConnectionDetail(
            **base.model_dump(),
            auth=mask_auth_config(row.auth_config),
            description_override=row.description_override,
            selected_skill_ids=list(row.selected_skill_ids or ()),
            preview=preview,
            rpc_url=redact_url(row.rpc_url or "") or None,
            rpc_origin=rpc_origin,
            rpc_origin_differs=bool(rpc_origin)
            and rpc_origin_differs(row.rpc_url or "", row.card_url),
            warnings=list(warnings or ()),
            card_fetched_at=row.card_fetched_at,
            last_verification_error=row.last_verification_error,
        )


# ----------------------------------------------------------- module helpers


def _log_unexpected(action: str, exc: BaseException) -> None:
    logger.warning(
        "a2a.client.admin action=%s unexpected exc=%s", action, type(exc).__name__
    )


def _normalize_card_url(card_url: str) -> str:
    """The stored form of an admin-entered card URL (well-known resolved, userinfo/query rejected)."""
    checked = validate_card_url(card_url)
    if isinstance(checked, A2AErrorCode):
        raise A2AClientAppError(checked)
    normalized = redact_url(resolve_card_url(checked))
    if not normalized:
        raise A2AClientAppError(A2AErrorCode.A2A_INVALID_URL)
    return normalized


def _check_skills(
    info: AgentCardInfo | None, wanted: Sequence[str], already: Sequence[str]
) -> None:
    """Newly selected skill ids must exist in the card (ids kept from before may have vanished)."""
    known = {s.id for s in info.skills} if info is not None else set()
    if any(sid not in known and sid not in already for sid in wanted):
        raise ValidationError(
            "One or more selected skills do not exist in the remote agent card."
        )


def _snapshot_values(
    result: DiscoveryResult, selected: SelectedInterface, *, pin: bool, now: datetime
) -> dict[str, Any]:
    """Column values for a discovery result. ``pin`` also (re)pins the RPC interface."""
    values: dict[str, Any] = {
        "card_snapshot": build_snapshot(result.info, result.raw_card),
        "card_fetched_at": now,
        "card_final_url": redact_url(result.final_url) or None,
    }
    if pin:
        values.update(
            rpc_url=selected.rpc_url,
            rpc_binding=selected.binding,
            rpc_protocol_version=selected.protocol_version,
            rpc_tenant=selected.tenant,
        )
    return values


def _verified_values(now: datetime, code: A2AErrorCode | None) -> dict[str, Any]:
    return {
        "last_verified_at": now,
        "last_verification_status": "ok" if code is None else "error",
        "last_verification_error": None if code is None else str(code),
    }
