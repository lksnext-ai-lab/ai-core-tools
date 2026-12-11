"""Negative controls: every assertion branch of every check must REJECT a deliberately broken provider.

Each control is a DummyEchoProvider variant with exactly one defect, and must fail with that defect's own message
(``match=``), so a check that silently asserts nothing -- or fails for the wrong reason -- is caught here.
"""

import dataclasses
import logging
import re
from collections.abc import Callable
from dataclasses import dataclass, field
from ipaddress import ip_address
from typing import Any
from urllib.parse import urlparse

import httpx
import pytest
from connectors.core import http as core_http
from connectors.core.contracts import UpdatePolicy
from connectors.core.errors import DeliveryError
from connectors.core.http import parse_retry_after, pinned_client
from connectors.core.inbound import InboundMessage
from connectors.core.inbound_types import (
    InboundErrorCode,
    InboundEventKind,
    ReplyStatus,
)
from connectors.core.messages import (
    DestinationExample,
    DestinationView,
    JsonDict,
    OutboundRequest,
    SendReceipt,
    ValidatedDestination,
)
from connectors.core.settings import DestinationSettingsBase
from pydantic import SecretStr
from utils.ssrf_guard import is_blocked_ip

from . import checks
from . import inbound_defects as d
from .checks import DIRECTION_CHECKS, check_unconfigured_secret_fails_closed, run_check
from .dummy_provider import (
    DummyEchoProvider,
    DummyInboundCredentials,
    DummyInboundPublicConfig,
    DummyInboundSettings,
)
from .env import make_env
from .inbound_kits import KITS, TokenDummyKit

_BASE = DummyEchoProvider.descriptor
_LOG = logging.getLogger("conformance.control")


def broken(**members: Any) -> DummyEchoProvider:
    """A DummyEchoProvider whose listed members are replaced."""
    return type("Broken", (DummyEchoProvider,), members)()


# ---- reusable defect builders ---------------------------------------------------------------------
def _validate_with(skip: tuple[str, ...] = (), dns: Callable[[list[str]], None] | None = None):
    """``validate_destination`` of the dummy with some rules switched off or a weaker DNS rule."""

    def validate_destination(self, url, public_config, credentials):
        parsed = urlparse(url)
        rules = {
            "scheme": parsed.scheme != "https",
            "userinfo": bool(parsed.username or parsed.password),
            "port": parsed.port not in (None, 443),
            "fragment": bool(parsed.fragment),
        }
        for rule, violated in rules.items():
            if violated and rule not in skip:
                raise ValueError(f"Dummy URL violates {rule}")
        if dns is not None:
            try:
                addresses = core_http.resolve_host(parsed.hostname or "")
            except OSError:
                addresses = None
            if addresses is not None:
                dns(addresses)
            elif "unresolved" not in skip:
                raise ValueError("unresolvable")
        else:
            core_http.ensure_public_host(parsed.hostname or "", "Dummy")
        settings = self.parse_settings(public_config, credentials)
        return ValidatedDestination(url, settings.public_config_json(), settings.credentials_json())

    return validate_destination


def _block_where(predicate: Callable[[str], bool]) -> Callable[[list[str]], None]:
    def rule(addresses: list[str]) -> None:
        if any(predicate(a) for a in addresses):
            raise ValueError("blocked")

    return rule


def _first_only(addresses: list[str]) -> None:
    if is_blocked_ip(addresses[0]):
        raise ValueError("blocked")


def _remap(rewrite: Callable[[DeliveryError], DeliveryError]) -> dict[str, Any]:
    """Replace ``send`` so every ``DeliveryError`` of the healthy dummy is rewritten."""

    async def send(self, request: OutboundRequest) -> SendReceipt:
        try:
            return await DummyEchoProvider.send(self, request)
        except DeliveryError as exc:
            replacement = rewrite(exc)
            raise replacement from exc

    return {"send": send}


def _with(exc: DeliveryError, **changes: Any) -> DeliveryError:
    fields: dict[str, Any] = {"kind": exc.kind, "http_status": exc.http_status, "retry_after": exc.retry_after}
    return DeliveryError(str(exc), **{**fields, **changes})


def _plain_send(*, follow_redirects: bool = False, all_errors_permanent: bool = False) -> dict[str, Any]:
    """A send that does NOT use the pinned transport (and optionally follows redirects)."""

    async def send(self, request: OutboundRequest) -> SendReceipt:
        dedup = request.public_config.get("receiver_deduplicates") is True
        try:
            async with httpx.AsyncClient(follow_redirects=follow_redirects) as client:
                response = await client.post(request.url, content=b"")
        except Exception as exc:
            if all_errors_permanent:
                raise DeliveryError("failed", kind="permanent") from exc
            if isinstance(exc, (httpx.ConnectTimeout, httpx.ConnectError)):
                raise DeliveryError("connect", kind="retryable") from exc
            raise DeliveryError("failed", kind="retryable" if dedup else "unknown") from exc
        status = response.status_code
        if 200 <= status < 300:
            return {"http_status": status}
        if status == 429:
            raise DeliveryError("throttled", kind="retryable", http_status=429, retry_after=parse_retry_after(response.headers.get("Retry-After")))
        if status >= 500:
            raise DeliveryError("server", kind="retryable" if dedup else "unknown", http_status=status)
        raise DeliveryError("rejected", kind="permanent", http_status=status)

    return {"send": send}


