import { render, screen } from '@testing-library/react';
import { afterEach, beforeEach, describe, expect, it, vi } from 'vitest';

import devConfigSource from '../../public/config.js?raw';
import type { AppConfig } from '../../src/core/AppConfig';
import { getRuntimeConfig } from '../../src/core/runtimeConfig';
import { DeploymentModeProvider, useDeploymentMode } from '../../src/contexts/DeploymentModeContext';

const captured = vi.hoisted(() => ({ config: undefined as unknown }));

vi.mock('../../src/core/AppRoot', () => ({
  AppRoot: ({ config }: { readonly config: unknown }) => {
    captured.config = config;
    return null;
  },
}));

type RuntimeGlobal = { __RUNTIME_CONFIG__?: Record<string, string> };

function setRuntime(values: Record<string, string> | undefined) {
  (globalThis as RuntimeGlobal).__RUNTIME_CONFIG__ = values;
}

const OIDC_KEYS = [
  'VITE_OIDC_ENABLED',
  'VITE_OIDC_PROVIDER',
  'VITE_OIDC_PROVIDER_NAME',
  'VITE_OIDC_AUTHORITY',
  'VITE_OIDC_CLIENT_ID',
  'VITE_OIDC_SCOPE',
  'VITE_OIDC_AUDIENCE',
] as const;

beforeEach(() => {
  // A developer's frontend/.env must not change the results.
  OIDC_KEYS.forEach(key => vi.stubEnv(key, ''));
});

afterEach(() => {
  delete (globalThis as RuntimeGlobal).__RUNTIME_CONFIG__;
  vi.unstubAllEnvs();
});

describe('getRuntimeConfig', () => {
  beforeEach(() => vi.stubEnv('VITE_OIDC_AUTHORITY', 'https://env.example.com'));

  it('prefers the runtime value', () => {
    setRuntime({ VITE_OIDC_AUTHORITY: 'https://runtime.example.com' });
    expect(getRuntimeConfig('VITE_OIDC_AUTHORITY', 'fallback')).toBe('https://runtime.example.com');
  });

  it.each([
    ['there is no runtime configuration', undefined],
    ['the runtime entry is missing', {}],
    ['the runtime entry is empty', { VITE_OIDC_AUTHORITY: '' }],
    ['the runtime entry is blank', { VITE_OIDC_AUTHORITY: '   ' }],
  ])('uses the .env value when %s', (_case, runtime) => {
    setRuntime(runtime);
    expect(getRuntimeConfig('VITE_OIDC_AUTHORITY', 'fallback')).toBe('https://env.example.com');
  });

  it('uses the fallback when neither is set', () => {
    setRuntime({ VITE_OIDC_AUTHORITY: ' ' });
    vi.stubEnv('VITE_OIDC_AUTHORITY', '  ');
    expect(getRuntimeConfig('VITE_OIDC_AUTHORITY', 'fallback')).toBe('fallback');
    expect(getRuntimeConfig('VITE_OIDC_AUTHORITY')).toBe('');
  });
});

describe('the development config.js', () => {
  it('has no OIDC entry, so frontend/.env applies', () => {
    expect(devConfigSource).toContain('VITE_API_BASE_URL: ""');
    expect(devConfigSource).not.toMatch(/VITE_OIDC_/);
  });
});

describe('OIDC settings read only from .env', () => {
  beforeEach(() => {
    vi.stubEnv('VITE_OIDC_ENABLED', 'true');
    setRuntime({ VITE_API_BASE_URL: '' });
  });

  async function appAuthProps(): Promise<AppConfig['authProps']> {
    vi.resetModules();
    const { default: App } = await import('../../src/App');
    render(<App />);
    return (captured.config as AppConfig).authProps;
  }

  it('reach the app configuration', async () => {
    vi.stubEnv('VITE_OIDC_PROVIDER', 'Generic');
    vi.stubEnv('VITE_OIDC_PROVIDER_NAME', ' Acme ID ');
    vi.stubEnv('VITE_OIDC_AUTHORITY', 'https://idp.example.com/realms/mattin');
    vi.stubEnv('VITE_OIDC_CLIENT_ID', 'mattin-web');
    vi.stubEnv('VITE_OIDC_SCOPE', 'openid email');

    await expect(appAuthProps()).resolves.toEqual({
      enabled: true,
      oidc: {
        authority: 'https://idp.example.com/realms/mattin',
        client_id: 'mattin-web',
        callbackPath: '/auth/success',
        scope: 'openid email',
        audience: '',
        provider: 'generic',
        providerName: 'Acme ID',
      },
    });
  });

  it('default to Entra without a name', async () => {
    vi.stubEnv('VITE_OIDC_PROVIDER_NAME', '   ');

    const props = await appAuthProps();

    expect(props?.oidc?.provider).toBe('entra');
    expect(props?.oidc?.providerName).toBeUndefined();
    expect(props?.oidc?.scope).toBe('openid profile email');
  });

  it('make API requests carry the ID token', async () => {
    vi.resetModules();
    const { authService } = await import('../../src/services/auth');
    const { apiService } = await vi.importActual<typeof import('../../src/services/api')>('../../src/services/api');
    authService.setOIDCToken({ id_token: 'the-id-token' } as Parameters<typeof authService.setOIDCToken>[0]);
    const fetchMock = vi.spyOn(globalThis, 'fetch').mockResolvedValue(
      new Response('[]', { status: 200, headers: { 'Content-Type': 'application/json' } }),
    );

    await apiService.getA2AConnections(1);

    const init = fetchMock.mock.calls[0]?.[1];
    expect(init?.headers).toMatchObject({ Authorization: 'Bearer the-id-token' });
  });

  it('select OIDC when the backend does not answer', async () => {
    vi.spyOn(globalThis, 'fetch').mockRejectedValue(new TypeError('network'));
    function Probe() {
      return <p>mode: {useDeploymentMode().authMode}</p>;
    }

    render(<DeploymentModeProvider><Probe /></DeploymentModeProvider>);

    expect(await screen.findByText('mode: oidc')).toBeInTheDocument();
  });
});
