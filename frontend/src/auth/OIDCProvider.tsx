import React, { createContext, useState, useEffect, useMemo, useCallback, useRef } from 'react';
import type { AuthConfig } from '../core/types';
import { UserManager, User, type UserManagerSettings } from 'oidc-client-ts';
import { authService } from '../services/auth';
import {
  buildOidcScope,
  getSessionExpiresAt,
  isAuthCallback,
  isSessionUsable,
  sanitizeReturnPath,
  type OidcProviderKind,
} from './oidcSession';
import { RENEWAL_TIMEOUT_SECONDS, RenewalSafeUserStore, renewStoredSession, withRenewalLock } from './oidcRenewal';
import { useSessionRenewal } from './useSessionRenewal';

export interface LoginOptions {
  /** Makes the identity provider ask for credentials even when it still has a session. */
  readonly anotherAccount?: boolean;
}

interface OIDCContextType {
  user: User | null;
  login: (returnTo?: string, options?: LoginOptions) => Promise<void>;
  logout: () => Promise<void>;
  /** Renews tokens silently; resolves true when a usable session is available. */
  renew: () => Promise<boolean>;
  /** Drops the local session without contacting the identity provider. */
  endSession: () => Promise<void>;
  isAuthenticated: boolean;
  loading: boolean;
  /** Path requested before the sign-in redirect, available after the callback. */
  returnTo: string | null;
  provider: OidcProviderKind;
  /** Configured display name of the identity provider, if any. */
  providerName: string | undefined;
}

export const OIDCContext = createContext<OIDCContextType | undefined>(undefined);

interface OIDCProviderProps {
  config: AuthConfig;
  children: React.ReactNode;
}