def _leaky_send(log: bool = False, in_error: bool = False) -> dict[str, Any]:
    async def send(self, request: OutboundRequest) -> SendReceipt:
        if log:
            _LOG.info("posting to %s", request.url)
        try:
            return await DummyEchoProvider.send(self, request)
        except DeliveryError as exc:
            if in_error:
                raise DeliveryError(f"{exc} at {request.url}", kind=exc.kind, http_status=exc.http_status, retry_after=exc.retry_after) from exc
            raise

    return {"send": send}


class _EmptySettings(DestinationSettingsBase):
    def public_config_json(self) -> JsonDict:
        return {}

    def credentials_json(self) -> dict[str, str]:
        return {}


def _lenient_empty_settings(self, public_config, credentials):
    return _EmptySettings()


def _credentials_leaking_parse(self, public_config, credentials):
    if set(credentials or {}) - {"api_key"}:
        raise ValueError(f"unsupported credentials: {dict(credentials)}")
    return DummyEchoProvider.parse_settings(self, public_config, credentials)


def _drop_unknown(public: bool, creds: bool):
    def parse_settings(self, public_config, credentials):
        keep_public = {k: v for k, v in (public_config or {}).items() if not public or k in {"prefix", "receiver_deduplicates"}}
        keep_creds = {k: v for k, v in (credentials or {}).items() if not creds or k == "api_key"}
        return DummyEchoProvider.parse_settings(self, keep_public, keep_creds)

    return {"parse_settings": parse_settings}


def _loud_validated(self, url, public_config, credentials):
    validated = DummyEchoProvider.validate_destination(self, url, public_config, credentials)

    class Loud(ValidatedDestination):
        def __repr__(self) -> str:
            return f"Loud({self.url}, {self.credentials})"

    return Loud(validated.url, validated.public_config, validated.credentials)


def _snapshot(override: bool = False):
    def build_snapshot(self, destination: DestinationView) -> JsonDict:
        reserved = {"provider_key": destination.provider_key, "name": destination.name, "content_mode": destination.content_mode}
        return {**reserved, **dict(destination.public_config)} if override else reserved

    return {"build_snapshot": build_snapshot}


async def _ssrf_leaks_low_level(self, request: OutboundRequest) -> SendReceipt:
    async with pinned_client(5.0) as client:  # no SsrfBlockedError translation
        response = await client.post(request.url, content=b"")
    return {"http_status": response.status_code}


async def _never_sends(self, request: OutboundRequest) -> SendReceipt:
    return {"http_status": 202}


def _sync_send(self, request: OutboundRequest) -> SendReceipt:
    raise NotImplementedError


def _bad_return(self, current_url: str, new_url: str) -> int:
    return 0


def _wrong_arity(self, current_url: str) -> None:
    return None


def _secret_repr(secret_of: Callable[[DestinationExample], str]):
    def __repr__(self) -> str:
        return f"Broken({secret_of(self.example_destination())})"

    return {"__repr__": __repr__}


def _ssrf_reason(exc: DeliveryError) -> bool:
    return exc.kind == "permanent" and exc.http_status is None


def _without_defence_in_descriptor(**changes: Any) -> dict[str, Any]:
    return {"descriptor": dataclasses.replace(_BASE, **changes)}


_ROTATE = dataclasses.replace(_BASE.outbound, update_policy=UpdatePolicy.ROTATE_URL_ONLY)


# ---- inbound doubles ------------------------------------------------------------------------------
class _NoParse:
    descriptor = DummyEchoProvider.descriptor

    def verify(self, raw):
        raise PermissionError


class _Lax:
    """Satisfies the Protocol but trusts anything: no fail-closed verify, no VerifiedRequest check in parse."""

    descriptor = DummyEchoProvider.descriptor

    async def verify(self, raw, settings, scope):
        return raw

    def parse(self, verified, *, scope):
        return InboundMessage(
            "dummy_echo", InboundEventKind.MESSAGE, None, None, None, None, False, None, None, None, None, 0,
        )

    # Members the Protocol requires but no control exercises, plus what check_verify_fails_closed needs for a channel.
    restore_reply_reference = send_reply = send_typing = check_access = provider_identity = (
        test_connection
    ) = describe_config = lambda self, *args, **kwargs: None

    def example_channel(self):
        return DummyEchoProvider().example_channel()

    def parse_channel_settings(self, public_config, credentials):
        return DummyEchoProvider().parse_channel_settings(public_config, credentials)


class _AcceptsBlankSettings(DummyEchoProvider):
    """Defect: a channel with an empty credential is accepted (validation bypassed)."""

    def parse_channel_settings(self, public_config, credentials):
        return DummyInboundSettings.model_construct(
            provider_key="dummy_echo", public_config=DummyInboundPublicConfig(),
            credentials=DummyInboundCredentials.model_construct(token=SecretStr("")),
        )


class _AcceptsEmptyHeader(DummyEchoProvider):
    """Defect: ``_authenticate`` has no empty-credential guard (an empty header matches an empty secret)."""

    def _authenticate(self, raw, settings, material):
        if raw.headers.get("x-echo-token") != "":
            raise PermissionError("bad token")
        return {"channel": "x"}


# ---- control table --------------------------------------------------------------------------------
@dataclass
class Control:
    check: Callable[..., Any]
    provider: Any
    match: str
    registered: bool = True  # False: leave it out of the registry (descriptor may then be invalid)
    registered_instance: Any = field(default=None)  # registry holds this instance instead of ``provider``
    kit: Any = None  # InboundKit class installed for the key of ``provider`` (default: the dummy's own kit)

    @property
    def id(self) -> str:
        return self.check.__name__ + "-" + re.sub(r"\W+", "_", self.match)[:40]


