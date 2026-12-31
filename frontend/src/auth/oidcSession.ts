import type { User } from 'oidc-client-ts';

// Tolerates small clock skew between the browser and the identity provider.
const EXPIRY_SKEW_SECONDS = 5;

const MAX_RENEWAL_LEAD_SECONDS = 60;

const DEFAULT_SCOPE = 'openid profile email';

/** `entra`: Microsoft Entra ID. `generic`: any other OpenID Connect provider. */
export type OidcProviderKind = 'entra' | 'generic';

type SessionTokens = Pick<User, 'expires_at' | 'profile'>;

/** Reads `VITE_OIDC_PROVIDER`, ignoring case. Not set, or any unknown value, means `entra`. */
export function parseOidcProvider(value: string | undefined): OidcProviderKind {
  const normalized = value?.trim().toLowerCase();
  if (!normalized || normalized === 'entra') return 'entra';
  if (normalized === 'generic') return 'generic';
  console.error(`Invalid VITE_OIDC_PROVIDER "${value}": expected "entra" or "generic". Using "entra".`);
  return 'entra';
}

/**
 * Earliest expiry (epoch seconds) of the tokens the session depends on. The
 * backend authenticates with the ID token (profile.exp), whose lifetime can differ
 * from the access token's (expires_at).
 */
export function getSessionExpiresAt(user: SessionTokens | null | undefined): number | undefined {
  if (!user) return undefined;
  const candidates = [user.expires_at, user.profile?.exp].filter(
    (value): value is number => typeof value === 'number',
  );
  return candidates.length > 0 ? Math.min(...candidates) : undefined;
}

export function isSessionUsable(
  user: SessionTokens | null | undefined,
  nowSeconds: number = Date.now() / 1000,
): boolean {
  if (!user) return false;
  const expiresAt = getSessionExpiresAt(user);
  return expiresAt === undefined || expiresAt - EXPIRY_SKEW_SECONDS > nowSeconds;
}

/**
 * How long before `expiresAt` the session is renewed: 60 s, or half the token's lifetime when it
 * is shorter than two minutes, so that a fresh short-lived token is not already due.
 */
export function getRenewalLeadSeconds(
  user: SessionTokens,
  expiresAt: number,
  nowSeconds: number = Date.now() / 1000,
): number {
  const issuedAt = user.profile?.iat;
  const lifetime = expiresAt - (typeof issuedAt === 'number' ? issuedAt : nowSeconds);
  return Math.min(MAX_RENEWAL_LEAD_SECONDS, Math.max(0, lifetime) / 2);
}

/**
 * `entra`: requests the audience's default scope when one is set, and adds offline_access
 * so Entra ID issues a refresh token and renewal avoids third-party-cookie iframes.
 *
 * `generic`: sends the configured scope as written and ignores the audience. offline_access
 * is not added: in Keycloak it creates an offline session that can outlive logout.
 */
export function buildOidcScope(
  scope: string | undefined,
  audience: string | undefined,
  provider: OidcProviderKind,
): string {
  if (provider === 'generic') {
    return scope?.trim() ? scope : DEFAULT_SCOPE;
  }

  const base = audience
    ? `${audience}/.default ${DEFAULT_SCOPE}`
    : scope || DEFAULT_SCOPE;
  const scopes = base.split(/\s+/).filter(Boolean);
  if (!scopes.includes('offline_access')) {
    scopes.push('offline_access');
  }
  return scopes.join(' ');
}

/** True only on the redirect URI carrying an authorization response. */
export function isAuthCallback(
  location: Pick<Location, 'pathname' | 'search' | 'origin'>,
  redirectUri: string | undefined,
): boolean {
  if (!redirectUri) return false;
  let callbackPath: string;
  try {
    callbackPath = new URL(redirectUri, location.origin).pathname;
  } catch {
    return false;
  }
  if (location.pathname !== callbackPath) return false;
  const params = new URLSearchParams(location.search);
  return params.has('state') && (params.has('code') || params.has('error'));
}

/** Accepts only same-origin absolute paths to prevent open redirects. */
export function sanitizeReturnPath(value: unknown): string | null {
  if (typeof value !== 'string') return null;
  if (!value.startsWith('/') || value.startsWith('//') || value.startsWith('/\\')) return null;
  return value;
}
