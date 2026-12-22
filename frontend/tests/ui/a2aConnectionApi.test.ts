import { afterEach, describe, expect, it, vi } from 'vitest';

type ActualApi = typeof import('../../src/services/api');

async function realApi() {
  // The shared setup replaces `apiService` with an in-memory mock; these tests need the real one.
  return await vi.importActual<ActualApi>('../../src/services/api');
}

function jsonResponse(body: unknown, status = 200, headers: Record<string, string> = {}): Response {
  return new Response(JSON.stringify(body), {
    status,
    headers: { 'Content-Type': 'application/json', ...headers },
  });
}

function lastCall(fetchMock: { mock: { calls: unknown[][] } }): { url: string; init: RequestInit } {
  const call = fetchMock.mock.calls[fetchMock.mock.calls.length - 1];
  return { url: String(call[0]), init: (call[1] ?? {}) as RequestInit };
}

describe('A2A connection API client', () => {
  afterEach(() => {
    vi.restoreAllMocks();
  });

  it.each([
    ['getA2AConnections', (a: ActualApi['apiService']) => a.getA2AConnections(7), '/internal/apps/7/a2a-connections/', 'GET'],
    ['getA2AConnection', (a: ActualApi['apiService']) => a.getA2AConnection(7, 3), '/internal/apps/7/a2a-connections/3', 'GET'],
    ['getA2AConnectionUsage', (a: ActualApi['apiService']) => a.getA2AConnectionUsage(7, 3), '/internal/apps/7/a2a-connections/3/usage', 'GET'],
    ['testA2AConnection', (a: ActualApi['apiService']) => a.testA2AConnection(7, 3), '/internal/apps/7/a2a-connections/3/test', 'POST'],
    ['refreshA2AConnection', (a: ActualApi['apiService']) => a.refreshA2AConnection(7, 3), '/internal/apps/7/a2a-connections/3/refresh', 'POST'],
    ['updateA2AConnection', (a: ActualApi['apiService']) => a.updateA2AConnection(7, 3, { name: 'x' }), '/internal/apps/7/a2a-connections/3', 'PUT'],
    ['createA2AConnection', (a: ActualApi['apiService']) => a.createA2AConnection(7, { name: 'x', card_url: 'https://a.example/card' }), '/internal/apps/7/a2a-connections/', 'POST'],
    ['discoverA2AConnection', (a: ActualApi['apiService']) => a.discoverA2AConnection(7, { card_url: 'https://a.example/card' }), '/internal/apps/7/a2a-connections/discover', 'POST'],
  ])('%s calls the right route', async (_name, call, path, method) => {
    const { apiService } = await realApi();
    const fetchMock = vi.spyOn(globalThis, 'fetch').mockResolvedValue(jsonResponse({}));
    await call(apiService);
    const { url, init } = lastCall(fetchMock);
    expect(url.endsWith(path)).toBe(true);
    expect((init.method ?? 'GET').toUpperCase()).toBe(method);
  });

  it('sends the request body as JSON', async () => {
    const { apiService } = await realApi();
    const fetchMock = vi.spyOn(globalThis, 'fetch').mockResolvedValue(jsonResponse({}));
    await apiService.discoverA2AConnection(1, {
      card_url: 'https://a.example/card',
      auth: { scheme: 'bearer', token: 's3cret' },
    });
    expect(JSON.parse(String(lastCall(fetchMock).init.body))).toEqual({
      card_url: 'https://a.example/card',
      auth: { scheme: 'bearer', token: 's3cret' },
    });
  });

  it('deletes with DELETE', async () => {
    const { apiService } = await realApi();
    const fetchMock = vi.spyOn(globalThis, 'fetch').mockResolvedValue(new Response(null, { status: 204 }));
    await apiService.deleteA2AConnection(1, 2);
    const { url, init } = lastCall(fetchMock);
    expect(url.endsWith('/internal/apps/1/a2a-connections/2')).toBe(true);
    expect(init.method).toBe('DELETE');
  });

  it('exports as a blob and imports with the conflict query', async () => {
    const { apiService } = await realApi();
    const fetchMock = vi
      .spyOn(globalThis, 'fetch')
      .mockResolvedValueOnce(new Response('{"a":1}', { status: 200 }))
      .mockResolvedValueOnce(jsonResponse({ success: true, message: 'ok' }, 201));
    const blob = await apiService.exportA2AConnection(1, 2);
    expect(await blob.text()).toBe('{"a":1}');
    expect(lastCall(fetchMock).url.endsWith('/internal/apps/1/a2a-connections/2/export')).toBe(true);

    const file = new File(['{}'], 'c.json', { type: 'application/json' });
    await apiService.importA2AConnection(1, file, 'rename', 'New name');
    const { url, init } = lastCall(fetchMock);
    expect(url).toContain('/internal/apps/1/a2a-connections/import?conflict_mode=rename&new_name=New%20name');
    expect(init.body).toBeInstanceOf(FormData);
    expect(init.method).toBe('POST');
    expect(init.credentials).toBe('include');
  });

  it('omits new_name from the import URL when none is given', async () => {
    const { apiService } = await realApi();
    const fetchMock = vi.spyOn(globalThis, 'fetch').mockResolvedValue(jsonResponse({ success: true, message: 'ok' }, 201));
    await apiService.importA2AConnection(1, new File(['{}'], 'c.json'), 'fail');
    const { url } = lastCall(fetchMock);
    expect(url).toContain('conflict_mode=fail');
    expect(url).not.toContain('new_name');
  });

  it('sends credentials on the export POST', async () => {
    const { apiService } = await realApi();
    const fetchMock = vi.spyOn(globalThis, 'fetch').mockResolvedValue(new Response('{}', { status: 200 }));
    await apiService.exportA2AConnection(1, 2);
    const { init } = lastCall(fetchMock);
    expect(init.method).toBe('POST');
    expect(init.credentials).toBe('include');
  });
});