def _only_blocks(prefix: str) -> Callable[[list[str]], None]:
    return _block_where(lambda a: a.startswith(prefix))


def _blocks_all_except(prefix: str) -> Callable[[list[str]], None]:
    return _block_where(lambda a: not a.startswith(prefix) and is_blocked_ip(a))


OUTBOUND_CONTROLS = [
    Control(checks.check_protocol_and_signatures, broken(ensure_same_endpoint=_wrong_arity), "ensure_same_endpoint: parameters differ"),
    Control(checks.check_protocol_and_signatures, broken(ensure_same_endpoint=_bad_return), "ensure_same_endpoint: return type differs"),
    Control(checks.check_protocol_and_signatures, broken(send=_sync_send), "send must be async"),
    Control(checks.check_descriptor, broken(**_without_defence_in_descriptor(directions=frozenset())), "directions is empty", registered=False),
    Control(checks.check_descriptor, broken(**_without_defence_in_descriptor(outbound=None)), "outbound capabilities missing", registered=False),
    Control(checks.check_descriptor, broken(**_without_defence_in_descriptor(content_modes=())), "content_modes is empty", registered=False),
    Control(checks.check_descriptor, DummyEchoProvider(), "descriptor.key is not a registered key", registered=False),
    Control(checks.check_unique_registration, DummyEchoProvider(), "is not registered", registered=False),
    Control(checks.check_unique_registration, DummyEchoProvider(), "different instance", registered_instance=DummyEchoProvider()),
    Control(checks.check_settings_roundtrip_and_strictness, broken(**_drop_unknown(public=True, creds=False)), "extra public_config key: expected ValueError"),
    Control(checks.check_settings_roundtrip_and_strictness, broken(**_drop_unknown(public=False, creds=True)), "extra credentials key: expected ValueError"),
    Control(checks.check_settings_roundtrip_and_strictness, broken(parse_settings=_credentials_leaking_parse), "credentials error leaks a secret value"),
    Control(checks.check_update_policy_invariants, broken(descriptor=dataclasses.replace(_BASE, outbound=_ROTATE)), "ROTATE_URL_ONLY provider has settings"),
    Control(
        checks.check_update_policy_invariants,
        broken(
            descriptor=dataclasses.replace(_BASE, outbound=_ROTATE), parse_settings=_lenient_empty_settings,
            example_destination=lambda self: DestinationExample("https://echo.example.com/x", {}, {}, None),
        ),
        "ROTATE_URL_ONLY public_config key: expected ValueError",
    ),
    Control(checks.check_destination_validation, broken(validate_destination=_validate_with(skip=("scheme",))), "reject http scheme"),
    Control(checks.check_destination_validation, broken(validate_destination=_validate_with(skip=("userinfo",))), "reject user info"),
    Control(checks.check_destination_validation, broken(validate_destination=_validate_with(skip=("port",))), "reject port 8443"),
    Control(checks.check_destination_validation, broken(validate_destination=_validate_with(skip=("fragment",))), "reject URL fragment"),
    Control(checks.check_destination_validation, broken(validate_destination=_validate_with(dns=_only_blocks("10."))), "reject host resolving to 127.0.0.1"),
    Control(checks.check_destination_validation, broken(validate_destination=_validate_with(dns=_block_where(lambda a: a == "127.0.0.1"))), "reject host resolving to 10.0.0.1"),
    Control(checks.check_destination_validation, broken(validate_destination=_validate_with(dns=_blocks_all_except("169.254."))), "reject host resolving to 169.254.169.254"),
    Control(checks.check_destination_validation, broken(validate_destination=_validate_with(dns=_blocks_all_except("100.64."))), "reject host resolving to 100.64.0.1"),
    Control(checks.check_destination_validation, broken(validate_destination=_validate_with(dns=_block_where(lambda a: ip_address(a).version == 4 and is_blocked_ip(a)))), "reject host resolving to ::1"),
    Control(checks.check_destination_validation, broken(validate_destination=_validate_with(dns=_first_only)), "reject mixed public/private DNS answers"),
    Control(checks.check_destination_validation, broken(validate_destination=_validate_with(dns=_block_where(is_blocked_ip), skip=("unresolved",))), "reject unresolvable host"),
    Control(checks.check_send_classification, broken(send=_never_sends), "send must POST exactly once"),
    Control(checks.check_send_classification, broken(**_remap(lambda e: _with(e, kind="retryable") if e.http_status == 400 else e)), "HTTP 400 must be permanent"),
    Control(checks.check_send_classification, broken(**_remap(lambda e: _with(e, retry_after=None) if e.http_status == 429 else e)), "HTTP 429 must carry Retry-After"),
    Control(checks.check_send_classification, broken(**_remap(lambda e: _with(e, kind="permanent") if e.http_status == 429 else e)), "HTTP 429 must be retryable"),
    Control(checks.check_send_classification, broken(**_remap(lambda e: _with(e, kind="retryable") if e.http_status == 503 else e)), "5xx without receiver deduplication"),
    Control(checks.check_send_classification, broken(**_remap(lambda e: _with(e, kind="permanent") if isinstance(e.__cause__, httpx.ReadTimeout) else e)), "read timeout without receiver deduplication"),
    Control(checks.check_send_classification, broken(**_remap(lambda e: _with(e, kind="unknown") if e.http_status == 503 and e.kind == "retryable" else e)), "5xx with receiver deduplication"),
    Control(checks.check_send_classification, broken(**_remap(lambda e: _with(e, kind="unknown") if isinstance(e.__cause__, httpx.ReadTimeout) and e.kind == "retryable" else e)), "timeout with receiver deduplication"),
    Control(checks.check_send_classification, broken(**_remap(lambda e: _with(e, kind="permanent") if isinstance(e.__cause__, httpx.ConnectTimeout) else e)), "ConnectTimeout (nothing was sent)"),
    Control(checks.check_send_classification, broken(**_remap(lambda e: _with(e, kind="unknown") if isinstance(e.__cause__, httpx.ConnectError) else e)), "ConnectError (nothing was sent)"),
    Control(checks.check_send_classification, broken(**_plain_send(follow_redirects=True)), "HTTP 302 redirect: expected DeliveryError"),
    Control(checks.check_send_classification, broken(**_remap(lambda e: _with(e, http_status=None) if e.http_status == 302 else e)), "HTTP 302 must be permanent"),
    Control(checks.check_send_classification, broken(**_leaky_send(in_error=True)), "DeliveryError leaks a secret value"),
    Control(checks.check_send_classification, broken(**_leaky_send(log=True)), "log output during send leaks a secret value"),
    Control(checks.check_secrets_not_in_repr, broken(**_secret_repr(lambda e: e.url)), "repr(provider) leaks"),
    Control(checks.check_secrets_not_in_repr, broken(**_secret_repr(lambda e: urlparse(e.url).path)), "repr(provider) leaks"),
    Control(checks.check_secrets_not_in_repr, broken(**_secret_repr(lambda e: urlparse(e.url).query)), "repr(provider) leaks"),
    Control(checks.check_secrets_not_in_repr, broken(**_secret_repr(lambda e: next(iter(e.credentials.values())))), "repr(provider) leaks"),
    Control(checks.check_secrets_not_in_repr, broken(validate_destination=_loud_validated), "repr(ValidatedDestination) leaks"),
    Control(checks.check_snapshot, broken(snapshot_public_config=lambda self, snapshot: {}), "snapshot_public_config does not round-trip"),
    Control(checks.check_snapshot, broken(build_snapshot=lambda self, d: {"provider_key": "other", "name": d.name, "content_mode": d.content_mode}), "snapshot provider_key differs"),
    Control(checks.check_snapshot_provider_key_not_overridable, broken(**_snapshot(override=True)), "public_config overrides snapshot provider_key"),
    Control(checks.check_send_is_ssrf_guarded, broken(send=_ssrf_leaks_low_level), "got SsrfBlockedError"),
    Control(checks.check_send_is_ssrf_guarded, broken(**_remap(lambda e: _with(e, kind="retryable") if _ssrf_reason(e) else e)), "must be permanent"),
    Control(checks.check_send_is_ssrf_guarded, broken(**_leaky_send(in_error=True)), "SSRF DeliveryError leaks a secret value"),
    Control(checks.check_send_is_ssrf_guarded, broken(**_leaky_send(log=True)), "log output during send leaks a secret value"),
    Control(checks.check_send_is_ssrf_guarded, broken(**_plain_send(all_errors_permanent=True)), "did not consult the pinned transport"),
]
INBOUND_CONTROLS = [
    Control(checks.check_inbound_protocol, _NoParse(), "does not satisfy InboundProvider", registered=False),
    Control(checks.check_inbound_protocol, _Lax(), "must derive from BaseInboundProvider", registered=False),
    Control(checks.check_parse_rejects_unverified, _Lax(), "parse(RawInboundRequest): expected TypeError", registered=False),
    Control(checks.check_parse_rejects_foreign_verified, _Lax(), "another provider", registered=False),
    Control(checks.check_verify_fails_closed, _Lax(), "verify(anonymous request): expected PermissionError", registered=False),
]


