import { act, render, screen, waitFor } from '@testing-library/react';
import userEvent from '@testing-library/user-event';
import { I18nextProvider } from 'react-i18next';
import { MemoryRouter, Route, Routes } from 'react-router-dom';
import { afterEach, beforeEach, describe, expect, it, vi } from 'vitest';

import { AuthProvider, type AuthProps } from '../../src/auth/AuthConfig';
import { SessionGate } from '../../src/components/SessionGate';
import { DeploymentModeProvider } from '../../src/contexts/DeploymentModeContext';
import { UserProvider, useUser } from '../../src/contexts/UserContext';
import i18n, { type AppLanguage } from '../../src/i18n';
import AuthSuccessPage from '../../src/pages/AuthSuccessPage';
import LoginPage from '../../src/pages/LoginPage';
import { authService } from '../../src/services/auth';
import { fakeSession, idp, resetIdp, signIn } from './fakeOidc';

vi.mock('oidc-client-ts', async (importOriginal) => {
  const actual = await importOriginal<typeof import('oidc-client-ts')>();
  const { FakeUserManager } = await import('./fakeOidc');
  return { ...actual, UserManager: FakeUserManager };
});

vi.mock('../../src/themes/ThemeContext', () => ({ useTheme: () => ({ theme: { name: 'Mattin AI' } }) }));
// WebGL, not available in jsdom.
vi.mock('../../src/components/ui/AIRobot3D', () => ({ default: () => null }));

const UNVERIFIED_BODY = {
  detail: 'Your email address is not verified in the identity provider.',
  error_code: 'EMAIL_NOT_VERIFIED',
};

const me = { status: 200, body: {} as unknown };
/** Answer for every other API call. */
const api = { status: 200, body: {} as unknown };
let fetchMock: ReturnType<typeof vi.fn<typeof fetch>>;

const meCalls = () => fetchMock.mock.calls.filter(([url]) => String(url).endsWith('/internal/me')).length;

function answerMe(status: number, body: unknown) {
  me.status = status;
  me.body = body;
}

beforeEach(() => {
  resetIdp();
  idp.signinSilent.mockImplementation(async () => fakeSession());
  answerMe(200, { user_id: 7, email: 'ana@example.com', platform_role: 'editor' });
  api.status = 200;
  api.body = {};
  fetchMock = vi.fn<typeof fetch>(async (input) => {
    const url = String(input);
    let answer = api;
    if (url.endsWith('/internal/config')) answer = { status: 200, body: { auth_mode: 'oidc' } };
    else if (url.endsWith('/internal/me')) answer = me;
    return new Response(JSON.stringify(answer.body), {
      status: answer.status,
      headers: { 'Content-Type': 'application/json' },
    });
  });
  vi.stubGlobal('fetch', fetchMock);
});

afterEach(() => {
  vi.unstubAllGlobals();
  authService.clearAuth();
  window.history.replaceState(null, '', '/');
});

function authProps(overrides: Partial<NonNullable<AuthProps['oidc']>> = {}): AuthProps {
  return { enabled: true, oidc: { authority: 'https://idp.example.com', client_id: 'mattin', ...overrides } };
}

function SessionProbe() {
  const { user, sessionError } = useUser();
  return <output data-testid="session">{`${user?.email ?? 'anonymous'}|${sessionError ?? 'none'}`}</output>;
}

function renderApp(path: '/login' | '/auth/success' | '/apps', config: AuthProps = authProps()) {
  if (path === '/auth/success') {
    window.history.replaceState(null, '', '/auth/success?code=abc&state=xyz');
  }
  return render(
    <I18nextProvider i18n={i18n}>
      <AuthProvider config={config}>
        <UserProvider>
          <DeploymentModeProvider>
            <MemoryRouter initialEntries={[path]}>
              <Routes>
                <Route path="/login" element={<LoginPage />} />
                <Route path="/auth/success" element={<AuthSuccessPage />} />
                <Route path="/apps" element={<SessionGate>{() => <p>apps</p>}</SessionGate>} />
              </Routes>
            </MemoryRouter>
            <SessionProbe />
          </DeploymentModeProvider>
        </UserProvider>
      </AuthProvider>
    </I18nextProvider>,
  );
}

