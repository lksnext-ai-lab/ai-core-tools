"""Card discovery (plan.md AD-7): fetch, parse, select, validate the RPC URL, extended card, warnings.

Persists nothing and has no FastAPI dependency. The SDK is reached only through the injected adapter.
"""

from __future__ import annotations

import dataclasses
from collections.abc import Sequence
from dataclasses import dataclass, field
from typing import Any, Protocol

from services.a2a_client.card_fetcher import CardFetcher, url_error_code
from services.a2a_client.card_policy import (
    CardPreview,
    CardWarning,
    RefreshDiff,
    SelectedInterface,
    UsabilityError,
    WarningCode,
    build_preview,
    diff_snapshots,
    evaluate_input_modes,
    evaluate_security,
    origin,
    redact_url,
    resolve_card_url,
    select_interface,
)
from services.a2a_client.errors import A2AClientAppError, A2AErrorCode
from services.a2a_client.types import (
    A2AConnectionSpec,
    AgentCardInfo,
    AuthScheme,
    ConnectionAuth,
)
from utils.a2a_client_config import A2AClientConfig
from utils.logger import get_logger
from utils.ssrf_guard import validate_url_async

logger = get_logger(__name__)


class CardAdapter(Protocol):
    """The slice of ``A2ASdkAdapter`` discovery needs."""

    def parse_card(self, data: dict) -> tuple[AgentCardInfo, dict]: ...

    def with_interfaces_of(self, ext_raw: dict, public_raw: dict) -> dict: ...

    async def fetch_extended_card(
        self, spec: A2AConnectionSpec
    ) -> tuple[AgentCardInfo, dict]: ...


@dataclass(frozen=True)
class DiscoveryResult:
    """Outcome of a discovery.

    ``input_url`` is the (query-stripped) card URL the admin entered; its origin is the
    credential-trusted card origin (D-6, same-origin file downloads, ``apply_to_card_fetch``). ``final_url``
    is where redirects ended and is informational only.
    """

    preview: CardPreview
    info: AgentCardInfo
    raw_card: dict[str, Any] = field(repr=False)
    final_url: str
    input_url: str
    selected: SelectedInterface | UsabilityError
    warnings: tuple[CardWarning, ...] = ()
    # The RPC origin is the card's own, the one the admin confirmed, or (refresh) the already pinned one.
    rpc_origin_confirmed: bool = False

    @property
    def usable(self) -> bool:
        return isinstance(self.selected, SelectedInterface)

    @property
    def selected_interface(self) -> SelectedInterface | None:
        return self.selected if isinstance(self.selected, SelectedInterface) else None

    @property
    def error(self) -> A2AErrorCode | None:
        return self.selected.code if isinstance(self.selected, UsabilityError) else None