_NO_KIT = type("NoKit", (DummyEchoProvider,), {"descriptor": dataclasses.replace(_BASE, key="no_kit_provider")})()
_E = InboundErrorCode


def _unregistered(check, provider, match):
    return Control(check, provider, match, registered=False)


def _token(check, provider, match, **options):
    return Control(check, provider, match, kit=TokenDummyKit, **options)


_RA = checks.check_reply_classification
INBOUND_CONTROLS += [
    # descriptor and hooks
    _unregistered(checks.check_inbound_descriptor, d.wrapped(descriptor=dataclasses.replace(_BASE, inbound=None)), "inbound capabilities missing"),
    _unregistered(checks.check_inbound_descriptor, d.wrapped(descriptor=dataclasses.replace(_BASE, directions=frozenset())), "INBOUND missing from directions"),
    _unregistered(checks.check_inbound_descriptor, d.wrapped(descriptor=d.caps(max_reply_chars=0)), "max_reply_chars must be > 0"),
    _unregistered(checks.check_inbound_descriptor, d.wrapped(descriptor=d.caps(max_body_bytes=0)), "max_body_bytes must be > 0"),
    _unregistered(checks.check_inbound_descriptor, d.wrapped(descriptor=d.caps(reply_format="html")), "reply_format is not a ReplyFormat"),
    _unregistered(checks.check_inbound_descriptor, d.wrapped(descriptor=d.caps(typing_indicator="yes")), "typing_indicator must be a bool"),
    _unregistered(checks.check_inbound_descriptor, d.wrapped(descriptor=d.caps(typing_refresh_seconds=5.0)), "typing_refresh_seconds requires typing_indicator"),
    _unregistered(checks.check_inbound_descriptor, d.wrapped(descriptor=d.caps(mention_required_in_shared="yes")), "mention_required_in_shared must be a bool"),
    _unregistered(checks.check_inbound_descriptor, d.wrapped(descriptor=d.caps(credential_bound_fields=["prefix"])), "credential_bound_fields must be a tuple"),
    _unregistered(checks.check_inbound_descriptor, d.wrapped(descriptor=d.caps(credential_bound_fields=("nope",))), "credential_bound_fields names a field"),
    _unregistered(checks.check_inbound_descriptor, d.wrapped(_authenticate=d.async_authenticate), "_authenticate must be synchronous"),
    _unregistered(checks.check_inbound_descriptor, d.wrapped(_prepare_authentication=d.sync_hook), "_prepare_authentication must be async"),
    _unregistered(checks.check_inbound_descriptor, d.wrapped(_send_reply=d.sync_hook), "_send_reply must be async"),
    _unregistered(checks.check_inbound_descriptor, d.wrapped(_send_typing=d.sync_hook), "_send_typing must be async"),
    _unregistered(checks.check_inbound_descriptor, d.wrapped(test_connection=d.sync_hook), "test_connection must be async"),
    Control(checks.check_inbound_descriptor, d.broken(describe_config=d.no_credential_fields), "do not cover the example credentials"),
    Control(checks.check_inbound_descriptor, d.broken(describe_config=d.unprovided_required_credential), "a required credential is missing"),
    Control(checks.check_kit_available, _NO_KIT, "no InboundKit registered for provider 'no_kit_provider'", registered=False),
    # verify: fail closed
    _unregistered(checks.check_verify_fails_closed, d.wrapped(verify=d.plain_permission_error), "must raise InboundAuthError"),
    _unregistered(checks.check_verify_fails_closed, d.wrapped(verify=d.chatty_auth_error), "error message is not the fixed one"),
    _unregistered(checks.check_verify_fails_closed, d.wrapped(verify=d.chained_auth_error), "error must not chain the original error"),
    Control(checks.check_verify_fails_closed, d.broken(_authenticate=d.authenticate_any_header), "verify(kit request with wrong credentials): expected PermissionError, nothing"),
    Control(checks.check_verify_fails_closed, d.broken(_authenticate=d.authenticate_accepting_blank), "verify(kit request with blank credentials): expected PermissionError, nothing"),
    Control(checks.check_verify_fails_closed, d.broken(_authenticate=d.authenticate_accepting_prefix), "verify(request of channel A under the settings of channel B): expected PermissionError, nothing"),
    Control(checks.check_verify_fails_closed, d.broken(_authenticate=d.authenticate_logging_headers), "log output during verify leaks request or credential data"),
    Control(checks.check_verify_fails_closed, d.broken(_prepare_authentication=d.prepare_with_http), "verify made network requests before authenticating"),
    Control(checks.check_verify_fails_closed, d.broken(_prepare_authentication=d.prepare_with_dns), "real DNS lookup attempted during the check"),
    Control(checks.check_verify_fails_closed, d.broken(_prepare_authentication=d.prepare_resolving_a_host), "verify resolved a host before authenticating", kit=d.ResolvingKit),
    Control(checks.check_verify_fails_closed, d.broken(_prepare_authentication=d.prepare_unavailable), "not InboundUnavailableError"),
    # verify / parse of a valid request
    Control(checks.check_verify_accepts_kit_request, d.broken(_authenticate=d.authenticate_nothing), "verify rejected the kit's valid request"),
    _unregistered(checks.check_verify_accepts_kit_request, d.wrapped(verify=d.verify_wrong_scope), "carries a different scope than requested"),
    _unregistered(checks.check_verify_accepts_kit_request, d.wrapped(verify=d.verify_foreign_key), "VerifiedRequest carries another provider key"),
    _unregistered(checks.check_verify_accepts_kit_request, d.wrapped(parse=d.parse_returns_object), "parse did not return an InboundMessage"),
    _unregistered(checks.check_verify_accepts_kit_request, d.wrapped(parse=d.parse_other_provider_key), "InboundMessage carries another provider key"),
    Control(checks.check_verify_accepts_kit_request, d.broken(_parse_verified=d.parse_ignorable), "the kit's request must parse to a MESSAGE"),
    _unregistered(checks.check_verify_accepts_kit_request, d.wrapped(parse=d.parse_without_reply_ref), "a MESSAGE must carry a reply reference"),
    _unregistered(checks.check_verify_accepts_kit_request, d.wrapped(parse=d.parse_ref_of_other_scope), "reply reference is bound elsewhere"),
    Control(checks.check_verify_accepts_kit_request, d.broken(_authenticate=d.authenticate_logging_headers), "log output during verify and parse leaks request or message data"),
    Control(checks.check_verify_accepts_kit_request, d.broken(_parse_verified=d.parse_logging_text), "log output during verify and parse leaks request or message data"),
    # malformed bodies
    _unregistered(checks.check_malformed_body_handling, d.wrapped(parse=d.parse_fabricating_message), "was accepted as a MESSAGE"),
    _unregistered(checks.check_malformed_body_handling, d.wrapped(parse=d.parse_echoing_body), "parse error echoes the request body"),
    _unregistered(checks.check_malformed_body_handling, d.wrapped(parse=d.parse_raising_key_error), "parse raised KeyError, not ValueError"),
    _unregistered(checks.check_malformed_body_handling, d.wrapped(parse=d.parse_logging_body), "log output leaks the request body"),
    _unregistered(checks.check_malformed_body_handling, d.wrapped(parse=d.parse_loud_message), "repr(InboundMessage) leaks the request body"),
    _unregistered(checks.check_malformed_body_handling, d.wrapped(verify=d.verify_unexpected_error_on_garbage), "verify raised ValueError"),
    _unregistered(checks.check_malformed_body_handling, d.wrapped(verify=d.verify_chatty_on_garbage), "verify error message is not the fixed one"),
    # scope binding
    _unregistered(checks.check_scope_binding, d.wrapped(parse=d.parse_ignores_scope), "parse(VerifiedRequest of another scope): expected TypeError, nothing"),
    _unregistered(checks.check_scope_binding, d.wrapped(verify=d.verify_ignores_scope), "verify did not bind the scope it was given"),
    _unregistered(checks.check_scope_binding, d.wrapped(restore_reply_reference=d.restore_ignores_scope), "restore_reply_reference ignored the scope"),
    _unregistered(checks.check_scope_binding, d.wrapped(send_reply=d.reply_ignores_ref_scope), "send_reply(ReplyReference of another scope): expected TypeError, nothing"),
    _unregistered(checks.check_scope_binding, d.wrapped(send_typing=d.typing_ignores_ref_scope), "send_typing(ReplyReference of another scope): expected TypeError, nothing"),
    _unregistered(checks.check_scope_binding, d.wrapped(send_reply=d.reply_sending_then_rejecting), "a request was made before the scope mismatch was rejected"),
    _unregistered(checks.check_scope_binding, d.wrapped(send_reply=d.reply_aux_then_rejecting), "a request was made before the scope mismatch was rejected"),
    _unregistered(checks.check_scope_binding, d.wrapped(verify=d.verify_accepts_foreign_settings), "verify(settings of another provider): expected TypeError, nothing"),
    _unregistered(checks.check_scope_binding, d.wrapped(send_reply=d.reply_accepts_foreign_settings), "send_reply(settings of another provider): expected TypeError, nothing"),
    _unregistered(checks.check_scope_binding, d.wrapped(send_typing=d.typing_accepts_foreign_settings), "send_typing(settings of another provider): expected TypeError, nothing"),
    _unregistered(checks.check_scope_binding, d.wrapped(send_reply=d.reply_always_rejecting), "send_reply with a matching scope must be accepted"),
    # channel settings
    Control(checks.check_channel_settings_roundtrip_and_strictness, d.broken(parse_channel_settings=d.lenient_parse(True, False)), "extra public_config key: expected ValueError, nothing"),
    Control(checks.check_channel_settings_roundtrip_and_strictness, d.broken(parse_channel_settings=d.lenient_parse(False, True)), "extra credentials key: expected ValueError, nothing"),
    Control(checks.check_channel_settings_roundtrip_and_strictness, d.broken(parse_channel_settings=d.echoing_parse), "public_config error echoes the rejected input"),
    Control(checks.check_channel_settings_roundtrip_and_strictness, d.broken(parse_channel_settings=d.typed_echoing_parse), "typed credentials error echoes the rejected input"),
    Control(checks.check_channel_settings_roundtrip_and_strictness, d.broken(parse_channel_settings=d.secret_leaking_parse), "credentials validation error leaks a credential value"),
    Control(checks.check_channel_settings_roundtrip_and_strictness, d.broken(parse_channel_settings=d.none_credentials_default), "accepted missing credentials"),
    Control(checks.check_channel_settings_roundtrip_and_strictness, d.broken(parse_channel_settings=d.empty_credentials_default), "accepted empty credentials"),
    Control(checks.check_channel_settings_roundtrip_and_strictness, d.broken(parse_channel_settings=d.accepts_blank_parse), "accepted blank credentials"),
    Control(checks.check_channel_settings_roundtrip_and_strictness, d.broken(parse_channel_settings=d.repr_leaking_parse), "repr(settings) leaks a credential value"),
    Control(checks.check_channel_settings_roundtrip_and_strictness, d.broken(parse_channel_settings=d.str_leaking_parse), "str(settings) leaks a credential value"),
    Control(checks.check_channel_settings_roundtrip_and_strictness, d.broken(example_channel=d.loud_example), "repr(example) leaks a credential value"),
    Control(checks.check_channel_settings_roundtrip_and_strictness, d.broken(parse_channel_settings=d.logging_parse), "log output leaks a credential value"),
    Control(checks.check_channel_settings_roundtrip_and_strictness, d.broken(parse_channel_settings=d.lossy_credentials_parse), "credentials_json does not round-trip"),
    Control(checks.check_channel_settings_roundtrip_and_strictness, d.broken(parse_channel_settings=d.drifting_public_parse), "settings do not round-trip"),
    Control(checks.check_channel_settings_roundtrip_and_strictness, d.broken(parse_channel_settings=d.public_leaking_parse), "public_config_json leaks a credential value"),
    Control(checks.check_channel_settings_roundtrip_and_strictness, d.broken(describe_config=d.schema_leaking_config), "describe_config schema leaks a credential value"),
    Control(checks.check_channel_settings_roundtrip_and_strictness, d.broken(parse_channel_settings=d.fingerprint_leaking_parse), "fingerprint leaks a credential value"),
    # reply classification
    Control(_RA, d.broken(**d.remap_reply(d.only(lambda r: r.status is ReplyStatus.ACCEPTED, status=ReplyStatus.FAILED, error_code=_E.PROVIDER_REJECTED))), "an accepted reply must be ACCEPTED"),
    Control(_RA, d.broken(**d.remap_reply(d.only(lambda r: r.status is ReplyStatus.ACCEPTED, error_code=_E.PROVIDER_REJECTED))), "an accepted reply must not carry an error code"),
    Control(_RA, d.broken(**d.remap_reply(d.only(d.http_is(400), status=ReplyStatus.RETRYABLE))), "a rejected reply must be FAILED"),
    Control(_RA, d.broken(**d.remap_reply(d.only(d.http_is(400), error_code=None))), "a rejected reply must carry an error code"),
    Control(_RA, d.broken(**d.remap_reply(d.only(d.http_is(401), error_code=_E.PROVIDER_REJECTED))), "a reply refused for credentials must carry CREDENTIALS_REJECTED"),
    Control(_RA, d.broken(**d.remap_reply(d.only(d.http_is(403), error_code=_E.PROVIDER_REJECTED))), "a reply refused for credentials must carry CREDENTIALS_REJECTED"),
    Control(_RA, d.broken(**d.remap_reply(d.only(d.http_is(404), status=ReplyStatus.RETRYABLE))), "a reply to an unknown conversation must be FAILED"),
    Control(_RA, d.broken(**d.remap_reply(d.only(d.http_is(503), status=ReplyStatus.FAILED))), "a reply while the provider is unavailable must be RETRYABLE"),
    Control(_RA, d.broken(**d.remap_reply(d.only(d.http_is(500), status=ReplyStatus.FAILED))), "a reply while the provider is unavailable must be RETRYABLE"),
    Control(_RA, d.broken(**d.remap_reply(d.only(d.http_is(502), status=ReplyStatus.UNKNOWN))), "a reply while the provider is unavailable must be RETRYABLE"),
    Control(_RA, d.broken(**d.remap_reply(d.only(d.http_is(429), retry_after=None))), "a rate-limited reply must carry Retry-After"),
    Control(_RA, d.broken(**d.remap_reply(d.only(d.http_is(429), status=ReplyStatus.FAILED))), "a rate-limited reply must be RETRYABLE"),
    Control(_RA, d.broken(**d.unclamped_retry_after()), "produced an out-of-range retry_after"),
    Control(_RA, d.broken(**d.out_of_range_retry_after()), "a rate-limited reply produced an out-of-range retry_after", kit=d.NoRetryAfterKit),
    Control(_RA, d.broken(**d.remap_reply(d.only(d.code_is(_E.TIMEOUT_AFTER_SEND), status=ReplyStatus.RETRYABLE))), "read timeout must be UNKNOWN"),
    Control(_RA, d.broken(**d.remap_reply(d.only(d.code_is(_E.TIMEOUT_AFTER_SEND), error_code=_E.NETWORK_ERROR))), "read timeout must carry TIMEOUT_AFTER_SEND"),
    Control(_RA, d.broken(**d.remap_reply(d.only(d.code_is(_E.NETWORK_ERROR), status=ReplyStatus.UNKNOWN))), "ConnectError (nothing was sent) must be RETRYABLE"),
    Control(_RA, d.broken(**d.remap_reply(d.only(d.http_is(302), status=ReplyStatus.RETRYABLE))), "an HTTP 302 reply must be FAILED"),
    Control(_RA, d.broken(_send_reply=d.reply_following_redirects), "send_reply followed a redirect"),
    Control(_RA, d.broken(_send_reply=d.reply_twice), "send_reply must make exactly one request on success"),
    Control(_RA, d.broken(_post_reply=d.post_to_other_path), "the request send_reply made is not the kit's reply request"),
    Control(_RA, d.broken(_send_reply=d.reply_logging_token), "log output during send_reply leaks a credential value"),
    Control(_RA, d.broken(_send_reply=d.reply_logging_text), "log output leaks the reply text"),
    Control(_RA, d.broken(_post_reply=d.post_logging_error_body), "log output leaks the provider error body"),
    _token(_RA, d.broken_token(_send_reply=d.token_rejection_as_provider_rejected), "a reply whose auxiliary credentials are rejected must carry CREDENTIALS_REJECTED"),
    _token(_RA, d.broken_token(_post_reply=d.post_logging_issued_token), "log output during send_reply leaks a credential value"),
    # reply reference storage
    Control(checks.check_reply_reference_storage, d.broken(_validate_reply_data=d.validate_nothing), "restore of empty data: expected ValueError, nothing"),
    Control(checks.check_reply_reference_storage, d.broken(_validate_reply_data=d.validate_accepts_extra_keys), "restore of extra key: expected ValueError, nothing"),
    Control(checks.check_reply_reference_storage, d.broken(_validate_reply_data=d.validate_without_length_limit), "restore of oversized value: expected ValueError, nothing"),
    Control(checks.check_reply_reference_storage, d.broken(_validate_reply_data=d.validate_echoing), "reply data error echoes the rejected input"),
    Control(
        checks.check_reply_reference_storage,
        d.broken(_parse_verified=d.two_keys_parse, _validate_reply_data=d.two_keys_validate), "restore of missing key service: expected ValueError, nothing",
    ),
    _unregistered(checks.check_reply_reference_storage, d.wrapped(parse=d.parse_non_json_reference), "to_storage is not str -> str"),
    _unregistered(checks.check_reply_reference_storage, d.wrapped(restore_reply_reference=d.restore_other_data), "restored reference differs from the stored one"),
    _unregistered(checks.check_reply_reference_storage, d.wrapped(restore_reply_reference=d.restore_ignores_scope), "restored reference is bound elsewhere"),
    _unregistered(checks.check_reply_reference_storage, d.wrapped(parse=d.parse_loud_message), "repr(InboundMessage) leaks reply or message data"),
    Control(checks.check_tampered_reply_data_is_not_followed, d.broken(_post_reply=d.post_to_reply_data), "send_reply contacted a host taken from tampered reply data"),
    Control(checks.check_tampered_reply_data_is_not_followed, d.broken(_post_reply=d.post_plain_http), "send_reply used plain HTTP or a non-standard port"),
    # capabilities
    _unregistered(checks.check_capabilities_match_behaviour, d.wrapped(send_reply=d.reply_truncating), "a reply over max_reply_chars must be FAILED with REPLY_TOO_LONG"),
    _unregistered(checks.check_capabilities_match_behaviour, d.wrapped(send_reply=d.reply_sending_then_too_long), "a reply over max_reply_chars reached the network"),
    _unregistered(checks.check_capabilities_match_behaviour, d.wrapped(send_reply=d.reply_rejecting_exact_limit), "exactly max_reply_chars must be accepted"),
    _unregistered(checks.check_capabilities_match_behaviour, d.wrapped(send_typing=d.typing_that_sends), "typing_indicator=False but send_typing made a request"),
    _unregistered(checks.check_capabilities_match_behaviour, d.wrapped(send_typing=d.typing_pretending), "typing_indicator=False: send_typing must be FAILED with UNSUPPORTED"),
    Control(checks.check_capabilities_match_behaviour, d.broken_typing(_send_typing=d.typing_failing), "typing_indicator=True: send_typing must be ACCEPTED on 2xx"),
    Control(checks.check_capabilities_match_behaviour, d.broken_typing(_send_typing=d.typing_twice), "send_typing must make exactly one request"),
    Control(checks.check_capabilities_match_behaviour, d.broken_typing(_send_typing=d.typing_ignoring_status), "send_typing on an unavailable provider must be RETRYABLE or FAILED"),
    # test_connection
    Control(checks.check_test_connection_returns_typed_result, d.broken(test_connection=d.connection_raising), "test_connection raised RuntimeError"),
    Control(checks.check_test_connection_returns_typed_result, d.broken(test_connection=d.connection_untyped), "must return a ConnectionTestResult"),
    Control(checks.check_test_connection_returns_typed_result, d.broken(test_connection=d.connection_bad_status), "status must be a ConnectionTestStatus"),
    Control(checks.check_test_connection_returns_typed_result, d.broken(test_connection=d.connection_ok_regardless), "test_connection reported OK on rejected credentials"),
    Control(checks.check_test_connection_returns_typed_result, d.broken(test_connection=d.connection_ok_on_server_error), "test_connection reported OK on an unavailable provider"),
    Control(checks.check_test_connection_returns_typed_result, d.broken(test_connection=d.connection_ok_unless_http_error), "reported OK although every request failed to connect"),
    Control(checks.check_test_connection_returns_typed_result, d.broken(test_connection=d.connection_logging_token), "test_connection leaks a credential value"),
    Control(checks.check_test_connection_returns_typed_result, d.broken(test_connection=d.connection_logging_error_body), "test_connection leaks the provider error body"),
    _token(checks.check_test_connection_returns_typed_result, d.broken_token(test_connection=d.token_connection_rejection_as_network_error), "must report INVALID_CREDENTIALS"),
]


