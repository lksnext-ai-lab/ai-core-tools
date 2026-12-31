# Authentication Guide

> Part of [Mattin AI Documentation](../README.md)

## Overview

Mattin AI supports two authentication modes, controlled by the `AICT_LOGIN` environment variable:

| Mode | Value | Use case |
|------|-------|----------|
| **OIDC** | `OIDC` | External identity provider (IdP): Microsoft Entra ID, or any OpenID Connect provider such as Keycloak. Default. |
| **LOCAL** | `LOCAL` | Self-hosted deployments with admin-provisioned email + password accounts. |

> **FAKE mode is retired.** The `dev-login` endpoint no longer exists and returns 404 in OIDC and LOCAL modes. Setting `AICT_LOGIN=FAKE` raises a `RuntimeError` at startup. Existing deployments must migrate to LOCAL or OIDC.

Authentication is split into two independent surfaces:

- **Session auth** (`/internal`): Used by the frontend. In OIDC mode the browser sends the IdP's ID token as a bearer token. In LOCAL mode it uses cookies.
- **API key auth** (`/public/v1`, `/mcp/v1`): `X-API-KEY` header. Completely unaffected by which session-auth mode is active.

---

## OIDC Mode

**OpenID Connect** login with one identity provider per deployment. The browser does the sign-in. The backend only validates the token it receives. No client secret is used for login.

| Provider | Configured with | Support |
|----------|-----------------|---------|
| Microsoft Entra ID | `ENTRA_TENANT_ID`, `ENTRA_CLIENT_ID` | Target provider |
| Keycloak | `OIDC_ISSUER`, `OIDC_CLIENT_ID` | Target provider |
| Other OIDC providers | `OIDC_ISSUER`, `OIDC_CLIENT_ID` | Expected to work, not tested |

> **Verification status**: the backend validation is covered by automated tests with a simulated IdP, and in CI also with Keycloak and an Entra emulator. Login, session renewal and logout were also checked in a browser with both (local lab in `docker/utilities/oidc-lab/`). They have not yet been verified against a real Entra tenant.

Configure **either** `OIDC_ISSUER` **or** `ENTRA_TENANT_ID`. With both, the backend does not start.

### Login flow

```
1. The user presses the sign-in button
2. The browser sends the user to the IdP (authorization code flow with PKCE)
3. The IdP redirects back to <origin>/auth/success with a code
4. The browser exchanges the code for tokens at the IdP
5. The browser calls /internal with the ID token: Authorization: Bearer <id_token>
6. The backend checks the signature and claims of the token
7. The user is matched by email, and created on first login
```

**Libraries used**: `oidc-client-ts` in the browser. Authlib, `joserfc` and `httpx2` in the backend (`backend/utils/oidc/`). The `AuthContext` and FastAPI helpers come from `lks-idprovider-fastapi`.

### HTTPS is required

