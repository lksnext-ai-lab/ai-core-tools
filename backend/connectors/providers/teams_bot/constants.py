"""Fixed values of the Teams bot provider (issuers, key sources, tolerances).

Sources (confirmed in step_006; none of these values comes from configuration):
  [BF-AUTH]    https://learn.microsoft.com/en-us/azure/bot-service/rest-api/bot-framework-rest-connector-authentication?view=azure-bot-service-4.0
  [ENTRA-AT]   https://learn.microsoft.com/en-us/entra/identity-platform/access-tokens
  [ENTRA-OIDC] https://learn.microsoft.com/en-us/entra/identity-platform/v2-protocols-oidc
  [AGENTS-JS]  https://raw.githubusercontent.com/microsoft/Agents-for-js/main/packages/agents-hosting/src/auth/jwt-middleware.ts
               and .../auth/settings.ts (reference implementation that [BF-AUTH] points to)
"""

# Bot Connector tokens: ``iss`` claim [BF-AUTH].
BOT_FRAMEWORK_ISSUER = "https://api.botframework.com"

# Static OpenID metadata of the Bot Framework (no hyphen in "openidconfiguration") [BF-AUTH].
BOT_FRAMEWORK_OPENID_METADATA_URL = (
    "https://login.botframework.com/v1/.well-known/openidconfiguration"
)

# Host of the metadata's ``jwks_uri`` (and of the metadata itself) [BF-AUTH]. One host per key source (AC-48).
BOT_FRAMEWORK_JWKS_HOSTS = frozenset({"login.botframework.com"})

# Issuers of single-tenant bots: v1 (sts.windows.net) and v2.0 tokens ([AGENTS-JS] settings.ts getDefaultIssuers).
# ``{tenant}`` is always the configured ``bot_tenant_id``, never a claim from the token.
ENTRA_ISSUER_V1_TEMPLATE = "https://sts.windows.net/{tenant}/"
ENTRA_ISSUER_V2_TEMPLATE = "https://login.microsoftonline.com/{tenant}/v2.0"
ENTRA_ISSUER_TEMPLATES = (ENTRA_ISSUER_V1_TEMPLATE, ENTRA_ISSUER_V2_TEMPLATE)

# One key source for both Entra issuers: the v2.0 keys endpoint [ENTRA-AT][ENTRA-OIDC][AGENTS-JS buildJwksUri].
ENTRA_JWKS_URL_TEMPLATE = (
    "https://login.microsoftonline.com/{tenant}/discovery/v2.0/keys"
)
ENTRA_JWKS_HOSTS = frozenset({"login.microsoftonline.com"})

CHANNEL_ID = "msteams"

# Bot Framework keys must carry the channel as endorsement; Entra keys carry none [BF-AUTH].
REQUIRED_ENDORSEMENT = CHANNEL_ID

# Token claim that carries the Bot Connector service URL. Lowercase in Bot Framework tokens:
# botbuilder-js authenticationConstants.ts ``ServiceUrlClaim = 'serviceurl'`` ("as used in Microsoft Bot Framework
# v3.1 auth"): https://raw.githubusercontent.com/microsoft/botbuilder-js/main/libraries/botframework-connector/src/auth/authenticationConstants.ts
# ([BF-AUTH] calls it ``serviceUrl``; the camelCase spelling is accepted as a fallback).
SERVICE_URL_CLAIM = "serviceurl"

# Clock tolerance of 5 minutes [BF-AUTH][AGENTS-JS clockTolerance: 300].
CLOCK_SKEW_SECONDS = 300

# Upper bound of the raw bearer token (defensive, not from MS Learn).
MAX_TOKEN_BYTES = 16384

# Hosts where Teams Bot Connector service URLs may live (public cloud); anything else is refused before any request.
SERVICE_URL_ALLOWED_HOSTS = frozenset({"smba.trafficmanager.net"})

# Outbound token request: POST {authority}/oauth2/v2.0/token with this scope [BF-AUTH].
TOKEN_SCOPE = "https://api.botframework.com/.default"
# Authority: tenant is "botframework.com" for multi-tenant bots, ``bot_tenant_id`` for single-tenant ones [BF-AUTH].
TOKEN_AUTHORITY_TEMPLATE = "https://login.microsoftonline.com/{tenant}"

# Token cache bounds: entries (and per-key locks) are capped, the oldest is evicted first.
TOKEN_CACHE_MAX_ENTRIES = 1024
# A cached token is refreshed this many seconds before it expires (capped at half of its lifetime).
TOKEN_REFRESH_MARGIN_S = 300.0
# Upper bound of the lifetime honoured for a token and of the token itself (defensive).
TOKEN_MAX_LIFETIME_S = 86_400
TOKEN_MAX_LENGTH = 16_384
# Entra token responses are small; anything larger is refused without parsing.
TOKEN_MAX_RESPONSE_BYTES = 65_536
TOKEN_REQUEST_TIMEOUT_S = 10.0

# Bot Connector request timeout.
CONNECTOR_TIMEOUT_S = 20.0

# Failed token requests are remembered this long per (channel, credentials) so callers fail fast (no retry storm).
TOKEN_FAILURE_COOLDOWN_S = 5.0

# Longest serviceUrl accepted (activity parsing and outbound check).
MAX_SERVICE_URL_LENGTH = 512

# Overall deadline of the serviceUrl DNS lookup.
SERVICE_URL_DNS_TIMEOUT_S = 5.0

# Global budget of Entra key downloads (all tenants together): evicting a tenant's cache must not buy it a fresh
# refresh throttle, so rotating over many tenants cannot make the backend download keys without bound.
ENTRA_KEY_DOWNLOADS_PER_MINUTE = 30
# Share of that budget reserved for caches that already hold keys (refreshes of known tenants); caches that never
# succeeded share the rest and cannot touch the reserve, so unknown tenants cannot starve known ones.
ENTRA_KEY_DOWNLOADS_RESERVED = 10
# Longest wait between attempts of an Entra cache that never obtained keys (consecutive failures double the delay).
ENTRA_COLD_BACKOFF_CAP_S = 900.0
