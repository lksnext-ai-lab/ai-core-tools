import { afterEach, describe, expect, it, vi } from 'vitest';

type ActualApi = typeof import('../../src/services/api');

async function realApi() {
  // The shared setup replaces `apiService` with an in-memory mock; these tests need the real one.
  return await vi.importActual<ActualApi>('../../src/services/api');
}

function jsonResponse(body: unknown, status = 200): Response {
  return new Response(JSON.stringify(body), { status, headers: { 'Content-Type': 'application/json' } });
}

function lastCall(fetchMock: { mock: { calls: unknown[][] } }): { url: string; init: RequestInit } {
  const call = fetchMock.mock.calls[fetchMock.mock.calls.length - 1];
  return { url: String(call[0]), init: (call[1] ?? {}) as RequestInit };
}

type Api = ActualApi['apiService'];

describe('input channel API client', () => {
  afterEach(() => {
    vi.restoreAllMocks();
  });

  it.each([
    ['listInputChannelProviders', (a: Api) => a.listInputChannelProviders(7), '/internal/apps/7/input-channel-providers', 'GET'],
    ['listInputChannels', (a: Api) => a.listInputChannels(7), '/internal/apps/7/input-channels', 'GET'],
    ['listInputChannelAgentOptions', (a: Api) => a.listInputChannelAgentOptions(7), '/internal/apps/7/input-channels/agent-options', 'GET'],
    ['getInputChannel', (a: Api) => a.getInputChannel(7, 3), '/internal/apps/7/input-channels/3', 'GET'],
    ['testInputChannel', (a: Api) => a.testInputChannel(7, 3), '/internal/apps/7/input-channels/3/test', 'POST'],
    ['updateInputChannel', (a: Api) => a.updateInputChannel(7, 3, { enabled: false }), '/internal/apps/7/input-channels/3', 'PATCH'],
    [
      'createInputChannel',
      (a: Api) => a.createInputChannel(7, { name: 'x', provider_key: 'p', agent_id: 1 }),
      '/internal/apps/7/input-channels',
      'POST',
    ],
  ])('%s calls the right route', async (_name, call, path, method) => {
    const { apiService } = await realApi();
    const fetchMock = vi.spyOn(globalThis, 'fetch').mockResolvedValue(jsonResponse({}));
    await call(apiService);
    const { url, init } = lastCall(fetchMock);
    expect(url.endsWith(path)).toBe(true);
    expect((init.method ?? 'GET').toUpperCase()).toBe(method);
  });

  it('sends the create and update bodies as JSON, credentials only when given', async () => {
    const { apiService } = await realApi();
    const fetchMock = vi.spyOn(globalThis, 'fetch').mockImplementation(() => Promise.resolve(jsonResponse({})));
    await apiService.createInputChannel(1, {
      name: 'Support',
      provider_key: 'p',
      agent_id: 4,
      credentials: { secret: 's3cret' },
    });
    expect(JSON.parse(String(lastCall(fetchMock).init.body))).toEqual({
      name: 'Support',
      provider_key: 'p',
      agent_id: 4,
      credentials: { secret: 's3cret' },
    });
    await apiService.updateInputChannel(1, 2, { name: 'Renamed' });
    expect(JSON.parse(String(lastCall(fetchMock).init.body))).toEqual({ name: 'Renamed' });
  });

  it('deletes with DELETE and accepts the empty 204 response', async () => {
    const { apiService } = await realApi();
    const fetchMock = vi.spyOn(globalThis, 'fetch').mockResolvedValue(new Response(null, { status: 204 }));
    await apiService.deleteInputChannel(1, 2);
    const { url, init } = lastCall(fetchMock);
    expect(url.endsWith('/internal/apps/1/input-channels/2')).toBe(true);
    expect(init.method).toBe('DELETE');
  });

  it('exposes the stable error code of a failed request', async () => {
    const { apiService, ApiError } = await realApi();
    vi.spyOn(globalThis, 'fetch').mockResolvedValue(
      jsonResponse({ detail: 'Input channels are disabled on this server.', error_code: 'INPUT_CHANNELS_DISABLED' }, 503),
    );
    const error = await apiService.listInputChannels(1).catch((err: unknown) => err);
    expect(error).toBeInstanceOf(ApiError);
    expect((error as InstanceType<typeof ApiError>).errorCode).toBe('INPUT_CHANNELS_DISABLED');
  });
});