export const OIDCProvider: React.FC<OIDCProviderProps> = ({ config, children }) => {
  const [user, setUser] = useState<User | null>(null);
  const [loading, setLoading] = useState(true);
  const [returnTo, setReturnTo] = useState<string | null>(null);
  const initializedRef = useRef(false);
  const renewPromiseRef = useRef<Promise<boolean> | null>(null);
  const heldUserRef = useRef<User | null>(null);
  const userStore = useMemo(() => new RenewalSafeUserStore({ store: globalThis.localStorage }), []);

  const oidc = config.type === 'oidc' && config.oidc?.enabled ? config.oidc : undefined;
  const authority = oidc?.authority;
  const clientId = oidc?.clientId;
  const redirectUri = oidc?.redirectUri;
  const scope = oidc?.scope;
  const audience = oidc?.audience;
  const provider = oidc?.provider ?? 'entra';
  const providerName = oidc?.providerName;

  const userManager = useMemo(() => {
    if (!authority || !clientId || !redirectUri) return null;

    const settings: UserManagerSettings = {
      authority,
      client_id: clientId,
      redirect_uri: redirectUri,
      response_type: 'code',
      response_mode: 'query',
      scope: buildOidcScope(scope, audience, provider),
      userStore,
      requestTimeoutInSeconds: RENEWAL_TIMEOUT_SECONDS,
      silent_redirect_uri: `${globalThis.location.origin}/silent-renew.html`,
      post_logout_redirect_uri: globalThis.location.origin,
      // Renewal is scheduled here against the ID token expiry: the backend
      // authenticates with the ID token, whose lifetime differs from the access token's.
      automaticSilentRenew: false,
      // Session iframes break under third-party cookie blocking, and some providers
      // (Entra ID) publish no check_session_iframe at all.
      monitorSession: false,
      includeIdTokenInSilentRenew: true,
    };
    return new UserManager(settings);
  }, [authority, clientId, redirectUri, scope, audience, provider, userStore]);

  const applyUser = useCallback((next: User | null) => {
    if (next) {
      authService.setOIDCToken(next);
    } else {
      authService.clearAuth();
    }
    heldUserRef.current = next;
    setUser(next);
  }, []);

  const renew = useCallback((): Promise<boolean> => {
    if (!userManager) return Promise.resolve(false);
    if (!renewPromiseRef.current) {
      const heldExpiry = getSessionExpiresAt(heldUserRef.current);
      renewPromiseRef.current = withRenewalLock(() =>
        renewStoredSession({ userManager, userStore, heldExpiry, applyUser }),
      )
        .catch((error: unknown) => {
          console.warn('OIDC silent renewal failed:', error);
          return false;
        })
        .finally(() => {
          renewPromiseRef.current = null;
        });
    }
    return renewPromiseRef.current;
  }, [userManager, userStore, applyUser]);

  const endSession = useCallback(async () => {
    if (userManager) {
      await userManager.removeUser();
    }
    applyUser(null);
  }, [userManager, applyUser]);

  // One-time bootstrap: process the redirect callback or restore the stored
  // session, renewing it before reporting "authenticated" when it has expired.
  useEffect(() => {
    if (!userManager) {
      setLoading(false);
      return;
    }
    if (initializedRef.current) return;
    initializedRef.current = true;

    const bootstrap = async () => {
      try {
        let current: User | null;
        if (isAuthCallback(globalThis.location, redirectUri)) {
          current = await userManager.signinRedirectCallback();
          const state = current.state as { returnTo?: unknown } | undefined;
          setReturnTo(sanitizeReturnPath(state?.returnTo));
          globalThis.history.replaceState(globalThis.history.state, '', globalThis.location.pathname);
        } else {
          current = await userManager.getUser();
        }

        if (current && !isSessionUsable(current)) {
          const renewed = await renew();
          current = renewed ? await userManager.getUser() : null;
        }

        if (!current) {
          await userManager.removeUser();
        }
        applyUser(current);
      } catch (error) {
        console.error('OIDC session bootstrap failed:', error);
        await userManager.removeUser().catch(() => {});
        applyUser(null);
      } finally {
        setLoading(false);
      }
    };

    void bootstrap();
  }, [userManager, redirectUri, renew, applyUser]);

  useEffect(() => {
    if (!userManager) return;

    const onUserLoaded = (loaded: User) => applyUser(loaded);
    const onUserUnloaded = () => applyUser(null);

    // Keeps tabs in sync: another tab renewing or signing out rewrites the shared store.
    const onStorage = (event: StorageEvent) => {
      if (event.storageArea !== globalThis.localStorage || !event.key?.startsWith('oidc.user:')) return;
      userManager.getUser()
        .then(stored => applyUser(isSessionUsable(stored) ? stored : null))
        .catch(() => applyUser(null));
    };

    userManager.events.addUserLoaded(onUserLoaded);
    userManager.events.addUserUnloaded(onUserUnloaded);
    globalThis.addEventListener('storage', onStorage);
    authService.setOidcRenewHandler(renew);

    return () => {
      userManager.events.removeUserLoaded(onUserLoaded);
      userManager.events.removeUserUnloaded(onUserUnloaded);
      globalThis.removeEventListener('storage', onStorage);
      authService.setOidcRenewHandler(null);
    };
  }, [userManager, renew, applyUser]);

  useSessionRenewal({ user, renew, endSession });

  const login = useCallback(async (requestedPath?: string, options?: LoginOptions) => {
    if (!userManager) return;
    await userManager.signinRedirect({
      state: { returnTo: sanitizeReturnPath(requestedPath) },
      ...(options?.anotherAccount ? { prompt: 'login' } : {}),
    });
  }, [userManager]);

  const logout = useCallback(async () => {
    if (!userManager) return;
    authService.clearAuth();
    try {
      await userManager.signoutRedirect();
    } catch (error) {
      // A provider without end_session_endpoint cannot be signed out of. The local user is
      // already removed by then, so that is a completed logout. Anything else is reported.
      const endSessionEndpoint = await userManager.metadataService.getEndSessionEndpoint().catch(() => null);
      if (endSessionEndpoint !== undefined) throw error;
    }
  }, [userManager]);

  const isAuthenticated = isSessionUsable(user);

  const contextValue = useMemo(() => ({
    user,
    login,
    logout,
    renew,
    endSession,
    isAuthenticated,
    loading,
    returnTo,
    provider,
    providerName,
  }), [user, login, logout, renew, endSession, isAuthenticated, loading, returnTo, provider, providerName]);

  return (
    <OIDCContext.Provider value={contextValue}>
      {children}
    </OIDCContext.Provider>
  );
};