OIDC login works only over `https://`, or on `http://localhost` for development. Browsers do not offer the cryptography that PKCE needs on plain HTTP, so login fails on `http://<server-ip>/` before it reaches the IdP. To add a certificate, see [Paso a HTTPS](../../docker/README.md#paso-a-https).

### What the identity provider needs

- A discovery document with `issuer`, `jwks_uri`, `authorization_endpoint` and `token_endpoint`. It must answer 200 directly, without a redirect.
- Authorization code flow with PKCE for a public browser client.
- CORS allowed on the token endpoint for the Mattin AI origin.
- ID tokens signed with RS, PS or ES algorithms, with `iss`, `aud`, `sub`, `exp`, `iat` and `email`.
- For a generic provider, `email_verified: true` in the ID token. The userinfo endpoint is not read.
- A new ID token when the session is renewed. Otherwise the session ends when the first one expires.

### Setup: Microsoft Entra ID

1. In the Azure portal, open **Microsoft Entra ID → App registrations → New registration**.
2. Under **Authentication**, add the **Single-page application** platform with these redirect URIs:
   - `<origin>/auth/success`
   - `<origin>/silent-renew.html`
   - `<origin>` (where the user returns after logout)
3. Copy the **Directory (tenant) ID** and the **Application (client) ID**.

`<origin>` is the address users type, for example `https://mattin.example.com`.

Backend:

```bash
AICT_LOGIN=OIDC
ENTRA_TENANT_ID=00000000-0000-0000-0000-000000000000   # the GUID, not a domain name
ENTRA_CLIENT_ID=your-client-id
```

Frontend (`frontend/.env`, or `docker/.env` in Docker):

```bash
VITE_OIDC_ENABLED=true
VITE_OIDC_PROVIDER=entra                               # default
VITE_OIDC_AUTHORITY=https://login.microsoftonline.com/{tenant-id}/v2.0
VITE_OIDC_CLIENT_ID=your-client-id
```

Existing Entra deployments keep their settings. See the [CHANGELOG](../../CHANGELOG.md) for the few cases that change.

With the Entra settings, the backend:

- Accepts both issuers of the tenant: `https://login.microsoftonline.com/<tenant>/v2.0` and `https://sts.windows.net/<tenant>/`.
- Takes the email from `email`, then `upn`, then `unique_name`. It does not require `email_verified`.
- Allows 300 s of clock difference (`ENTRA_LEEWAY`).

`ENTRA_CLIENT_SECRET` is not used for login. Other features may use it, so do not delete it only because of this.

### Setup: Keycloak

Create a client in your realm:

| Keycloak setting | Value |
|------------------|-------|
| Client type | OpenID Connect |
| Client ID | for example `mattin-web` |
| Client authentication | Off (public client) |
| Standard flow | On |
| Direct access grants | **Off** |
| PKCE method | `S256` |
| Valid redirect URIs | `<origin>/auth/success`, `<origin>/silent-renew.html` |
| Valid post logout redirect URIs | `<origin>` |
| Web origins | `<origin>` |

Then check that users have an email and that it is marked as verified. The `email` client scope must be assigned to the client, so that the ID token carries `email` and `email_verified`.

Backend:

```bash
AICT_LOGIN=OIDC
OIDC_ISSUER=https://idp.example.com/realms/mattin      # exactly as Keycloak publishes it
OIDC_CLIENT_ID=mattin-web
```

Frontend outside Docker (`frontend/.env`):

```bash
VITE_OIDC_ENABLED=true
VITE_OIDC_PROVIDER=generic                             # required: the default is entra
VITE_OIDC_PROVIDER_NAME=Keycloak                       # optional, shown on the button
VITE_OIDC_AUTHORITY=https://idp.example.com/realms/mattin
VITE_OIDC_CLIENT_ID=mattin-web
```

In Docker, set `VITE_OIDC_ENABLED=true` in `docker/.env`. When `OIDC_ISSUER` is set, `VITE_OIDC_PROVIDER`, `VITE_OIDC_AUTHORITY` and `VITE_OIDC_CLIENT_ID` follow the `OIDC_*` settings unless you set them.

All variables and defaults: [Environment Variables](../reference/environment-variables.md#oidc-login-backend).

### Keycloak in front of several identity providers

Mattin AI accepts one login IdP. To use several (for example, two company directories), put Keycloak in front of them. Mattin AI then sees only Keycloak. Keycloak becomes responsible for:

- Linking the accounts of one person from different providers.
- Deciding when an email is verified. Trust an external provider's email only if that provider controls it.

Mattin AI matches users by email, so a wrong decision here gives access to another person's account.

### Moving from Entra to another IdP

Change the backend and the browser settings together:

1. Set `OIDC_ISSUER` and `OIDC_CLIENT_ID`. Remove `ENTRA_TENANT_ID`, and `OIDC_DISCOVERY_URL` if it points to Entra.
2. Remove `VITE_OIDC_AUTHORITY`, `VITE_OIDC_CLIENT_ID`, `VITE_OIDC_PROVIDER` and `VITE_OIDC_AUDIENCE`. In Compose the first three then follow `OIDC_*`. In other deployments, set them to the new IdP's values, with `VITE_OIDC_PROVIDER=generic`.
3. Restart the backend and the frontend.

If the old `VITE_OIDC_*` values stay, users sign in at Entra and the backend refuses every token.

Users keep their account only if the new IdP sends **exactly the same email**, including letter case. Otherwise a new, empty account is created. Compare the emails before you switch. No database migration is involved.

### Who a user is

- Users are matched by exact email. If the email changes in the IdP, Mattin AI treats the person as a new user.
- If the IdP gives a former user's email to another person, that person gets the old account.
- To remove somebody for good, remove or block them in the IdP. A user deleted only in Mattin AI is created again at the next login.
- `AICT_OMNIADMINS` is matched against the email the IdP sends. Replace the example address `admin@example.com`. The backend logs a warning while it is listed.

### Unverified email (generic providers)

The backend refuses a token unless `email_verified` is the boolean `true`. A missing value, `false` and the string `"true"` are all refused. It answers 403 with `error_code: "EMAIL_NOT_VERIFIED"`, before any user is read, created or changed.

The user sees that the email is not verified in the identity provider. The login page then offers **Use another account**, which asks the IdP to request credentials again (`prompt=login`). Keycloak first asks for the password of the same user; the restart link next to the user name goes back to the empty form.

`OIDC_REQUIRE_VERIFIED_EMAIL=false` turns the check off, for IdPs that do not send the claim. It is safe **only if users cannot change their own email in the IdP**. Otherwise a user can type another person's email and take their account. The backend logs a warning at every startup.

### Session and logout

- The browser renews the session 60 s before it expires. For tokens that live less than two minutes, it renews at half their lifetime.
- `entra` adds the `offline_access` scope. `generic` sends `VITE_OIDC_SCOPE` as written.
- Logout clears the local session and ends the session at the IdP.
- **Known limit**: if the IdP publishes no `end_session_endpoint`, only the local session is cleared. The IdP keeps its own session, so the next sign-in may not ask for credentials.

### Signing keys and IdP outages

The backend starts even if the IdP is unreachable, and recovers without a restart.

| Situation | Behaviour |
|-----------|-----------|
| Normal operation | Keys are read at startup and refreshed every hour. Tokens with a known key need no network call. |
| A refresh fails | Retried every 30 s. The previous keys stay valid. |
| No contact for 24 hours | The keys expire. Requests get 503. |
| Unknown key ID (for example, after a key rotation) | The keys are refreshed, at most once every 60 s per backend process. |
| Unknown key while that limit applies | A token issued after the last key load gets 503 (retry) instead of 401, for up to a minute. |
| IdP never answers | Each request to the IdP is cut off after 5 s. |

**Known limit**: if the IdP replaces a key but keeps its ID, and no refresh is possible at that moment, the token gets 401, not 503.

---

## LOCAL Mode

**Admin-provisioned email + password** authentication for self-hosted deployments.

Self-registration is disabled. An administrator creates each user account, and the user receives a one-time set-password link to activate their account.

### How it works

Sessions are transported as **httpOnly cookies** — no token is ever stored in `localStorage` or returned in the response body. Three cookies are set at login:

| Cookie | httpOnly | Path | Purpose |
|--------|----------|------|---------|
| `access_token` | Yes | `/` | Signed JWT (HS256, 15-minute TTL by default) |
| `refresh_token` | Yes | `/internal/auth` | Opaque rotation token (14-day TTL by default) |
| `csrf_token` | No | `/` | CSRF double-submit value (JS-readable) |

Mutating requests to `/internal` must include the `X-CSRF-Token` header whose value is read from the `csrf_token` cookie. The paths `/auth/login` and `/auth/set-password` are exempt (called before a session cookie exists; protected by body credentials/token instead). Bearer and `X-API-KEY` requests are also a no-op for CSRF. The `Secure` flag is enabled by default; set `AUTH_COOKIE_SECURE=false` only for plain-HTTP local development.

Refresh tokens rotate on every use. Presenting an already-rotated token is treated as reuse and revokes the entire token family, forcing re-authentication.

### Required environment variable

```bash
AICT_LOGIN=LOCAL
SECRET_KEY=<random 64-char hex string>   # REQUIRED — no default
```

`SECRET_KEY` must be present, at least 32 characters, and not a known placeholder. The app fails fast at startup if the check fails. **Rotating `SECRET_KEY` invalidates all active sessions** because it is used to sign both JWT access tokens and set-password tokens.

Generate a safe key:

```bash
python -c "import secrets; print(secrets.token_hex(32))"
```

### Optional tuning variables

| Variable | Default | Description |
|----------|---------|-------------|
| `AUTH_COOKIE_SECURE` | `true` | Set `false` for plain-HTTP local dev only — never in production |
| `LOCAL_ACCESS_TTL_MINUTES` | `15` | Access token lifetime in minutes |
| `LOCAL_REFRESH_TTL_DAYS` | `14` | Refresh token lifetime in days |
| `LOCAL_LOCKOUT_THRESHOLD` | `5` | Failed attempts before account lockout |
| `LOCAL_LOCKOUT_BASE_SECONDS` | `60` | Base lockout duration in seconds (exponential backoff) |
| `LOCAL_TOKEN_LEEWAY_SECONDS` | `30` | Clock-skew tolerance for JWT validation |
| `LOCAL_SET_PASSWORD_TOKEN_MAX_AGE_HOURS` | `48` | Set-password link validity window |

### Lockout behaviour

After `LOCAL_LOCKOUT_THRESHOLD` consecutive failed login attempts the account is locked with exponential backoff:

```
locked_until = now + base * 2^(failed_attempts - threshold)

Examples (threshold=5, base=60 s):
  5th failure:  60 s
  6th failure: 120 s
  7th failure: 240 s
 10th failure: 1920 s (~32 min)
```

Omniadmins (set via `AICT_OMNIADMINS`) are exempt from lockout to prevent self-lockout of a sole administrator.

### SMTP configuration (optional)

When both `SMTP_HOST` and `SMTP_FROM` are set, the app delivers set-password links by email. When either is absent the `NoopEmailSender` is used — it logs only the recipient address and subject (never the token or link value), and the token is returned only in the admin API response body.

| Variable | Default | Description |
|----------|---------|-------------|
| `SMTP_HOST` | — | SMTP relay hostname. Required to enable email delivery. |
| `SMTP_PORT` | `587` | SMTP port |
| `SMTP_USER` | — | SMTP authentication username (optional) |
| `SMTP_PASSWORD` | — | SMTP authentication password. Never logged. |
| `SMTP_TLS` | `true` | Enable STARTTLS |
| `SMTP_FROM` | — | Sender address (e.g. `no-reply@example.com`). Required to enable email delivery. |
| `SMTP_TIMEOUT_SECONDS` | `10` | Per-connection timeout |

SMTP is entirely optional. Self-hosted deployments without an SMTP relay work normally — the administrator copies the token from the API response and forwards it to the user manually. If the token is lost, re-issue it via `POST /internal/admin/users/{id}/reset-link`.

### Admin provisioning workflow

Requires `OMNIADMIN` (set via `AICT_OMNIADMINS` env var) or the `admin` platform role. The app-scoped collaborator role (`ADMINISTRATOR`) does not grant access to these endpoints.

1. **Create user** — `POST /internal/admin/users/local`. The response body contains `user_id`, `email`, `name`, a one-time `set_password_token`, and its `expires_at`. The token is **not** logged or emailed at this step — the admin must forward it to the user manually (or build the set-password URL: `<frontend>/set-password?token=<token>`).
2. **User sets password** — the user POSTs to `/internal/auth/set-password` with the token and chosen password. The token is single-use and expires after `LOCAL_SET_PASSWORD_TOKEN_MAX_AGE_HOURS` (default 48 hours).
3. **User logs in** — `POST /internal/auth/login` with `{"email": "...", "password": "..."}`. Cookies are set on success.

**Re-issuing a token** (existing user only): `POST /internal/admin/users/{user_id}/reset-link`. If SMTP is configured the link is emailed; otherwise the token is returned in the response body for manual forwarding.

**Emergency password reset** (admin direct): `POST /internal/admin/users/{user_id}/set-password` with `{"new_password": "..."}`. Resets lockout state and revokes all active sessions.

### Omniadmin recovery

If the omniadmin account has no credential or needs a password reset, use the seed utility:

```bash
# Inside a running Docker deployment
docker compose exec -T backend \
  python -m utils.seed_dev_users --yes \
  --users "admin@acme.com:Admin:NewPass123!"
```

The utility refuses to run unless `AICT_LOGIN=LOCAL` (use `--force` to override). It is idempotent — existing users are updated in-place.

### Frontend configuration (LOCAL mode)

```bash
VITE_OIDC_ENABLED=false
```

No OIDC variables are needed. The login page collects email and password and POSTs to `/internal/auth/login`.

---

## API Key Auth

**Token-based authentication** for public API endpoints (`/public/v1`) and MCP endpoints (`/mcp/v1`). Completely independent of the session-auth mode — works identically regardless of whether `AICT_LOGIN` is `OIDC` or `LOCAL`.

### Generation

API keys are created by app owners via the internal API:

```http
POST /internal/api_keys?app_id=1
Cookie: ...
Content-Type: application/json

{
  "name": "Production API Key",
  "rate_limit": 100
}

Response:
{
  "key": "mattin_ABC123XYZ...",
  "key_id": 5,
  "name": "Production API Key",
  "rate_limit": 100,
  "create_date": "2024-01-15T10:30:00Z"
}
```

The raw key is **shown once at creation only**. Save it immediately.

### Usage

```http
GET /public/v1/agents?app_id=1
X-API-Key: mattin_ABC123XYZ...
```

### Revocation

```http
DELETE /internal/api_keys/5?app_id=1
Cookie: ...
```

---

## Frontend Auth

### AuthContext

```typescript
import { useAuth } from '../auth/AuthContext';

function MyComponent() {
  const { user, isAuthenticated, login, logout } = useAuth();

  if (!isAuthenticated) {
    return <button onClick={login}>Login</button>;
  }

  return (
    <div>
      <p>Welcome, {user.name}!</p>
      <button onClick={logout}>Logout</button>
    </div>
  );
}
```

### Protected Routes

```typescript
import ProtectedRoute from '../components/ProtectedRoute';
import AdminRoute from '../components/AdminRoute';

<Routes>
  <Route path="/playground" element={
    <ProtectedRoute><Playground /></ProtectedRoute>
  } />
  <Route path="/admin/*" element={
    <AdminRoute><AdminDashboard /></AdminRoute>
  } />
</Routes>
```

---

## Omniadmins

Omniadmins are superusers with unrestricted access to all apps and operations.

### Configuration

```bash
AICT_OMNIADMINS=admin@example.com,superuser@example.com
```

Comma-separated list of email addresses. Checked at runtime on each request — no restart required to add or remove entries.

### Privileges

- Access all apps (bypasses ownership/collaboration checks)
- Perform admin operations (`/internal/admin/*` endpoints)
- View and modify all user accounts
- Exempt from the failed-login lockout (LOCAL mode)

### Role hierarchy

```
omniadmin > owner > administrator > editor > viewer
```

---

## Migrating from FAKE Mode

FAKE mode is retired. `AICT_LOGIN=FAKE` will not start the application. To migrate:

1. Set `AICT_LOGIN=LOCAL` and generate a strong `SECRET_KEY`.
2. Run migrations if needed: `alembic upgrade head`.
3. Seed or create user accounts:

   ```bash
   docker compose exec -T backend \
     python -m utils.seed_dev_users --yes \
     --users "admin@acme.com:Admin:TempPass123!"
   ```

4. Distribute set-password links to each user who needs one (or set passwords directly via the seed utility's `--users email:Name:password` format).

---

## Troubleshooting

### OIDC Mode

Start with the backend log. At startup it prints one line with the settings in use:

```
OIDC provider: kind=generic issuer=... client_id=... discovery=... leeway=60s require_verified_email=True
```

Compare `issuer` and `client_id` with the browser's `VITE_OIDC_AUTHORITY` and `VITE_OIDC_CLIENT_ID`.

| Issue | Cause | Solution |
|-------|-------|----------|
| Backend does not start | Wrong or missing settings. The error names the variables | See [OIDC login variables](../reference/environment-variables.md#oidc-login-backend) |
| "Redirect URI mismatch" at the IdP | Address not registered | Register `<origin>/auth/success` and `<origin>/silent-renew.html` |
| Login fails before reaching the IdP, with `Crypto.subtle is available only in secure contexts` on the login page | Mattin AI is opened over plain HTTP | Use HTTPS (see [HTTPS is required](#https-is-required)) |
| The sign-in button does nothing | `AICT_LOGIN=OIDC` with `VITE_OIDC_ENABLED=false` | Set `VITE_OIDC_ENABLED=true` |
| The button says Microsoft with Keycloak | `VITE_OIDC_PROVIDER` not set to `generic` | Set it, with `VITE_OIDC_AUTHORITY` and `VITE_OIDC_CLIENT_ID` |
| 401 `Authentication failed` | Token refused | Look for `OIDC token rejected: <reason>` in the log (table below) |
| 403 `EMAIL_NOT_VERIFIED` | `email_verified` is not `true` | Verify the email in the IdP, and check that the claim is in the ID token |
| 403 "account has been deactivated" | User deactivated in Mattin AI | Reactivate the user |
| 503 with `Retry-After: 5` | The signing keys cannot be read, or a new key is not loaded yet (or the database is unavailable) | Wait a minute. If it continues, look for the two messages below |
| `OIDC discovery document at ... is refused` | Its `issuer` differs from the configured one, or `jwks_uri` is missing or not HTTPS | Copy the issuer exactly. It is compared character by character, **including a trailing slash** |
| `Could not load <url>: ...` | IdP unreachable, non-200 answer, redirect, invalid JSON or no usable key | Open the URL from the backend host. If the backend needs another address, set `OIDC_DISCOVERY_URL` |
| `..., the server certificate is not trusted` | Private certificate authority | See below |

**Rejection reasons** in `OIDC token rejected: <reason>`. The log never contains the token or its claims.

| Reason | Meaning | What to check |
|--------|---------|---------------|
| `malformed` | Not a signed JWT, or a claim of the wrong type. Generic providers: also an email without `@`, with surrounding spaces or unprintable characters | That the browser sends the ID token, and the user's email in the IdP |
| `algorithm` | Algorithm not allowed (`none`, HMAC), or the key does not fit it | Sign ID tokens with an RS, PS or ES algorithm |
| `signature` | The signature does not match the IdP's key | That browser and backend use the same IdP and realm |
| `issuer` | `iss` is not the configured issuer | `OIDC_ISSUER` or `ENTRA_TENANT_ID`, against `VITE_OIDC_AUTHORITY`. After moving from Entra, look for old `VITE_OIDC_*` values |
| `audience` | `aud` does not contain the client ID | `OIDC_CLIENT_ID` or `ENTRA_CLIENT_ID`, against `VITE_OIDC_CLIENT_ID` |
| `authorized_party` | `azp` is another client, or missing with several audiences | The client that requested the token |
| `expired` | `exp` has passed | Clocks of the backend and the IdP; session renewal |
| `not_yet_valid` | `iat` or `nbf` is in the future | Clocks. Raise the leeway only if needed |
| `missing_claim` | No `iss`, `aud`, `sub`, `exp` or `iat` | The IdP's ID token configuration |
| `email_missing` | No email | Give the user an email and request the `email` scope. Entra: add the `email` or `upn` optional claim |
| `email_not_verified` | See [Unverified email](#unverified-email-generic-providers) | `email_verified` |
| `unknown_key` | No key with this ID at the IdP | The IdP or realm that issued the token |
| `token_type` | The token looks like an access token or a logout token | See below |

`OIDC token rejected: unexpected <ErrorClass>` (a warning) is an unforeseen error. Report it with the class name.

**ID tokens refused with `token_type`.** Only ID tokens authenticate. A token is refused, even with the right audience, if it has any of these:

- A header `typ` ending in `+jwt` (such as `at+jwt`).
- A payload `typ` other than `ID`.
- A `scp`, `scope`, `appid`, `appidacr` or `azpacr` claim.
- A `token_use` claim other than `id`.
- An `events` claim.

If your IdP puts `scope` in ID tokens, remove that claim from the ID token in the IdP. In the local lab, `VITE_OIDC_AUDIENCE` makes floci-az add `scp`, so leave it empty there.

**Private certificate authority.** The backend checks the IdP's certificate and has no option to skip the check. Add the CA to the trust store of the backend. In Docker, build a derived image:

```dockerfile
FROM ghcr.io/lksnext-ai-lab/mattinai-backend:<tag>
COPY company-ca.crt /usr/local/share/ca-certificates/
RUN update-ca-certificates
```

Outside Docker, install it in the operating system's trust store.

### LOCAL Mode

| Issue | Cause | Solution |
|-------|-------|----------|
| App fails to start | `SECRET_KEY` missing, too short, or placeholder | Generate a valid key: `python -c "import secrets; print(secrets.token_hex(32))"` |
| "Invalid email or password" | Wrong credentials or account not yet activated | Verify credentials; issue a new set-password link if the account has no password |
| "Account is temporarily locked" | Too many failed login attempts | Wait for lockout to expire; omniadmins are exempt |
| Set-password link expired | Link older than `LOCAL_SET_PASSWORD_TOKEN_MAX_AGE_HOURS` | Issue a new link via `POST /internal/admin/users/{id}/reset-link` |
| Cookies not sent | `Secure` flag set but site is HTTP | Set `AUTH_COOKIE_SECURE=false` for local HTTP dev |
| All sessions invalidated | `SECRET_KEY` was rotated | Expected — all users must log in again after a key rotation |

### API Key Issues

| Issue | Cause | Solution |
|-------|-------|----------|
| "Invalid API key" | Wrong key or typo | Verify the key; generate a new one if lost |
| "API key revoked" | Key was revoked | Generate a new key |
| 429 Too Many Requests | Rate limit exceeded | Wait for the window to reset or increase the rate limit on the key |

---

## Security Checklist

- Use OIDC or LOCAL in production — FAKE mode is gone.
- Always use HTTPS in production (`AUTH_COOKIE_SECURE=true`, which is the default).
- Keep `SECRET_KEY` strong and treat a rotation as a forced logout event for all users.
- Limit `AICT_OMNIADMINS` to trusted administrators.
- Keep `OIDC_REQUIRE_VERIFIED_EMAIL` at its default, and use `OIDC_ALLOW_INSECURE_HTTP` only for development.
- Revoke compromised API keys immediately.
- Store API keys in environment variables, never in source code.

---

## See Also

- [Environment Variables](../reference/environment-variables.md) — Complete variable reference including LOCAL mode tuning
- [Internal API](../api/internal-api.md) — Session-based authentication endpoints
- [Public API](../api/public-api.md) — API key authentication
- [Role Authorization](../reference/role-authorization.md) — RBAC system
- [Backend Architecture](../architecture/backend.md) — Auth router implementation
- [Permissions Matrix](permissions-matrix.md) — Safe user deletion and app ownership handoff