const session = () => screen.getByTestId('session').textContent;

const microsoftLogo = (button: HTMLElement) => button.querySelector('path[fill="#00A4EF"]');

const LABELS: Record<AppLanguage, { microsoft: string; sso: string; named: string }> = {
  en: {
    microsoft: 'Sign in with Microsoft',
    sso: 'Sign in with single sign-on',
    named: 'Sign in with Acme ID',
  },
  es: {
    microsoft: 'Iniciar sesión con Microsoft',
    sso: 'Acceder con inicio de sesión único',
    named: 'Iniciar sesión con Acme ID',
  },
  eu: {
    microsoft: 'Hasi saioa Microsoftekin',
    sso: 'Sartu saio-hasiera bakarraren bidez',
    named: 'Hasi saioa Acme ID bidez',
  },
};

describe.each(Object.entries(LABELS))('sign-in button in %s', (language, labels) => {
  beforeEach(async () => {
    await i18n.changeLanguage(language);
  });

  it.each([
    ['no provider setting', {}],
    ['entra', { provider: 'entra' as const }],
  ])('names Microsoft and shows its logo with %s', async (_case, settings) => {
    renderApp('/login', authProps(settings));

    const button = await screen.findByRole('button', { name: labels.microsoft });
    expect(microsoftLogo(button)).not.toBeNull();
  });

  it('shows a neutral text and icon for a generic provider', async () => {
    renderApp('/login', authProps({ provider: 'generic' }));

    const button = await screen.findByRole('button', { name: labels.sso });
    expect(microsoftLogo(button)).toBeNull();
    expect(button.querySelector('svg.lucide')).toHaveAttribute('aria-hidden', 'true');
  });

  it.each([
    ['generic', false],
    ['entra', true],
  ] as const)('shows the configured name for %s (Microsoft logo: %s)', async (provider, hasLogo) => {
    renderApp('/login', authProps({ provider, providerName: 'Acme ID' }));

    const button = await screen.findByRole('button', { name: labels.named });
    expect(microsoftLogo(button) !== null).toBe(hasLogo);
  });
});

describe('scopes requested from the identity provider', () => {
  const configured = { scope: 'openid email groups', audience: 'api://mattin' };

  it('sends the configured scope as written to a generic provider', async () => {
    renderApp('/login', authProps({ ...configured, provider: 'generic' }));
    await screen.findByRole('button', { name: LABELS.en.sso });

    expect(idp.settings.at(-1)?.scope).toBe('openid email groups');
  });

  it('keeps the Entra scopes without a provider setting', async () => {
    renderApp('/login', authProps(configured));
    await screen.findByRole('button', { name: LABELS.en.microsoft });

    expect(idp.settings.at(-1)?.scope).toBe('api://mattin/.default openid profile email offline_access');
  });
});

