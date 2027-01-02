import { vi } from 'vitest';

export interface FakeSession {
  readonly id_token: string;
  readonly expires_at: number;
  readonly profile: { readonly sub: string; readonly exp: number; readonly iat: number };
}

/** Stands in for the identity provider library: one stored session, no network. */
export const idp = {
  storedUser: null as FakeSession | null,
  settings: [] as { scope?: string }[],
  userLoaded: new Set<(user: FakeSession) => void>(),
  userUnloaded: new Set<() => void>(),
  removeUser: vi.fn<() => void>(),
  signinSilent: vi.fn<() => Promise<FakeSession | null>>(),
  signinRedirect: vi.fn<(args: unknown) => Promise<void>>(),
};

export function resetIdp(): void {
  idp.storedUser = null;
  idp.settings.length = 0;
  idp.userLoaded.clear();
  idp.userUnloaded.clear();
  idp.removeUser.mockReset();
  idp.signinSilent.mockReset();
  idp.signinRedirect.mockReset().mockResolvedValue(undefined);
}

export function nowSeconds(): number {
  return Math.floor(Date.now() / 1000);
}

export function fakeSession(lifetime = 3600, overrides: { issuedAt?: number; expiresAt?: number } = {}): FakeSession {
  const iat = overrides.issuedAt ?? nowSeconds();
  const exp = overrides.expiresAt ?? iat + lifetime;
  return { id_token: `id-token-${iat}`, expires_at: exp, profile: { sub: 'user-1', iat, exp } };
}

/** What the library does when a renewal succeeds: stores the user and announces it. */
export function signIn(session: FakeSession): FakeSession {
  idp.storedUser = session;
  idp.userLoaded.forEach(callback => callback(session));
  return session;
}

export class FakeUserManager {
  constructor(settings: { scope?: string }) {
    idp.settings.push(settings);
  }
  events = {
    addUserLoaded: (callback: (user: FakeSession) => void) => idp.userLoaded.add(callback),
    removeUserLoaded: (callback: (user: FakeSession) => void) => idp.userLoaded.delete(callback),
    addUserUnloaded: (callback: () => void) => idp.userUnloaded.add(callback),
    removeUserUnloaded: (callback: () => void) => idp.userUnloaded.delete(callback),
  };
  getUser = async () => idp.storedUser;
  signinRedirectCallback = async () => idp.storedUser;
  removeUser = async () => {
    idp.removeUser();
    idp.storedUser = null;
    idp.userUnloaded.forEach(callback => callback());
  };
  signinSilent = () => idp.signinSilent();
  signinRedirect = (args: unknown) => idp.signinRedirect(args);
  signoutRedirect = async () => {};
}
