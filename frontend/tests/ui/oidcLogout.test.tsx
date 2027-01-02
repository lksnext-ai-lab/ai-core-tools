import { act, render, screen } from '@testing-library/react';
import { MemoryRouter, Route, Routes } from 'react-router-dom';
import { afterEach, beforeEach, describe, expect, it, vi } from 'vitest';

import { AuthProvider } from '../../src/auth/AuthConfig';
import { useAuth } from '../../src/auth/AuthContext';
import { SessionGate } from '../../src/components/SessionGate';
import { UserProvider } from '../../src/contexts/UserContext';
import { authService } from '../../src/services/auth';

// The real identity provider library: what it does on sign-out is what is under test.

const AUTHORITY = 'https://idp.example.com';
const json = (body: unknown) =>
  new Response(JSON.stringify(body), { status: 200, headers: { 'Content-Type': 'application/json' } });

let discoveryFails = false;
let logout: () => Promise<void>;

beforeEach(() => {
  discoveryFails = false;
  const exp = Math.floor(Date.now() / 1000) + 3600;
  localStorage.setItem(`oidc.user:${AUTHORITY}:mattin`, JSON.stringify({
    id_token: 'id-token',
    access_token: 'access-token',
    token_type: 'Bearer',
    profile: { sub: 'user-1', iat: exp - 3600, exp },
    expires_at: exp,
  }));
  vi.stubGlobal('fetch', vi.fn<typeof fetch>(async (input) => {
    if (String(input).endsWith('/internal/me')) return json({ user_id: 7, email: 'ana@example.com' });
    if (discoveryFails) throw new TypeError('network');
    // No end_session_endpoint.
    return json({
      issuer: AUTHORITY,
      authorization_endpoint: `${AUTHORITY}/authorize`,
      token_endpoint: `${AUTHORITY}/token`,
      jwks_uri: `${AUTHORITY}/keys`,
    });
  }));
});

afterEach(() => {
  vi.unstubAllGlobals();
  localStorage.clear();
  authService.clearAuth();
});

function Protected() {
  logout = useAuth().logout;
  return <p>protected page</p>;
}

async function renderSignedIn() {
  render(
    <AuthProvider config={{ enabled: true, oidc: { authority: AUTHORITY, client_id: 'mattin' } }}>
      <UserProvider>
        <MemoryRouter initialEntries={['/apps']}>
          <Routes>
            <Route path="/apps" element={<SessionGate>{() => <Protected />}</SessionGate>} />
            <Route path="/login" element={<p>login page</p>} />
          </Routes>
        </MemoryRouter>
      </UserProvider>
    </AuthProvider>,
  );
  await screen.findByText('protected page');
}

describe('logout with a provider without end_session_endpoint', () => {
  it('completes and leaves the user on the login page', async () => {
    await renderSignedIn();

    await act(async () => {
      await expect(logout()).resolves.toBeUndefined();
    });

    expect(await screen.findByText('login page')).toBeInTheDocument();
    expect(localStorage.getItem(`oidc.user:${AUTHORITY}:mattin`)).toBeNull();
  });

  it('still reports other errors', async () => {
    await renderSignedIn();
    discoveryFails = true;

    await act(async () => {
      await expect(logout()).rejects.toThrow('network');
    });
  });
});