describe('unverified email', () => {
  const message = () => i18n.t('authSuccessPage.emailNotVerified');

  beforeEach(() => {
    idp.storedUser = fakeSession();
    answerMe(403, UNVERIFIED_BODY);
  });

  it('is explained on the callback page after the local session is dropped', async () => {
    renderApp('/auth/success');

    expect(await screen.findByText(message())).toBeInTheDocument();
    expect(session()).toBe('anonymous|email_not_verified');
    expect(idp.removeUser).toHaveBeenCalled();
    expect(authService.getOIDCToken()).toBeNull();
    expect(idp.signinSilent).not.toHaveBeenCalled();
    expect(meCalls()).toBe(1);
  });

  it('is explained on the login page until the button is pressed', async () => {
    idp.signinRedirect.mockReturnValue(new Promise(() => {}));
    const user = userEvent.setup();
    renderApp('/login');

    await waitFor(() => expect(screen.getByRole('alert')).toHaveTextContent(message()));
    expect(session()).toBe('anonymous|email_not_verified');
    expect(idp.removeUser).toHaveBeenCalled();
    expect(idp.signinSilent).not.toHaveBeenCalled();

    await user.click(screen.getByRole('button', { name: LABELS.en.microsoft }));

    expect(idp.signinRedirect).toHaveBeenCalledTimes(1);
    expect(idp.signinRedirect.mock.calls[0]?.[0]).not.toHaveProperty('prompt');
    expect(screen.getByRole('alert')).toBeEmptyDOMElement();
  });

  it.each([
    ['en', 'Use another account'],
    ['es', 'Usar otra cuenta'],
    ['eu', 'Erabili beste kontu bat'],
  ])('offers another account in %s, asking the provider for credentials', async (language, label) => {
    await i18n.changeLanguage(language);
    const user = userEvent.setup();
    renderApp('/login');

    await user.click(await screen.findByRole('button', { name: label }));

    expect(idp.signinRedirect).toHaveBeenCalledWith({ state: { returnTo: '/apps' }, prompt: 'login' });
  });

  it('leads from the callback page to the login page with both actions', async () => {
    const user = userEvent.setup();
    renderApp('/auth/success');
    await screen.findByText(message());

    await user.click(screen.getByRole('button', { name: 'Try again' }));

    expect(await screen.findByRole('button', { name: 'Use another account' })).toBeInTheDocument();
    expect(screen.getByRole('button', { name: LABELS.en.microsoft })).toBeInTheDocument();
    expect(screen.getByRole('alert')).toHaveTextContent(message());
  });

  it('reaches the login page from a protected route', async () => {
    renderApp('/apps');

    await waitFor(() => expect(screen.getByRole('alert')).toHaveTextContent(message()));
    expect(screen.queryByText('apps')).not.toBeInTheDocument();
  });

  it('is forgotten after a later successful sign-in', async () => {
    renderApp('/auth/success');
    await screen.findByText(message());

    answerMe(200, { user_id: 7, email: 'ana@example.com', platform_role: 'editor' });
    act(() => {
      signIn(fakeSession());
    });

    await waitFor(() => expect(session()).toBe('ana@example.com|none'));
  });
});

describe('email that becomes unverified during a session', () => {
  async function signedInOnLogin() {
    idp.storedUser = fakeSession();
    renderApp('/login');
    await waitFor(() => expect(session()).toBe('ana@example.com|none'));
    const { apiService } = await vi.importActual<typeof import('../../src/services/api')>('../../src/services/api');
    return apiService;
  }

  it('ends the local session once, however many calls are refused', async () => {
    const apiService = await signedInOnLogin();
    api.status = 403;
    api.body = UNVERIFIED_BODY;

    await act(async () => {
      await Promise.allSettled([apiService.getApps(), apiService.getApps(), apiService.getApps()]);
    });

    await waitFor(() => expect(session()).toBe('anonymous|email_not_verified'));
    expect(idp.removeUser).toHaveBeenCalledTimes(1);
    expect(authService.getOIDCToken()).toBeNull();
    expect(idp.signinSilent).not.toHaveBeenCalled();
  });

  it('keeps the session for any other 403', async () => {
    const apiService = await signedInOnLogin();
    api.status = 403;
    api.body = { detail: 'Insufficient role' };

    await act(async () => {
      await expect(apiService.getApps()).rejects.toMatchObject({ status: 403, message: 'Insufficient role' });
    });

    expect(session()).toBe('ana@example.com|none');
    expect(idp.removeUser).not.toHaveBeenCalled();
  });
});