class A2ADiscoveryService:
    """Discovers a remote agent's card. Raises :class:`A2AClientAppError` for hard failures; an
    unusable-but-valid card (no compatible binding, unsupported version) is returned, not raised."""

    def __init__(
        self, fetcher: CardFetcher, adapter: CardAdapter, cfg: A2AClientConfig
    ):
        self._fetcher = fetcher
        self._adapter = adapter
        self._cfg = cfg

    async def discover(
        self,
        card_url: str,
        auth: ConnectionAuth,
        selected_skill_ids: Sequence[str] = (),
        *,
        confirmed_rpc_origin: str | None = None,
    ) -> DiscoveryResult:
        """Fetch and evaluate the card at ``card_url`` (a base URL or a full card URL).

        Credentials are sent to the RPC endpoint (extended card) only when its origin equals the
        entered card URL's origin, or equals ``confirmed_rpc_origin`` (what the admin confirmed after
        seeing the cross-origin warning). Otherwise the extended card is skipped with a warning.

        Raises:
            A2AClientAppError: ``A2A_CLIENT_DISABLED``, any fetch error code, ``A2A_INVALID_CARD``,
                or ``A2A_BLOCKED_DESTINATION`` / ``A2A_INVALID_URL`` / ``A2A_UNREACHABLE`` for the
                advertised RPC URL.
        """
        entered = resolve_card_url(card_url)
        trusted = {origin(entered)}
        confirmed = origin(confirmed_rpc_origin) if confirmed_rpc_origin else ""
        if confirmed:  # an unparseable value adds no trust
            trusted.add(confirmed)
        return await self._discover(
            entered, auth, selected_skill_ids, trusted_rpc_origins=trusted
        )

    async def refresh(
        self,
        card_url: str,
        auth: ConnectionAuth,
        *,
        old_info: AgentCardInfo,
        old_rpc_url: str,
        selected_skill_ids: Sequence[str] = (),
    ) -> tuple[DiscoveryResult, RefreshDiff]:
        """Re-discover and diff against the stored snapshot. Selected skills are never dropped here.

        Credentials never go to an RPC origin other than the stored one: a changed origin skips the
        extended card and is reported through ``rpc_origin_now_differs``; nothing is re-pinned silently.
        """
        entered = resolve_card_url(card_url)
        result = await self._discover(
            entered, auth, selected_skill_ids, trusted_rpc_origins={origin(old_rpc_url)}
        )
        new_rpc = result.selected_interface.rpc_url if result.selected_interface else ""
        diff = diff_snapshots(
            old_info,
            result.info,
            old_rpc_url,
            new_rpc,
            selected_skill_ids,
            origin(result.input_url),
        )
        return result, diff

    async def _discover(
        self,
        entered_url: str,
        auth: ConnectionAuth,
        selected_skill_ids: Sequence[str],
        *,
        trusted_rpc_origins: set[str],
    ) -> DiscoveryResult:
        if not self._cfg.enabled:
            raise A2AClientAppError(A2AErrorCode.A2A_CLIENT_DISABLED)

        input_url = redact_url(entered_url)
        raw_json, final_url = await self._fetcher.fetch(entered_url, auth)
        info, raw_card = self._adapter.parse_card(raw_json)

        warnings: list[CardWarning] = []
        if origin(final_url) != origin(input_url):
            warnings.append(CardWarning(WarningCode.CARD_REDIRECTED_CROSS_ORIGIN))

        selected = select_interface(info)
        if isinstance(selected, SelectedInterface):
            await self._validate_rpc_url(selected.rpc_url)
            if info.extended_card and auth.scheme != AuthScheme.NONE:
                if origin(selected.rpc_url) not in trusted_rpc_origins:
                    warnings.append(
                        CardWarning(WarningCode.EXTENDED_CARD_SKIPPED_CROSS_ORIGIN)
                    )
                else:
                    extended = await self._extended_card(
                        info, raw_card, selected, auth, final_url
                    )
                    if extended is None:
                        warnings.append(
                            CardWarning(WarningCode.EXTENDED_CARD_UNAVAILABLE)
                        )
                    else:
                        info, raw_card, selected = extended
        warnings.extend(evaluate_security(info, auth))
        warnings.extend(evaluate_input_modes(info, selected_skill_ids))

        preview = build_preview(info, input_url, selected, selected_skill_ids)
        logger.info(
            "a2a client discovery target=%s usable=%s warnings=%d",
            final_url,
            isinstance(selected, SelectedInterface),
            len(warnings),
        )
        return DiscoveryResult(
            preview=preview,
            info=info,
            raw_card=raw_card,
            final_url=final_url,
            input_url=input_url,
            selected=selected,
            warnings=tuple(warnings),
            rpc_origin_confirmed=isinstance(selected, SelectedInterface)
            and origin(selected.rpc_url) in trusted_rpc_origins,
        )

    async def _validate_rpc_url(self, rpc_url: str) -> None:
        """Independent SSRF validation of the card-advertised RPC URL (NFR-3, D-6)."""
        policy = self._cfg.ssrf_policy
        blocked = await validate_url_async(
            rpc_url, policy=policy, timeout_s=self._cfg.connect_timeout_s
        )
        if blocked is not None:
            code = url_error_code(blocked, rpc_url, policy)
            logger.warning(
                "a2a client rpc url rejected code=%s target=%s",
                code,
                redact_url(rpc_url),
            )
            raise A2AClientAppError(code)

    async def _extended_card(
        self,
        info: AgentCardInfo,
        raw_card: dict,
        selected: SelectedInterface,
        auth: ConnectionAuth,
        final_url: str,
    ) -> tuple[AgentCardInfo, dict, SelectedInterface] | None:
        """The authenticated extended card (FR-16), fully re-validated; ``None`` keeps the public card.

        The remote's ``supported_interfaces`` are not trusted: interface selection and the RPC SSRF
        check run again, and an extended card may not move the RPC to another origin (credentials were
        only approved for the current one). When the remote returns the pinned public card (the SDK
        echo), the public interface list is kept.
        """
        probe = A2AConnectionSpec.for_probe(
            name=info.name,
            card_info=info,
            raw_card=raw_card,
            rpc_url=selected.rpc_url,
            rpc_binding=selected.binding,
            rpc_protocol_version=selected.protocol_version,
            rpc_tenant=selected.tenant,
            card_final_url=final_url,
            auth=auth,
        )
        try:
            ext_info, ext_raw = await self._adapter.fetch_extended_card(probe)
        except A2AClientAppError as exc:
            logger.warning(
                "a2a client extended card ignored code=%s target=%s",
                exc.code,
                final_url,
            )
            return None
        ext_selected = select_interface(ext_info)
        if isinstance(ext_selected, UsabilityError):
            logger.warning(
                "a2a client extended card ignored code=%s target=%s",
                ext_selected.code,
                final_url,
            )
            return None
        if ext_selected == selected:
            ext_info = dataclasses.replace(ext_info, interfaces=info.interfaces)
            return (
                ext_info,
                self._adapter.with_interfaces_of(ext_raw, raw_card),
                ext_selected,
            )
        if origin(ext_selected.rpc_url) != origin(selected.rpc_url):
            logger.warning(
                "a2a client extended card ignored: moves the rpc origin target=%s",
                final_url,
            )
            return None
        try:
            await self._validate_rpc_url(ext_selected.rpc_url)
        except A2AClientAppError as exc:
            logger.warning(
                "a2a client extended card ignored code=%s target=%s",
                exc.code,
                final_url,
            )
            return None
        return ext_info, ext_raw, ext_selected
