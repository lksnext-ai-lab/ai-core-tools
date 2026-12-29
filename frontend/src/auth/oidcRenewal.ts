import { ErrorResponse, WebStorageStateStore, type User, type UserManager } from 'oidc-client-ts';
import { getSessionExpiresAt, isSessionUsable } from './oidcSession';

/** Bounds each request to the provider: a hung one would keep every tab waiting for the lock. */
export const RENEWAL_TIMEOUT_SECONDS = 15;

// One renewal at a time across tabs: providers with single-use refresh tokens refuse the second
// use of one, and may end the whole session.
const RENEWAL_LOCK_NAME = 'mattin-oidc-renewal';

// Errors meaning the IdP session is gone and only an interactive sign-in can recover it.
const SESSION_ENDED_ERRORS = new Set([
  'login_required',
  'interaction_required',
  'consent_required',
  'account_selection_required',
  'invalid_grant',
]);

function isSessionEndedError(error: unknown): boolean {
  return error instanceof ErrorResponse && SESSION_ENDED_ERRORS.has(error.error ?? '');
}

/**
 * The library stores a renewed user whenever its request finishes, even after a sign-out. While a
 * renewal runs, this store only lets it replace the very session it started from, and never create
 * one. Refusing the write also stops the library from announcing the user. Other writes (sign-in)
 * are not affected.
 */
export class RenewalSafeUserStore extends WebStorageStateStore {
  /** Set while a renewal runs: the stored value it started from, once read. */
  private renewal: { startedFrom?: string | null } | null = null;

  async duringRenewal<T>(renew: () => Promise<T>): Promise<T> {
    this.renewal = {};
    try {
      return await renew();
    } finally {
      this.renewal = null;
    }
  }

  override async get(key: string): Promise<string | null> {
    const value = await super.get(key);
    if (this.renewal && this.renewal.startedFrom === undefined) {
      this.renewal.startedFrom = value;
    }
    return value;
  }

  override async set(key: string, value: string): Promise<void> {
    if (this.renewal) {
      const current = await super.get(key);
      // Nothing stored: the session ended, possibly before the library read it (it then tries an
      // iframe sign-in with the provider's own session).
      if (current === null || current !== this.renewal.startedFrom) {
        throw new Error('The session was ended or replaced while it was being renewed');
      }
    }
    await super.set(key, value);
  }
}

/** Runs `renew` while no other tab is renewing; without the Web Locks API it just runs it. */
export function withRenewalLock(renew: () => Promise<boolean>): Promise<boolean> {
  const locks = typeof navigator === 'undefined' ? undefined : navigator.locks;
  return locks ? locks.request(RENEWAL_LOCK_NAME, renew) : renew();
}

function isSameSession(a: User, b: User): boolean {
  return a.id_token === b.id_token && a.access_token === b.access_token && a.refresh_token === b.refresh_token;
}

interface RenewStoredSessionOptions {
  readonly userManager: UserManager;
  readonly userStore: RenewalSafeUserStore;
  /** Expiry of the session this tab held when the renewal was asked for. */
  readonly heldExpiry: number | undefined;
  readonly applyUser: (user: User) => void;
}

/** Call inside `withRenewalLock`. Resolves true when a usable session is available. */
export async function renewStoredSession({
  userManager,
  userStore,
  heldExpiry,
  applyUser,
}: RenewStoredSessionOptions): Promise<boolean> {
  // Another tab may have renewed or signed out while this one waited.
  const stored = await userManager.getUser();
  // Signed out: with nothing stored the library would try the provider's session in an iframe.
  if (!stored) return false;

  const storedExpiry = getSessionExpiresAt(stored);
  const isNewer = heldExpiry === undefined || (storedExpiry !== undefined && storedExpiry > heldExpiry);
  if (isNewer && isSessionUsable(stored)) {
    applyUser(stored);
    return true;
  }

  try {
    const renewed = await userStore.duringRenewal(() =>
      userManager.signinSilent({ silentRequestTimeoutInSeconds: RENEWAL_TIMEOUT_SECONDS }),
    );
    return isSessionUsable(renewed);
  } catch (error) {
    console.warn('OIDC silent renewal failed:', error);
    const current = await userManager.getUser();
    if (!current) return false;
    if (isSameSession(current, stored)) {
      if (isSessionEndedError(error)) {
        await userManager.removeUser();
      }
      return false;
    }
    // Replaced meanwhile (a tab without the lock, or a new sign-in): leave it and use it.
    if (!isSessionUsable(current)) return false;
    applyUser(current);
    return true;
  }
}
