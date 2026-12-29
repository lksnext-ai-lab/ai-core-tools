import React, { createContext, useContext, useState, useEffect, useMemo, useCallback, useRef } from 'react';
import type { ReactNode } from 'react';
import { authService, type CurrentUserPayload } from '../services/auth';
import { OIDCContext } from '../auth/OIDCProvider';
import { resolveCurrentUser } from '../auth/resolveCurrentUser';
import { clearPlatformChatbotStorage } from '../utils/platformChatbotStorage';
import { apiService } from '../services/api';
import { useAuthenticatedImage } from '../hooks/useAuthenticatedImage';

export interface User {
  user_id: number;
  email: string;
  name?: string;
  is_authenticated: boolean;
  is_admin?: boolean;
  is_omniadmin?: boolean;
  platform_role?: 'viewer' | 'editor' | 'admin';
  /** True for editors and admins; false for viewers */
  is_editor?: boolean;
  /** Version of the profile picture; null/absent = no picture (initials are shown). */
  avatar_updated_at?: string | null;
}

/**
 * `unavailable`: the backend could not be reached, so the session state is unknown.
 * `email_not_verified`: the local session was dropped because the identity provider has not
 * verified the email. Kept until a later sign-in, so the reason can be shown.
 */
export type SessionError = 'unavailable' | 'email_not_verified';

interface UserContextType {
  user: User | null;
  /** True until the backend has confirmed (or rejected) the session. */
  loading: boolean;
  sessionError: SessionError | null;
  /** Object URL of the current user's profile picture; null while absent or loading. */
  avatarUrl: string | null;
  setUser: (user: User | null) => void;
  logout: () => Promise<void>;
  refreshUser: () => Promise<void>;
}

const UserContext = createContext<UserContextType | undefined>(undefined);

export const useUser = () => {
  const context = useContext(UserContext);
  if (context === undefined) {
    throw new Error('useUser must be used within a UserProvider');
  }
  return context;
};

/** Like `useUser` but returns `undefined` outside a provider; for presentational use (e.g. an avatar) that can degrade. */
export const useOptionalUser = () => useContext(UserContext);

interface UserProviderProps {
  children: ReactNode;
}

function toUser(payload: CurrentUserPayload): User {
  return {
    user_id: payload.user_id,
    email: payload.email,
    name: payload.name,
    is_authenticated: true,
    is_admin: payload.is_admin ?? payload.is_omniadmin ?? false,
    is_omniadmin: payload.is_omniadmin ?? false,
    platform_role: payload.platform_role,
    is_editor: (payload.is_admin ?? false) || payload.platform_role !== 'viewer',
    avatar_updated_at: payload.avatar_updated_at ?? null,
  };
}

export const UserProvider: React.FC<UserProviderProps> = ({ children }) => {
  const [user, setUser] = useState<User | null>(null);
  const [resolving, setResolving] = useState(true);
  const [resolvedIdentity, setResolvedIdentity] = useState<string | null>(null);
  const [sessionError, setSessionError] = useState<SessionError | null>(null);
  const requestIdRef = useRef(0);
  // Concurrent refusals for an unverified email end the session only once.
  const emailRefusedRef = useRef(false);

  const oidcContext = useContext(OIDCContext);
  const isOidc = oidcContext !== undefined;
  const oidcLoading = oidcContext?.loading ?? false;
  const oidcAuthenticated = oidcContext?.isAuthenticated ?? false;
  // Keyed on the subject, not the User object, so token renewals don't re-resolve.
  const oidcSubject = oidcContext?.user?.profile.sub ?? null;
  const oidcRenew = oidcContext?.renew;
  const oidcEndSession = oidcContext?.endSession;
  const oidcLogout = oidcContext?.logout;
  // Identity the current `user` belongs to; a mismatch means it is still being resolved.
  const identity = isOidc ? `oidc:${oidcAuthenticated ? oidcSubject : 'anonymous'}` : 'local';

  const resolveUser = useCallback(async () => {
    const requestId = ++requestIdRef.current;
    setResolving(true);

    try {
      const result = await resolveCurrentUser({
        fetchCurrentUser: () => authService.fetchCurrentUser(),
        renewSession: () => (oidcRenew ? oidcRenew() : authService.refresh()),
      });
      if (requestId !== requestIdRef.current) return;

      if (result.status === 'ok') {
        emailRefusedRef.current = false;
        setUser(toUser(result.user));
        setSessionError(null);
        return;
      }

      setUser(null);
      if (result.status === 'unavailable') {
        setSessionError('unavailable');
        return;
      }
      if (result.status === 'email_not_verified') {
        emailRefusedRef.current = true;
      }
      setSessionError(result.status === 'email_not_verified' ? result.status : null);
      if (oidcEndSession) {
        // The IdP session exists but the backend refuses it, and renewing does not help.
        await oidcEndSession();
      }
    } finally {
      if (requestId === requestIdRef.current) {
        setResolving(false);
        setResolvedIdentity(identity);
      }
    }
  }, [oidcRenew, oidcEndSession, identity]);

  useEffect(() => {
    if (oidcLoading) return;

    if (isOidc && !oidcAuthenticated) {
      requestIdRef.current++;
      setUser(null);
      // Dropping the local session after an unverified email lands here: keep that reason.
      setSessionError((current) => (current === 'email_not_verified' ? current : null));
      setResolving(false);
      setResolvedIdentity(identity);
      return;
    }

    void resolveUser();
    return () => {
      requestIdRef.current++;
    };
  }, [isOidc, oidcLoading, oidcAuthenticated, identity, resolveUser]);

  useEffect(() => {
    return authService.onSessionExpired(() => {
      requestIdRef.current++;
      setUser(null);
      if (oidcEndSession) {
        void oidcEndSession();
      }
    });
  }, [oidcEndSession]);

  // A renewed token can come back with an unverified email, which any API call then reports.
  useEffect(() => {
    if (!oidcEndSession) return;
    return authService.onEmailNotVerified(() => {
      if (emailRefusedRef.current) return;
      emailRefusedRef.current = true;
      requestIdRef.current++;
      setUser(null);
      setSessionError('email_not_verified');
      void oidcEndSession();
    });
  }, [oidcEndSession]);

  const refreshUser = useCallback(() => resolveUser(), [resolveUser]);

  const avatarUrl = useAuthenticatedImage(
    user?.user_id ?? null,
    user?.avatar_updated_at,
    (version) => apiService.getMyAvatar(version),
  );

  const logout = useCallback(async () => {
    requestIdRef.current++;
    // Local per-user data must not outlive the session on a shared browser.
    clearPlatformChatbotStorage();
    if (oidcLogout) {
      await oidcLogout();
    } else {
      await authService.logout();
    }
    setUser(null);
  }, [oidcLogout]);

  const loading = oidcLoading || resolving || resolvedIdentity !== identity;

  const value: UserContextType = useMemo(
    () => ({
      user,
      loading,
      sessionError,
      avatarUrl,
      setUser,
      logout,
      refreshUser,
    }),
    [user, loading, sessionError, avatarUrl, logout, refreshUser],
  );

  return <UserContext.Provider value={value}>{children}</UserContext.Provider>;
};
