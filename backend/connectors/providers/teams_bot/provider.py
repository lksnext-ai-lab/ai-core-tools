"""``TeamsBotProvider``: Microsoft Teams (Azure Bot) as an input channel.

Wires the pure modules of this package (token validation, activity parsing, serviceUrl guard, token client,
replies) into the inbound contract. Signing keys are downloaded in ``_prepare_authentication`` (the only async
step of verification); ``_authenticate`` is synchronous and offline.

Both ``AsyncJwksCache`` and ``TokenClient`` are safe across event loops (request path and DBOS workers). Entra key
downloads share one global budget, so evicting a tenant's cache never buys a free refresh.
"""

import threading
import time
from collections import OrderedDict
from collections.abc import Callable, Mapping
from dataclasses import dataclass

from connectors.core.contracts import Direction, InboundCapabilities, ProviderDescriptor
from connectors.core.inbound import (
    BaseInboundProvider,
    InboundMessage,
    RawInboundRequest,
    VerifiedRequest,
)
from connectors.core.inbound_types import (
    AccessDecision,
    ConnectionTestResult,
    CredentialField,
    InboundAuthError,
    InboundChannelExample,
    InboundConfigDescription,
    InboundErrorCode,
    InboundScope,
    InboundUnavailableError,
    ParsedInbound,
    ReplyFormat,
    ReplyResult,
)
from connectors.core.jwks import AsyncJwksCache, KeySnapshot, KeysUnavailableError
from connectors.core.messages import JsonValue
from connectors.core.settings import InboundSettingsBase
from connectors.providers.teams_bot.activity import (
    check_tenant_access,
    parse_activity,
    validate_reply_data,
)
from connectors.providers.teams_bot.auth import (
    IssuerKind,
    KeySource,
    key_source,
    load_activity_body,
    peek_token,
    select_issuer,
    validate_activity_request,
)
from connectors.providers.teams_bot.config import (
    TeamsBotChannelSettings,
    TeamsBotPublicConfig,
    parse_teams_bot_settings,
)
from connectors.providers.teams_bot.constants import (
    BOT_FRAMEWORK_JWKS_HOSTS,
    BOT_FRAMEWORK_OPENID_METADATA_URL,
    ENTRA_COLD_BACKOFF_CAP_S,
    ENTRA_JWKS_HOSTS,
    ENTRA_JWKS_URL_TEMPLATE,
    ENTRA_KEY_DOWNLOADS_PER_MINUTE,
    ENTRA_KEY_DOWNLOADS_RESERVED,
)
from connectors.providers.teams_bot.reply import send_teams_reply, send_teams_typing
from connectors.providers.teams_bot.token_client import TokenClient

ENTRA_CACHE_MAX_ENTRIES = 256
_EXAMPLE_APP_ID = "11111111-2222-4333-8444-555555555555"
_EXAMPLE_TENANT_ID = "aaaaaaaa-bbbb-4ccc-8ddd-eeeeeeeeeeee"
_EXAMPLE_SECRET = "example-client-secret-not-real-0123"


class _DownloadBudget:
    """Two token buckets (refilled continuously) shared by every Entra key cache.

    The ``reserved`` bucket is only for caches that already hold keys (``established``); the shared bucket
    serves everyone, so caches that never succeeded cannot use the reserve.
    """

    def __init__(
        self,
        per_minute: int,
        reserved: int = 0,
        clock: Callable[[], float] = time.monotonic,
    ) -> None:
        if not 0 <= reserved < per_minute:
            raise ValueError("reserved share must be smaller than the budget")
        self._clock = clock
        self._lock = threading.Lock()
        self._rates = {
            "reserved": reserved / 60.0,
            "shared": (per_minute - reserved) / 60.0,
        }
        self._caps = {
            "reserved": float(reserved),
            "shared": float(per_minute - reserved),
        }
        self._tokens = dict(self._caps)
        self._updated = clock()

    def take(self, established: bool = False) -> bool:
        with self._lock:
            now = self._clock()
            for name in self._tokens:
                self._tokens[name] = min(
                    self._caps[name],
                    self._tokens[name] + (now - self._updated) * self._rates[name],
                )
            self._updated = now
            for name in ("reserved", "shared") if established else ("shared",):
                if self._tokens[name] >= 1.0:
                    self._tokens[name] -= 1.0
                    return True
            return False


