import { describe, expect, it, vi } from 'vitest';
import {
  buildOidcScope,
  getRenewalLeadSeconds,
  getSessionExpiresAt,
  isAuthCallback,
  isSessionUsable,
  parseOidcProvider,
  sanitizeReturnPath,
} from '../../src/auth/oidcSession';

const NOW = 1_700_000_000;

function session(expiresAt: number | undefined, idTokenExp: number | undefined) {
  return {
    expires_at: expiresAt,
    profile: { sub: 'user-1', iss: 'issuer', aud: 'client', exp: idTokenExp, iat: NOW - 3600 },
  } as Parameters<typeof isSessionUsable>[0];
}

describe('getSessionExpiresAt', () => {
  it('uses the ID token expiry when it ends before the access token', () => {
    expect(getSessionExpiresAt(session(NOW + 5400, NOW + 3600))).toBe(NOW + 3600);
  });

  it('uses the access token expiry when it ends first', () => {
    expect(getSessionExpiresAt(session(NOW + 600, NOW + 3600))).toBe(NOW + 600);
  });

  it('returns undefined without expiry information', () => {
    expect(getSessionExpiresAt(session(undefined, undefined))).toBeUndefined();
    expect(getSessionExpiresAt(null)).toBeUndefined();
  });
});

describe('isSessionUsable', () => {
  it('rejects a stored session whose ID token expired while the access token is still valid', () => {
    expect(isSessionUsable(session(NOW + 1800, NOW - 10), NOW)).toBe(false);
  });

  it('rejects tokens within the clock-skew window', () => {
    expect(isSessionUsable(session(NOW + 3, NOW + 3600), NOW)).toBe(false);
  });

  it('accepts a session with both tokens valid', () => {
    expect(isSessionUsable(session(NOW + 3600, NOW + 3600), NOW)).toBe(true);
  });

  it('rejects a missing session', () => {
    expect(isSessionUsable(null, NOW)).toBe(false);
  });
});

describe('getRenewalLeadSeconds', () => {
  const issued = (iat: number | undefined) => ({ profile: { iat } }) as Parameters<typeof getRenewalLeadSeconds>[0];

  it.each([
    [3600, 60],
    [300, 60],
    [120, 60],
    [60, 30],
    [20, 10],
    [0, 0],
  ])('for a %i s token is %i s', (lifetime, lead) => {
    expect(getRenewalLeadSeconds(issued(NOW), NOW + lifetime, NOW)).toBe(lead);
  });

  it('does not depend on how late a long token is looked at', () => {
    expect(getRenewalLeadSeconds(issued(NOW - 3570), NOW + 30, NOW)).toBe(60);
  });

  it('uses the remaining lifetime when the token has no issue time', () => {
    expect(getRenewalLeadSeconds(issued(undefined), NOW + 40, NOW)).toBe(20);
  });
});

describe('buildOidcScope for Entra', () => {
  it('adds offline_access to the default scope', () => {
    expect(buildOidcScope(undefined, undefined, 'entra')).toBe('openid profile email offline_access');
    expect(buildOidcScope('', '', 'entra')).toBe('openid profile email offline_access');
  });

  it('adds offline_access to the configured scope', () => {
    expect(buildOidcScope('openid  custom', undefined, 'entra')).toBe('openid custom offline_access');
  });

  it('does not duplicate offline_access', () => {
    expect(buildOidcScope('openid offline_access', undefined, 'entra')).toBe('openid offline_access');
  });

  it('requests the API default scope when an audience is configured', () => {
    expect(buildOidcScope('openid', 'api://client', 'entra')).toBe(
      'api://client/.default openid profile email offline_access',
    );
  });
});

describe('buildOidcScope for a generic provider', () => {
  it.each([undefined, 'api://client'])('sends the configured scope as written (audience %s)', audience => {
    expect(buildOidcScope('openid  email groups', audience, 'generic')).toBe('openid  email groups');
  });

  it.each([undefined, 'api://client'])('defaults without offline_access (audience %s)', audience => {
    expect(buildOidcScope(undefined, audience, 'generic')).toBe('openid profile email');
    expect(buildOidcScope('  ', audience, 'generic')).toBe('openid profile email');
  });

  it('keeps offline_access only when the operator writes it', () => {
    expect(buildOidcScope('openid offline_access', undefined, 'generic')).toBe('openid offline_access');
  });
});

describe('parseOidcProvider', () => {
  it.each([
    ['entra', 'entra'],
    ['ENTRA', 'entra'],
    ['generic', 'generic'],
    [' Generic ', 'generic'],
  ])('reads "%s" as %s', (value, expected) => {
    const consoleError = vi.spyOn(console, 'error').mockImplementation(() => {});
    expect(parseOidcProvider(value)).toBe(expected);
    expect(consoleError).not.toHaveBeenCalled();
  });

  it.each([undefined, '', '   '])('means entra when not set (%j), without an error', value => {
    const consoleError = vi.spyOn(console, 'error').mockImplementation(() => {});
    expect(parseOidcProvider(value)).toBe('entra');
    expect(consoleError).not.toHaveBeenCalled();
  });

  it('means entra for an unknown value and names the variable in a console error', () => {
    const consoleError = vi.spyOn(console, 'error').mockImplementation(() => {});
    expect(parseOidcProvider('keycloak')).toBe('entra');
    expect(consoleError).toHaveBeenCalledWith(expect.stringContaining('VITE_OIDC_PROVIDER'));
  });
});

describe('isAuthCallback', () => {
  const origin = 'https://mattin.example.com';
  const redirectUri = `${origin}/auth/success`;

  it('detects an authorization response on the redirect URI', () => {
    expect(isAuthCallback({ origin, pathname: '/auth/success', search: '?code=abc&state=xyz' }, redirectUri)).toBe(true);
  });

  it('detects an error response on the redirect URI', () => {
    expect(isAuthCallback({ origin, pathname: '/auth/success', search: '?error=access_denied&state=xyz' }, redirectUri)).toBe(true);
  });

  it('ignores application pages that happen to carry a state parameter', () => {
    expect(isAuthCallback({ origin, pathname: '/apps/1/agents', search: '?state=draft' }, redirectUri)).toBe(false);
  });

  it('ignores the redirect URI without authorization parameters', () => {
    expect(isAuthCallback({ origin, pathname: '/auth/success', search: '' }, redirectUri)).toBe(false);
  });
});

describe('sanitizeReturnPath', () => {
  it('keeps same-origin paths with query strings', () => {
    expect(sanitizeReturnPath('/apps/3/agents?tab=1')).toBe('/apps/3/agents?tab=1');
  });

  it.each(['https://evil.example.com', '//evil.example.com', '/\\evil.example.com', 'apps', 42, undefined])(
    'rejects %s',
    value => {
      expect(sanitizeReturnPath(value)).toBeNull();
    },
  );
});
