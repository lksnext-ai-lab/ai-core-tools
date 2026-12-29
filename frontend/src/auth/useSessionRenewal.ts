import { useEffect, useRef } from 'react';
import type { User } from 'oidc-client-ts';
import { getRenewalLeadSeconds, getSessionExpiresAt } from './oidcSession';

/** Minimum time between two automatic renewals, so that no token lifetime can cause a loop. */
const MIN_RENEWAL_INTERVAL_MS = 10_000;
// setTimeout fires at once for delays above 2^31 - 1 ms (about 24.8 days).
const MAX_TIMER_DELAY_MS = 2_147_000_000;

interface UseSessionRenewalOptions {
  readonly user: User | null;
  /** Takes a newer session from the shared store, or else asks the provider for one. */
  readonly renew: () => Promise<boolean>;
  readonly endSession: () => Promise<void>;
}

/**
 * Renews the session ahead of its expiry. When a renewal returns a session that does not expire
 * later than the one it replaced (capped by the provider, or no new ID token), no further early
 * renewal is tried. When that session expires, it is renewed one last time and dropped if that
 * brings no usable one.
 */
export function useSessionRenewal({ user, renew, endSession }: UseSessionRenewalOptions): void {
  /** Expiry of the session the last automatic renewal tried to replace. */
  const replacedExpiryRef = useRef<number | null>(null);
  const renewedAtRef = useRef(Number.NEGATIVE_INFINITY);

  useEffect(() => {
    if (!user) {
      replacedExpiryRef.current = null;
      return;
    }
    const expiresAt = getSessionExpiresAt(user);
    if (expiresAt === undefined) return;

    const replacedExpiry = replacedExpiryRef.current;
    const isLastSession = replacedExpiry !== null && expiresAt <= replacedExpiry;
    const gapEndsAt = () => renewedAtRef.current + MIN_RENEWAL_INTERVAL_MS;

    const dueAt = isLastSession
      ? expiresAt * 1000
      : Math.max((expiresAt - getRenewalLeadSeconds(user, expiresAt)) * 1000, gapEndsAt());

    // One last attempt. It cannot loop: it either brings a usable session, which then expires later
    // than this one, or the session is ended.
    const renewAtExpiry = async () => {
      if (!(await renew())) {
        await endSession();
      }
    };

    const onDue = () => {
      if (isLastSession) {
        void renewAtExpiry();
        return;
      }
      replacedExpiryRef.current = expiresAt;
      renewedAtRef.current = Date.now();
      void renew();
    };

    let timer: ReturnType<typeof setTimeout>;
    const arm = () => {
      const delay = Math.max(0, dueAt - Date.now());
      // Too far ahead for one timer: wait as long as possible, then look again.
      timer = globalThis.setTimeout(delay > MAX_TIMER_DELAY_MS ? arm : onDue, Math.min(delay, MAX_TIMER_DELAY_MS));
    };
    arm();

    // Background tabs throttle timers, so the check also runs when the tab becomes visible again.
    const onVisibilityChange = () => {
      if (document.visibilityState !== 'visible' || Date.now() < dueAt) return;
      if (isLastSession || Date.now() >= gapEndsAt()) onDue();
    };
    document.addEventListener('visibilitychange', onVisibilityChange);

    return () => {
      globalThis.clearTimeout(timer);
      document.removeEventListener('visibilitychange', onVisibilityChange);
    };
  }, [user, renew, endSession]);
}