def _env(monkeypatch: pytest.MonkeyPatch, control: Control):
    if not control.registered:
        return make_env(monkeypatch)
    return make_env(monkeypatch, control.registered_instance or control.provider)


def test_every_check_has_a_negative_control():
    covered = {c.check.__name__ for c in OUTBOUND_CONTROLS + INBOUND_CONTROLS}
    assert covered == {check.__name__ for group in DIRECTION_CHECKS.values() for check in group}


@pytest.mark.asyncio
@pytest.mark.parametrize("control", OUTBOUND_CONTROLS + INBOUND_CONTROLS, ids=lambda c: c.id)
async def test_check_rejects_broken_provider(control: Control, monkeypatch):
    if control.kit is not None:
        monkeypatch.setitem(KITS, "dummy_echo", control.kit)
    with pytest.raises(AssertionError, match=re.escape(control.match)):
        await run_check(control.check, control.provider, _env(monkeypatch, control))


@pytest.mark.asyncio
@pytest.mark.parametrize("provider", [_AcceptsBlankSettings(), _AcceptsEmptyHeader()], ids=lambda p: type(p).__name__)
async def test_unconfigured_secret_check_rejects_provider_that_accepts_empty_credentials(provider, monkeypatch):
    with pytest.raises(AssertionError, match="unconfigured"):
        await check_unconfigured_secret_fails_closed(provider, make_env(monkeypatch, provider))


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "check", [c for group in DIRECTION_CHECKS.values() for c in group], ids=lambda c: c.__name__,
)
async def test_healthy_twin_passes(check, monkeypatch):
    """Guards the controls themselves: the unbroken base class passes every check."""
    healthy = DummyEchoProvider()
    await run_check(check, healthy, make_env(monkeypatch, healthy))
