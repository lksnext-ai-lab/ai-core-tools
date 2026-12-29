import { expect, it, vi } from 'vitest';

it('hands the address with the provider answer to the page that opened the iframe', async () => {
  globalThis.history.replaceState(null, '', '/silent-renew.html?code=abc&state=xyz');
  const postMessage = vi.spyOn(globalThis.window.parent, 'postMessage').mockImplementation(() => undefined);

  await import('../../src/auth/silentRenew');

  await vi.waitFor(() => expect(postMessage).toHaveBeenCalledTimes(1));
  expect(postMessage).toHaveBeenCalledWith(
    expect.objectContaining({ source: 'oidc-client', url: `${globalThis.location.origin}/silent-renew.html?code=abc&state=xyz` }),
    globalThis.location.origin,
  );
});