describe('A2A error mapping', () => {
  afterEach(() => {
    vi.restoreAllMocks();
  });

  it.each([
    ['A2A_RPC_ORIGIN_NOT_CONFIRMED', 422],
    ['A2A_CONNECTION_CHANGED', 409],
    ['A2A_NAME_CONFLICT', 409],
    ['A2A_NOT_VERIFIED', 422],
  ])('surfaces %s as ApiError.errorCode', async (code, status) => {
    const { apiService, ApiError } = await realApi();
    vi.spyOn(globalThis, 'fetch').mockResolvedValue(jsonResponse({ detail: 'Fixed message.', error_code: code }, status));
    const error = await apiService.createA2AConnection(1, { name: 'x', card_url: 'https://a.example/card' }).catch((e: unknown) => e);
    expect(error).toBeInstanceOf(ApiError);
    const apiError = error as InstanceType<typeof ApiError>;
    expect(apiError.errorCode).toBe(code);
    expect(apiError.status).toBe(status);
    expect(apiError.message).toBe('Fixed message.');
  });

  it('keeps Retry-After on a rate-limited discover', async () => {
    const { apiService } = await realApi();
    vi.spyOn(globalThis, 'fetch').mockResolvedValue(
      jsonResponse({ detail: 'Too many requests', error_code: 'A2A_RATE_LIMITED' }, 429, { 'Retry-After': '17' }),
    );
    const error = await apiService.discoverA2AConnection(1, { card_url: 'https://a.example/card' }).catch((e: unknown) => e);
    const apiError = error as { status: number; errorCode?: string; retryAfterSeconds?: number };
    expect(apiError.status).toBe(429);
    expect(apiError.errorCode).toBe('A2A_RATE_LIMITED');
    expect(apiError.retryAfterSeconds).toBe(17);
  });

  it('surfaces the code on an export failure', async () => {
    const { apiService } = await realApi();
    vi.spyOn(globalThis, 'fetch').mockResolvedValue(jsonResponse({ detail: 'Not found', error_code: 'NOT_FOUND' }, 404));
    const error = await apiService.exportA2AConnection(1, 9).catch((e: unknown) => e);
    expect((error as { errorCode?: string }).errorCode).toBe('NOT_FOUND');
  });

  it('surfaces the code on an import failure', async () => {
    const { apiService } = await realApi();
    vi.spyOn(globalThis, 'fetch').mockResolvedValue(jsonResponse({ detail: 'The URL is not valid.', error_code: 'A2A_INVALID_URL' }, 400));
    const error = await apiService.importA2AConnection(1, new File(['{}'], 'c.json'), 'fail').catch((e: unknown) => e);
    expect((error as { errorCode?: string; status: number }).errorCode).toBe('A2A_INVALID_URL');
    expect((error as { status: number }).status).toBe(400);
  });

  it('ignores a non-numeric Retry-After', async () => {
    const { apiService } = await realApi();
    vi.spyOn(globalThis, 'fetch').mockResolvedValue(
      jsonResponse({ detail: 'Too many', error_code: 'A2A_RATE_LIMITED' }, 429, { 'Retry-After': 'abc' }),
    );
    const error = await apiService.testA2AConnection(1, 2).catch((e: unknown) => e);
    expect((error as { retryAfterSeconds?: number }).retryAfterSeconds).toBeUndefined();
  });

  it('leaves retryAfterSeconds and errorCode undefined when absent', async () => {
    const { apiService } = await realApi();
    vi.spyOn(globalThis, 'fetch').mockResolvedValue(new Response('oops', { status: 500 }));
    const error = await apiService.getA2AConnections(1).catch((e: unknown) => e);
    const apiError = error as { errorCode?: string; retryAfterSeconds?: number };
    expect(apiError.errorCode).toBeUndefined();
    expect(apiError.retryAfterSeconds).toBeUndefined();
  });
});
