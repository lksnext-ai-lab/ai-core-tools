import { afterEach, describe, expect, it, vi } from 'vitest';

import { configService } from '../../src/core/ConfigService';

type RuntimeGlobal = { __RUNTIME_CONFIG__?: Record<string, string> };

describe('ConfigService.getApiBaseUrl', () => {
  afterEach(() => {
    delete (globalThis as RuntimeGlobal).__RUNTIME_CONFIG__;
    vi.unstubAllEnvs();
  });

  it('prefers the build-time URL when the runtime placeholder is empty', () => {
    vi.stubEnv('VITE_API_BASE_URL', 'http://localhost:8020');
    (globalThis as RuntimeGlobal).__RUNTIME_CONFIG__ = { VITE_API_BASE_URL: '' };

    expect(configService.getApiBaseUrl()).toBe('http://localhost:8020');
  });

  it('falls back to VITE_API_URL', () => {
    vi.stubEnv('VITE_API_BASE_URL', '');
    vi.stubEnv('VITE_API_URL', 'http://localhost:8030');
    (globalThis as RuntimeGlobal).__RUNTIME_CONFIG__ = { VITE_API_BASE_URL: '' };

    expect(configService.getApiBaseUrl()).toBe('http://localhost:8030');
  });

  it('prefers the runtime URL over the build-time one', () => {
    vi.stubEnv('VITE_API_BASE_URL', 'http://localhost:8020');
    (globalThis as RuntimeGlobal).__RUNTIME_CONFIG__ = { VITE_API_BASE_URL: 'https://mattin.example.com' };

    expect(configService.getApiBaseUrl()).toBe('https://mattin.example.com');
  });
});