@dataclass(frozen=True)
class _AuthMaterial:
    issuer: IssuerKind
    keys: Mapping[KeySource, KeySnapshot]


def _reject() -> InboundAuthError:
    return InboundAuthError(InboundErrorCode.AUTH_REJECTED)


def _typed(settings: InboundSettingsBase) -> TeamsBotChannelSettings:
    if not isinstance(settings, TeamsBotChannelSettings):
        raise TypeError("settings do not belong to this provider")
    return settings


class TeamsBotProvider(BaseInboundProvider):
    descriptor = ProviderDescriptor(
        key="teams_bot",
        name="Microsoft Teams (Azure Bot)",
        directions=frozenset({Direction.INBOUND}),
        outbound=None,
        inbound=InboundCapabilities(
            max_reply_chars=7000,
            reply_format=ReplyFormat.MARKDOWN,
            typing_indicator=True,
            typing_refresh_seconds=8.0,
            mention_required_in_shared=True,
            max_body_bytes=262_144,
            credential_bound_fields=("bot_app_id",),
            connection_test_fields=("app_type", "bot_tenant_id"),
        ),
    )

    def __init__(self) -> None:
        self._lock = (
            threading.Lock()
        )  # guards the Entra cache map and the budget swap; never held across an await
        self.reset_caches()

    def reset_caches(self) -> None:
        """Drop every cached signing key, token and download budget. Tests only: not safe against concurrent use."""
        with self._lock:
            self._token_client = TokenClient()
            self._bot_framework_keys = self._new_bot_framework_cache()
            self._entra_budget = _DownloadBudget(
                ENTRA_KEY_DOWNLOADS_PER_MINUTE, ENTRA_KEY_DOWNLOADS_RESERVED
            )
            self._entra_keys: OrderedDict[str, AsyncJwksCache] = OrderedDict()

    # ---- key caches -----------------------------------------------------------------------------
    @staticmethod
    def _new_bot_framework_cache() -> AsyncJwksCache:
        return AsyncJwksCache(
            metadata_url=BOT_FRAMEWORK_OPENID_METADATA_URL,
            jwks_url=None,
            allowed_hosts=BOT_FRAMEWORK_JWKS_HOSTS,
        )

    def _keys_cache(
        self, source: KeySource, config: TeamsBotPublicConfig
    ) -> AsyncJwksCache:
        if source is KeySource.BOT_FRAMEWORK:
            return self._bot_framework_keys
        # Always from the channel configuration, never from the token.
        tenant = config.bot_tenant_id
        if tenant is None:
            raise _reject()
        with self._lock:
            cache = self._entra_keys.get(tenant)
            if cache is None:
                cache = self._new_entra_cache(tenant)
                self._entra_keys[tenant] = cache
                self._evict_over_limit(keep=tenant)
            else:
                self._entra_keys.move_to_end(tenant)
            return cache

    def _new_entra_cache(self, tenant: str) -> AsyncJwksCache:
        def allowed() -> bool:
            return self._entra_budget.take(established=cache.has_succeeded)

        cache = AsyncJwksCache(
            metadata_url=None,
            jwks_url=ENTRA_JWKS_URL_TEMPLATE.format(tenant=tenant),
            allowed_hosts=ENTRA_JWKS_HOSTS,
            download_allowed=allowed,
            cold_backoff_cap_s=ENTRA_COLD_BACKOFF_CAP_S,
        )
        return cache

    def _evict_over_limit(self, keep: str) -> None:
        """Make room for ``keep`` (the tenant just admitted, never the victim).

        The oldest caches without usable keys go first; when every other cache holds keys, the least recently used
        one goes (it pays one budgeted download when it comes back). The tenant comes from channel configuration,
        so admission is not attacker-driven; download amplification is bounded by the budget.
        """
        while len(self._entra_keys) > ENTRA_CACHE_MAX_ENTRIES:
            others = [t for t in self._entra_keys if t != keep]
            victim = next(
                (t for t in others if not self._entra_keys[t].has_usable_keys),
                others[0],
            )
            del self._entra_keys[victim]

    # ---- verification ---------------------------------------------------------------------------
    async def _prepare_authentication(
        self, raw: RawInboundRequest, settings: InboundSettingsBase
    ) -> object | None:
        typed = _typed(settings)
        peek = peek_token(raw.headers.get("authorization"))
        if peek is None or peek.alg != "RS256":
            raise _reject()
        issuer = select_issuer(peek.iss, typed)
        if issuer is None:
            raise _reject()  # nothing is downloaded for an issuer this channel does not accept
        source = key_source(issuer)
        try:
            snapshot = await self._keys_cache(source, typed.public_config).snapshot_for(
                peek.kid
            )
        except KeysUnavailableError:
            # The keys could not be downloaded (or are in backoff): the request may be genuine, so this is not a
            # rejection; the caller answers a retryable 503.
            raise InboundUnavailableError from None
        return _AuthMaterial(issuer=issuer, keys={source: snapshot})

    def _authenticate(
        self,
        raw: RawInboundRequest,
        settings: InboundSettingsBase,
        material: object | None,
    ) -> Mapping[str, JsonValue]:
        if not isinstance(material, _AuthMaterial):
            raise _reject()
        claims, _activity = validate_activity_request(
            authorization=raw.headers.get("authorization"),
            body=raw.body,
            settings=_typed(settings),
            issuer=material.issuer,
            keys=material.keys,
        )
        return claims  # identity only: the message is parsed from the body by ``_parse_verified``

    def _parse_verified(self, verified: VerifiedRequest) -> ParsedInbound:
        # The body was already accepted by ``validate_activity_request`` (same loader); an error becomes a clean
        # ``ValueError("Malformed inbound payload")`` in ``parse``.
        return parse_activity(load_activity_body(verified.request.body))

    # ---- replies --------------------------------------------------------------------------------
    def _validate_reply_data(self, data: Mapping[str, str]) -> None:
        validate_reply_data(data)

    async def _send_reply(
        self,
        settings: InboundSettingsBase,
        scope: InboundScope,
        data: Mapping[str, str],
        text: str,
    ) -> ReplyResult:
        return await send_teams_reply(
            self._token_client, _typed(settings), scope.channel_id, data, text
        )

    async def _send_typing(
        self,
        settings: InboundSettingsBase,
        scope: InboundScope,
        data: Mapping[str, str],
    ) -> ReplyResult:
        return await send_teams_typing(
            self._token_client, _typed(settings), scope.channel_id, data
        )

    # ---- channel configuration ------------------------------------------------------------------
    def parse_channel_settings(
        self,
        public_config: Mapping[str, JsonValue] | None,
        credentials: Mapping[str, str] | None,
    ) -> InboundSettingsBase:
        return parse_teams_bot_settings(public_config, credentials)

    def check_access(
        self, settings: InboundSettingsBase, message: InboundMessage
    ) -> AccessDecision:
        return check_tenant_access(_typed(settings), message)

    def provider_identity(self, settings: InboundSettingsBase) -> str | None:
        return _typed(settings).public_config.bot_app_id.lower()

    async def test_connection(
        self, settings: InboundSettingsBase, scope: InboundScope | None = None
    ) -> ConnectionTestResult:
        # ``scope`` is None before the channel exists; the probe never caches a token, so it needs no channel key.
        return await self._token_client.probe(_typed(settings))

    def example_channel(self) -> InboundChannelExample:
        return InboundChannelExample(
            public_config={
                "app_type": "single_tenant",
                "bot_app_id": _EXAMPLE_APP_ID,
                "bot_tenant_id": _EXAMPLE_TENANT_ID,
                "allowed_tenant_ids": [_EXAMPLE_TENANT_ID],
            },
            credentials={"client_secret": _EXAMPLE_SECRET},
        )

    def describe_config(self) -> InboundConfigDescription:
        return InboundConfigDescription(
            public_config_schema=TeamsBotPublicConfig.model_json_schema(),
            credential_fields=(CredentialField("client_secret", True),),
        )
