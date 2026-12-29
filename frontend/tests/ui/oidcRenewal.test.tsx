import { act, cleanup, render, screen } from '@testing-library/react';
import { OidcClient } from 'oidc-client-ts';
import { useContext } from 'react';
import { afterEach, beforeEach, describe, expect, it, vi } from 'vitest';

import { AuthProvider } from '../../src/auth/AuthConfig';
import { OIDCContext } from '../../src/auth/OIDCProvider';
import { RENEWAL_TIMEOUT_SECONDS, RenewalSafeUserStore, withRenewalLock } from '../../src/auth/oidcRenewal';
import { authService } from '../../src/services/auth';

// The real identity provider library against a stub provider: what it stores, and when, is under test.

const AUTHORITY = 'https://idp.example.com';
const STORE_KEY = `oidc.user:${AUTHORITY}:mattin`;

const nowSeconds = () => Math.floor(Date.now() / 1000);
const base64Url = (value: unknown) => btoa(JSON.stringify(value)).replace(/\+/g, '-').replace(/\//g, '_').replace(/=+$/, '');

let issued = 0;

function tokens({ lifetime = 3600, withIdToken = true } = {}) {
  const serial = ++issued;
  const iat = nowSeconds();
  const claims = { iss: AUTHORITY, aud: 'mattin', sub: 'user-1', iat, exp: iat + lifetime, jti: serial };
  return {
    access_token: `access-${serial}`,
    refresh_token: `rt-${serial}`,
    token_type: 'Bearer',
    expires_in: lifetime,
    ...(withIdToken ? { id_token: `${base64Url({ alg: 'RS256' })}.${base64Url(claims)}.signature` } : {}),
  };
}

function storeSession(lifetime: number) {
  const { expires_in, id_token, ...rest } = tokens({ lifetime });
  const iat = nowSeconds();
  localStorage.setItem(STORE_KEY, JSON.stringify({
    ...rest,
    id_token,
    profile: { sub: 'user-1', iss: AUTHORITY, aud: 'mattin', iat, exp: iat + expires_in },
    expires_at: iat + expires_in,
  }));
}

const stored = () => JSON.parse(localStorage.getItem(STORE_KEY) ?? 'null') as
  | { refresh_token: string; id_token: string }
  | null;

/** The provider: single-use refresh tokens, and no end_session_endpoint. */
const provider = {
  refreshRequests: 0,
  usedRefreshTokens: new Set<string>(),
  /** When set, token responses wait for it. */
  gate: null as Promise<void> | null,
  answer: () => tokens(),
};

const json = (body: unknown, status = 200) =>
  new Response(JSON.stringify(body), { status, headers: { 'Content-Type': 'application/json' } });

async function providerFetch(input: RequestInfo | URL, init?: RequestInit): Promise<Response> {
  if (!String(input).endsWith('/token')) {
    return json({
      issuer: AUTHORITY,
      authorization_endpoint: `${AUTHORITY}/authorize`,
      token_endpoint: `${AUTHORITY}/token`,
      jwks_uri: `${AUTHORITY}/keys`,
    });
  }
  const form = new URLSearchParams(String(init?.body));
  if (form.get('grant_type') === 'authorization_code') return json(tokens());

  provider.refreshRequests++;
  const refreshToken = form.get('refresh_token') ?? '';
  const reused = provider.usedRefreshTokens.has(refreshToken);
  provider.usedRefreshTokens.add(refreshToken);
  if (provider.gate) {
    await Promise.race([
      provider.gate,
      new Promise((_resolve, reject) => init?.signal?.addEventListener('abort', () =>
        reject(new DOMException('aborted', 'AbortError')))),
    ]);
  }
  if (reused) {
    // The refusal arrives after the answer to the first use.
    await new Promise(resolve => setTimeout(resolve, 20));
    return json({ error: 'invalid_grant' }, 400);
  }
  return json(provider.answer());
}

function holdTokenResponses(): () => void {
  let release = () => {};
  provider.gate = new Promise<void>(resolve => { release = resolve; });
  return () => release();
}

/** Web Locks, which jsdom does not have. */
function installLocks() {
  const queues = new Map<string, Promise<unknown>>();
  Object.defineProperty(navigator, 'locks', {
    configurable: true,
    value: {
      request(name: string, run: () => Promise<unknown>) {
        const result = (queues.get(name) ?? Promise.resolve()).then(run);
        queues.set(name, result.catch(() => {}));
        return result;
      },
    },
  });
}

type Session = NonNullable<React.ContextType<typeof OIDCContext>>;
const tabs: Record<string, Session> = {};

function Tab({ name }: { readonly name: string }) {
  const session = useContext(OIDCContext);
  if (session) tabs[name] = session;
  return <p data-testid={name}>{session?.loading ? 'loading' : session?.isAuthenticated ? 'authenticated' : 'anonymous'}</p>;
}

const state = (name = 'a') => screen.getByTestId(name).textContent;

/** Each provider has its own library instance over the same localStorage, as two tabs do. */
function openTabs(...names: string[]) {
  return render(
    <>
      {names.map(name => (
        <AuthProvider key={name} config={{ enabled: true, oidc: { authority: AUTHORITY, client_id: 'mattin' } }}>
          <Tab name={name} />
        </AuthProvider>
      ))}
    </>,
  );
}

async function openSignedInTabs(...names: string[]) {
  const view = openTabs(...names);
  for (const name of names) {
    await vi.waitFor(() => expect(state(name)).toBe('authenticated'), WAIT);
  }
  return view;
}

// The default 1 s makes waits flaky when the whole suite runs in parallel.
const WAIT = { timeout: 5000 };

const settle = (milliseconds = 30) => act(() => new Promise<void>(resolve => setTimeout(resolve, milliseconds)));

beforeEach(() => {
  provider.refreshRequests = 0;
  provider.usedRefreshTokens.clear();
  provider.gate = null;
  provider.answer = () => tokens();
  vi.stubGlobal('fetch', vi.fn(providerFetch));
  vi.spyOn(console, 'warn').mockImplementation(() => {});
});

afterEach(() => {
  vi.useRealTimers();
  vi.unstubAllGlobals();
  delete (navigator as { locks?: unknown }).locks;
  // The library leaves its silent-renew iframe in the document while it waits for an answer.
  document.querySelectorAll('iframe').forEach(frame => frame.remove());
  localStorage.clear();
  authService.clearAuth();
  window.history.replaceState(null, '', '/');
});

describe('a renewal in progress when the session ends', () => {
  beforeEach(() => storeSession(3600));

  /** Starts a renewal and returns once its token request is waiting at the provider. */
  async function startSlowRenewal() {
    await openSignedInTabs('a');
    const release = holdTokenResponses();
    const renewal = tabs.a.renew();
    await vi.waitFor(() => expect(provider.refreshRequests).toBe(1), WAIT);
    return { renewal, release };
  }

  async function expectSignedOut(renewal: Promise<boolean>) {
    // Not inside act(): a renewal that hangs would leave it open and spoil the following tests.
    await expect(renewal).resolves.toBe(false);
    await settle();
    expect(stored()).toBeNull();
    expect(state()).toBe('anonymous');
    expect(authService.getOIDCToken()).toBeNull();
  }

  it.each(['logout', 'endSession'] as const)('does not restore it after %s', async (end) => {
    const { renewal, release } = await startSlowRenewal();

    // Completes while the token request is still waiting.
    await act(() => tabs.a[end]());
    expect(state()).toBe('anonymous');
    release();

    await expectSignedOut(renewal);
  });

  it('does not restore it after a sign-out in another tab', async () => {
    const { renewal, release } = await startSlowRenewal();

    localStorage.removeItem(STORE_KEY);
    window.dispatchEvent(new StorageEvent('storage', { key: STORE_KEY, storageArea: localStorage }));
    release();

    await expectSignedOut(renewal);
  });

  it('does not ask the provider when the sign-out happens while it waits for the lock', async () => {
    installLocks();
    await openSignedInTabs('a');
    let releaseLock = () => {};
    const holder = withRenewalLock(() => new Promise<boolean>(resolve => { releaseLock = () => resolve(true); }));
    const renewal = tabs.a.renew();

    await act(() => tabs.a.logout());
    releaseLock();
    await holder;

    await expectSignedOut(renewal);
    expect(provider.refreshRequests).toBe(0);
  });

  it('does not try the provider session in an iframe once signed out', async () => {
    await openSignedInTabs('a');
    await act(() => tabs.a.logout());

    const renewal = tabs.a.renew();
    await settle();

    expect(document.querySelector('iframe')).toBeNull();
    await expect(renewal).resolves.toBe(false);
  });

  it('leaves a later deliberate sign-in working', async () => {
    const { renewal, release } = await startSlowRenewal();
    await act(() => tabs.a.logout());
    release();
    await act(async () => void (await renewal));

    // The redirect back from the provider, as after pressing the sign-in button.
    cleanup();
    const client = new OidcClient({
      authority: AUTHORITY,
      client_id: 'mattin',
      redirect_uri: `${window.location.origin}/auth/success`,
      response_type: 'code',
    });
    const request = await client.createSigninRequest({});
    window.history.replaceState(null, '', `/auth/success?code=abc&state=${request.state.id}`);
    provider.gate = null;
    await openSignedInTabs('a');
    const signedIn = stored()?.refresh_token;

    await act(async () => {
      await expect(tabs.a.renew()).resolves.toBe(true);
    });
    expect(stored()?.refresh_token).not.toBe(signedIn);
  });
});

describe('the user store', () => {
  // The session can disappear between our read and the library's (a sign-out in another tab). The
  // library then signs in through an iframe, and that result must not be stored either.
  it('never lets a renewal create a session, and accepts a sign-in afterwards', async () => {
    const store = new RenewalSafeUserStore({ store: localStorage });

    await expect(store.duringRenewal(async () => {
      await store.get('user:key');
      await store.set('user:key', 'restored');
    })).rejects.toThrow('ended or replaced');
    expect(localStorage.getItem('oidc.user:key')).toBeNull();

    await store.set('user:key', 'signed in');
    expect(localStorage.getItem('oidc.user:key')).toBe('signed in');
  });
});

describe('two tabs renewing at the same moment', () => {
  async function renewBoth() {
    storeSession(100);
    await openSignedInTabs('a', 'b');
    let results: boolean[] = [];
    await act(async () => {
      results = await Promise.all([tabs.a.renew(), tabs.b.renew()]);
    });
    await settle();
    return results;
  }

  function expectBothSignedIn(results: boolean[]) {
    expect(results).toEqual([true, true]);
    expect(state('a')).toBe('authenticated');
    expect(state('b')).toBe('authenticated');
    expect(stored()).not.toBeNull();
    expect(tabs.a.user?.id_token).toBe(stored()?.id_token);
    expect(tabs.b.user?.id_token).toBe(stored()?.id_token);
  }

  it('use the refresh token once', async () => {
    installLocks();

    const results = await renewBoth();

    expect(provider.refreshRequests).toBe(1);
    expectBothSignedIn(results);
  });

  it('keep the winning session without the Web Locks API', async () => {
    const results = await renewBoth();

    expect(provider.refreshRequests).toBe(2);
    expectBothSignedIn(results);
  });

  it('are not blocked for ever by a request that never answers', async () => {
    installLocks();
    vi.useFakeTimers();
    storeSession(3600);
    openTabs('a');
    await act(() => vi.advanceTimersByTimeAsync(1));
    holdTokenResponses();
    const renewal = tabs.a.renew();
    const next = withRenewalLock(async () => true);
    let lockReleased = false;
    void next.then(() => { lockReleased = true; });

    await act(() => vi.advanceTimersByTimeAsync((RENEWAL_TIMEOUT_SECONDS - 1) * 1000));
    expect(lockReleased).toBe(false);
    await act(() => vi.advanceTimersByTimeAsync(2000));

    expect(lockReleased).toBe(true);
    await expect(renewal).resolves.toBe(false);
    expect(stored()).not.toBeNull();
  });
});

describe('a renewal that brings no later expiry', () => {
  async function startWithFirstRenewalWithoutIdToken() {
    vi.useFakeTimers();
    storeSession(300);
    provider.answer = () => tokens({ withIdToken: false });
    openTabs('a');
    await act(() => vi.advanceTimersByTimeAsync(1));
    await advance(240);
    expect(provider.refreshRequests).toBe(1);
    expect(state()).toBe('authenticated');
  }

  async function advance(seconds: number) {
    for (let second = 0; second < seconds; second++) {
      await act(() => vi.advanceTimersByTimeAsync(1000));
    }
  }

  it('is renewed once more at expiry, keeping the session if that works', async () => {
    await startWithFirstRenewalWithoutIdToken();
    const firstIdToken = stored()?.id_token;
    provider.answer = () => tokens({ lifetime: 3600 });

    await advance(61);

    expect(provider.refreshRequests).toBe(2);
    expect(state()).toBe('authenticated');
    expect(stored()?.id_token).not.toBe(firstIdToken);
    expect(authService.getOIDCToken()).toBe(stored()?.id_token);
  });

  it('drops the session after that one attempt, without looping', async () => {
    await startWithFirstRenewalWithoutIdToken();

    await advance(61);
    expect(provider.refreshRequests).toBe(2);
    expect(state()).toBe('anonymous');
    expect(stored()).toBeNull();

    await advance(600);
    expect(provider.refreshRequests).toBe(2);
  });
});