describe('API calls refused for an unverified email', () => {
  type Api = typeof import('../../src/services/api')['apiService'];
  const file = () => new File(['x'], 'skill.zip');
  const calls: ReadonlyArray<readonly [string, (apiService: Api) => Promise<unknown>]> = [
    ['a JSON request', a => a.getApps()],
    ['an upload', a => a.importSkill(1, file())],
    ['an image request', a => a.getMyAvatar()],
    ['a download', a => a.downloadResource(1, 2, 3)],
    ['a media request', a => a.fetchPlaygroundMediaBlob(1, 2, 3, 'session')],
    [
      'the App Chat stream',
      a => a.streamAppChatMessage(
        1,
        { message: 'hi', selection: {} as Parameters<Api['streamAppChatMessage']>[1]['selection'] },
        { onEvent: () => {} },
      ),
    ],
    ['the marketplace stream', a => a.chatMarketplaceStream(1, 'hi', { onEvent: () => {} })],
    ['the platform chatbot stream', a => a.streamPlatformChatbotMessage('hi', 'session', { onEvent: () => {} })],
  ];

  it.each(calls)('are reported by %s', async (_name, call) => {
    const { apiService } = await vi.importActual<typeof import('../../src/services/api')>('../../src/services/api');
    const notify = vi.spyOn(authService, 'notifyEmailNotVerified');
    api.status = 403;
    api.body = UNVERIFIED_BODY;

    await expect(call(apiService)).rejects.toBeInstanceOf(Error);
    expect(notify).toHaveBeenCalledTimes(1);

    api.body = { detail: 'Forbidden' };
    await expect(call(apiService)).rejects.toBeInstanceOf(Error);
    expect(notify).toHaveBeenCalledTimes(1);
  });
});

describe('other refusals', () => {
  beforeEach(() => {
    idp.storedUser = fakeSession();
  });

  it('renews once and ends the session for a 403 without the code', async () => {
    answerMe(403, { detail: 'Account is deactivated' });
    renderApp('/auth/success');

    expect(await screen.findByText(i18n.t('authSuccessPage.authenticationFailed'))).toBeInTheDocument();
    expect(idp.signinSilent).toHaveBeenCalledTimes(1);
    expect(idp.removeUser).toHaveBeenCalled();
    expect(session()).toBe('anonymous|none');
  });

  it('reports an unavailable server on 503 and keeps the session', async () => {
    answerMe(503, { detail: 'Service temporarily unavailable, please retry shortly.' });
    renderApp('/auth/success');

    expect(await screen.findByText(i18n.t('authSuccessPage.serverUnavailable'))).toBeInTheDocument();
    expect(session()).toBe('anonymous|unavailable');
    expect(idp.signinSilent).not.toHaveBeenCalled();
    expect(idp.removeUser).not.toHaveBeenCalled();
    expect(authService.getOIDCToken()).toBe(idp.storedUser?.id_token);
  });

  it('offers a retry on a protected route on 503 and keeps the session', async () => {
    answerMe(503, {});
    renderApp('/apps');

    expect(await screen.findByRole('button', { name: 'Try again' })).toBeInTheDocument();
    expect(idp.removeUser).not.toHaveBeenCalled();
  });
});

describe('authService.fetchCurrentUser', () => {
  it.each([
    ['403 with the code', 403, JSON.stringify(UNVERIFIED_BODY), 'email_not_verified'],
    ['403 without a code', 403, JSON.stringify({ detail: 'Forbidden' }), 'unauthorized'],
    ['403 with another code', 403, JSON.stringify({ error_code: 'OTHER' }), 'unauthorized'],
    ['403 with a body that is not JSON', 403, '<html></html>', 'unauthorized'],
    ['403 with a null body', 403, 'null', 'unauthorized'],
    ['401', 401, JSON.stringify(UNVERIFIED_BODY), 'unauthorized'],
    ['503', 503, JSON.stringify({ detail: 'retry' }), 'unavailable'],
  ])('maps %s', async (_case, status, body, expected) => {
    fetchMock.mockResolvedValue(new Response(body, { status }));

    await expect(authService.fetchCurrentUser()).resolves.toEqual({ status: expected });
  });
});
