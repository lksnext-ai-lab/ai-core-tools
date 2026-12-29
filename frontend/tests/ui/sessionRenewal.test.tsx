import { act, render, screen } from '@testing-library/react';
import { useContext } from 'react';
import { afterEach, beforeEach, describe, expect, it, vi } from 'vitest';

import { AuthProvider } from '../../src/auth/AuthConfig';
import { OIDCContext } from '../../src/auth/OIDCProvider';
import { authService } from '../../src/services/auth';
import { fakeSession, idp, nowSeconds, resetIdp, signIn, type FakeSession } from './fakeOidc';

vi.mock('oidc-client-ts', async (importOriginal) => {
  const actual = await importOriginal<typeof import('oidc-client-ts')>();
  const { FakeUserManager } = await import('./fakeOidc');
  return { ...actual, UserManager: FakeUserManager };
});

const DAY = 86_400;

function State() {
  return <p data-testid="state">{useContext(OIDCContext)?.isAuthenticated ? 'authenticated' : 'anonymous'}</p>;
}

const state = () => screen.getByTestId('state').textContent;

/** Advances the clock and lets the renewals that become due finish. */
async function advance(seconds: number) {
  // In small steps, so that React applies each renewed session before time moves on.
  const step = Math.max(1, Math.ceil(seconds / 1000));
  for (let left = seconds; left > 0; left -= step) {
    await act(() => vi.advanceTimersByTimeAsync(Math.min(step, left) * 1000));
  }
}

async function start(session: FakeSession) {
  idp.storedUser = session;
  render(
    <AuthProvider config={{ enabled: true, oidc: { authority: 'https://idp.example.com', client_id: 'mattin' } }}>
      <State />
    </AuthProvider>,
  );
  // Bootstrap first; a renewal that is already due is only scheduled once that has been applied.
  await act(() => vi.advanceTimersByTimeAsync(0));
  await act(() => vi.advanceTimersByTimeAsync(1));
}

/** The provider issues a new session, built at the time of each renewal. */
function renewWith(next: () => FakeSession) {
  idp.signinSilent.mockImplementation(async () => signIn(next()));
}

const renewals = () => idp.signinSilent.mock.calls.length;

beforeEach(() => {
  vi.useFakeTimers();
  vi.setSystemTime(new Date('2027-01-01T00:00:00Z'));
  resetIdp();
});

afterEach(() => {
  vi.useRealTimers();
  authService.clearAuth();
});

describe('automatic renewal', () => {
  it.each([
    ['1 h', 3600],
    ['5 min', 300],
  ])('renews %s tokens 60 s before each expiry', async (_name, lifetime) => {
    renewWith(() => fakeSession(lifetime));
    await start(fakeSession(lifetime));

    for (let renewal = 1; renewal <= 3; renewal++) {
      await advance(lifetime - 61);
      expect(renewals()).toBe(renewal - 1);
      await advance(1);
      expect(renewals()).toBe(renewal);
    }
    expect(state()).toBe('authenticated');
  });

  it('renews at once a long-lived session restored with less than 60 s left', async () => {
    renewWith(() => fakeSession(3600));
    await start(fakeSession(3600, { issuedAt: nowSeconds() - 3570 }));

    expect(renewals()).toBe(1);
    expect(state()).toBe('authenticated');
  });

  it('renews 60 s tokens halfway through their life', async () => {
    renewWith(() => fakeSession(60));
    await start(fakeSession(60));

    await advance(29);
    expect(renewals()).toBe(0);
    await advance(1);
    expect(renewals()).toBe(1);
    await advance(270);
    expect(renewals()).toBe(10);
    expect(state()).toBe('authenticated');
  });

  it('keeps a minimum gap between renewals of very short tokens', async () => {
    renewWith(() => fakeSession(6));
    await start(fakeSession(6));

    await advance(100);

    expect(renewals()).toBeGreaterThan(0);
    expect(renewals()).toBeLessThanOrEqual(11);
  });

  it.each([
    ['the same expiry', (first: FakeSession) => first],
    [
      'a new access token but the old ID token',
      (first: FakeSession) => ({ ...first, expires_at: nowSeconds() + 3600 }),
    ],
    ['an earlier expiry', (first: FakeSession) => fakeSession(0, { expiresAt: first.expires_at - 10 })],
  ])('stops after a renewal with %s, tries once more at expiry and drops the session', async (_name, renewed) => {
    const first = fakeSession(300);
    renewWith(() => ({ ...renewed(first) }));
    await start(first);

    await advance(240);
    expect(renewals()).toBe(1);

    await advance(45);
    expect(renewals()).toBe(1);
    expect(idp.removeUser).not.toHaveBeenCalled();
    expect(state()).toBe('authenticated');

    await advance(15);
    expect(renewals()).toBe(2);
    expect(idp.removeUser).toHaveBeenCalled();
    expect(state()).toBe('anonymous');
    expect(authService.getOIDCToken()).toBeNull();

    await advance(600);
    expect(renewals()).toBe(2);
  });

  it('stops when the provider caps the expiry at the end of its own session', async () => {
    const sessionEnd = nowSeconds() + 500;
    renewWith(() => fakeSession(0, { expiresAt: Math.min(nowSeconds() + 300, sessionEnd) }));
    await start(fakeSession(300));

    await advance(499);
    expect(renewals()).toBe(2);
    expect(state()).toBe('authenticated');

    await advance(200);
    expect(renewals()).toBe(3);
    expect(state()).toBe('anonymous');
  });

  it('takes a newer session left by another tab instead of dropping it', async () => {
    const first = fakeSession(300);
    renewWith(() => ({ ...first }));
    await start(first);
    await advance(250);

    const fromOtherTab = fakeSession(3600);
    idp.storedUser = fromOtherTab;
    await advance(60);

    expect(idp.removeUser).not.toHaveBeenCalled();
    expect(state()).toBe('authenticated');
    expect(authService.getOIDCToken()).toBe(fromOtherTab.id_token);
  });

  it('does not overflow the timer with very long tokens', async () => {
    const setTimeoutSpy = vi.spyOn(globalThis, 'setTimeout');
    const lifetime = 60 * DAY;
    renewWith(() => fakeSession(lifetime));
    await start(fakeSession(lifetime));

    await advance(30 * DAY);
    expect(renewals()).toBe(0);
    await advance(30 * DAY - 61);
    expect(renewals()).toBe(0);
    await advance(1);
    expect(renewals()).toBe(1);

    const delays = setTimeoutSpy.mock.calls.map(call => call[1] ?? 0);
    expect(Math.max(...delays)).toBeLessThan(2 ** 31);
  });

  it('retries a failed renewal when the tab becomes visible again, not more often than the gap', async () => {
    vi.spyOn(console, 'warn').mockImplementation(() => {});
    idp.signinSilent.mockRejectedValue(new Error('offline'));
    await start(fakeSession(300));
    await advance(240);
    expect(renewals()).toBe(1);

    const becomeVisible = () => act(async () => void document.dispatchEvent(new Event('visibilitychange')));
    await becomeVisible();
    expect(renewals()).toBe(1);

    await advance(10);
    await becomeVisible();
    expect(renewals()).toBe(2);
  });
});
