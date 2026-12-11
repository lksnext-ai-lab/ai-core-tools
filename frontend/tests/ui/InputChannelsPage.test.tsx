import { screen, waitFor, within } from '@testing-library/react';
import { Route, Routes } from 'react-router-dom';
import { toast } from 'sonner';
import { beforeEach, describe, expect, it, vi } from 'vitest';

import InputChannelsPage from '../../src/pages/settings/InputChannelsPage';
import { ApiError } from '../../src/services/api';
import type { InputChannel, InputChannelListResponse } from '../../src/types/inputChannel';
import { apiMock } from './apiMock';
import { renderWithProviders, tr } from './testUtils';

vi.mock('sonner', async (importOriginal) => {
  const actual = await importOriginal<typeof import('sonner')>();
  return { ...actual, toast: Object.assign(vi.fn(), { success: vi.fn(), error: vi.fn(), loading: vi.fn(() => 'id'), promise: vi.fn() }) };
});

const CHANNEL: InputChannel = {
  id: 5,
  public_id: 'abc',
  name: 'Support line',
  provider_key: 'known',
  provider_name: 'Known Provider',
  provider_supported: true,
  agent_id: 2,
  agent_name: 'Helper agent',
  enabled: true,
  reply_language: 'en',
  public_config: {},
  has_credentials: true,
  messaging_endpoint_url: 'https://mattin.example/public/v1/channels/abc/events',
  last_event_at: null,
  last_reply_at: null,
  last_error_code: null,
  last_error_at: null,
  warning_code: null,
  created_at: '2026-01-01T00:00:00Z',
  updated_at: '2026-01-01T00:00:00Z',
};

function makeList(items: InputChannel[], overrides: Partial<InputChannelListResponse> = {}): InputChannelListResponse {
  return { enabled: true, processing_available: true, items, ...overrides };
}

function setup(role: string, list: InputChannelListResponse | Error = makeList([CHANNEL])) {
  apiMock.getApp.mockResolvedValue({ app_id: 7, name: 'Demo', user_role: role } as never);
  if (list instanceof Error) apiMock.listInputChannels.mockRejectedValue(list);
  else apiMock.listInputChannels.mockResolvedValue(list as never);
  return renderWithProviders(
    <Routes>
      <Route path="/apps/:appId/settings/input-channels" element={<InputChannelsPage />} />
    </Routes>,
    { path: '/apps/7/settings/input-channels' },
  );
}

const rowLoaded = () => screen.findByText(CHANNEL.name);
const addButton = () => screen.queryByRole('button', { name: new RegExp(tr('inputChannels.addChannel')) });
const menuButton = () =>
  screen.queryByRole('button', { name: tr('inputChannels.actions.menuForChannel', { name: CHANNEL.name }) });

describe('Input channels page', () => {
  beforeEach(() => {
    vi.clearAllMocks();
  });

  it('renders the list: name, provider, agent and status', async () => {
    setup('administrator');
    await rowLoaded();
    expect(screen.getByText('Known Provider')).toBeInTheDocument();
    expect(screen.getByText('Helper agent')).toBeInTheDocument();
    expect(screen.getByText(tr('inputChannels.status.enabled'))).toBeInTheDocument();
    expect(apiMock.listInputChannels).toHaveBeenCalledWith(7);
  });

  it('shows the write controls to an administrator', async () => {
    setup('administrator');
    await rowLoaded();
    expect(addButton()).toBeInTheDocument();
    expect(menuButton()).toBeInTheDocument();
    expect(screen.queryByText(tr('readOnlyBanner.title'))).not.toBeInTheDocument();
  });

  it('is read-only for a viewer: no add, no row menu, a read-only banner', async () => {
    setup('viewer');
    await rowLoaded();
    expect(addButton()).not.toBeInTheDocument();
    expect(menuButton()).not.toBeInTheDocument();
    expect(screen.queryByRole('button', { name: tr('inputChannels.addFirstChannel') })).not.toBeInTheDocument();
    expect(screen.getByText(tr('readOnlyBanner.title'))).toBeInTheDocument();
  });

  it('is read-only for an editor too', async () => {
    setup('editor');
    await rowLoaded();
    expect(addButton()).not.toBeInTheDocument();
    expect(menuButton()).not.toBeInTheDocument();
  });

  it('shows the kill switch banner when input channels are turned off', async () => {
    setup('administrator', makeList([CHANNEL], { enabled: false }));
    expect(await screen.findByText(tr('inputChannels.disabled.title'))).toBeInTheDocument();
    expect(screen.queryByText(tr('inputChannels.processingUnavailable.title'))).not.toBeInTheDocument();
  });

  it('shows the processing unavailable banner', async () => {
    setup('administrator', makeList([CHANNEL], { processing_available: false }));
    expect(await screen.findByText(tr('inputChannels.processingUnavailable.title'))).toBeInTheDocument();
    expect(screen.queryByText(tr('inputChannels.disabled.title'))).not.toBeInTheDocument();
  });

  it('shows no banner on a healthy server', async () => {
    setup('administrator');
    await rowLoaded();
    expect(screen.queryByText(tr('inputChannels.disabled.title'))).not.toBeInTheDocument();
    expect(screen.queryByText(tr('inputChannels.processingUnavailable.title'))).not.toBeInTheDocument();
    expect(screen.queryByText(tr('inputChannels.publicUrlMissing.title'))).not.toBeInTheDocument();
  });

  it('asks to configure the public URL when the messaging endpoint is null', async () => {
    setup('administrator', makeList([{ ...CHANNEL, messaging_endpoint_url: null }]));
    expect(await screen.findByText(tr('inputChannels.publicUrlMissing.title'))).toBeInTheDocument();
    expect(screen.getByText(tr('inputChannels.publicUrlMissing.short'))).toBeInTheDocument();
  });

  it.each(['STUCK_EVENT', 'WORKFLOW_LOST', 'CONVERSATION_BUSY_TIMEOUT', 'CONVERSATION_BUSY', 'CREDENTIALS_REJECTED'])(
    'translates the last error %s',
    async (code) => {
      setup('administrator', makeList([{ ...CHANNEL, last_error_code: code, last_error_at: '2026-01-01T00:00:00Z' }]));
      await rowLoaded();
      const text = tr(`inputChannels.errors.${code}`);
      expect(text).not.toBe(`inputChannels.errors.${code}`);
      expect(screen.getByText(text)).toBeInTheDocument();
    },
  );

  it('falls back to a generic message for an unknown error code, never printing the code', async () => {
    setup('administrator', makeList([{ ...CHANNEL, last_error_code: 'SOMETHING_NEW' }]));
    await rowLoaded();
    expect(screen.getByText(tr('inputChannels.errors.UNKNOWN'))).toBeInTheDocument();
    expect(screen.queryByText(/SOMETHING_NEW/)).not.toBeInTheDocument();
  });

  it('shows the billing warning notice, with a generic one for unknown warning codes', async () => {
    const { unmount } = setup('viewer', makeList([{ ...CHANNEL, warning_code: 'BILLING_FALLBACK_OWNER' }]));
    expect(await screen.findByText(tr('inputChannels.warnings.BILLING_FALLBACK_OWNER'))).toBeInTheDocument();
    unmount();
    setup('viewer', makeList([{ ...CHANNEL, warning_code: 'FUTURE_WARNING' }]));
    expect(await screen.findByText(tr('inputChannels.warnings.UNKNOWN'))).toBeInTheDocument();
  });

  it('shows an unknown provider as not supported and restricts its actions', async () => {
    const { user } = setup(
      'administrator',
      makeList([{ ...CHANNEL, provider_key: 'gone', provider_name: null, provider_supported: false }]),
    );
    await rowLoaded();
    expect(screen.getByText(tr('inputChannels.unsupported'))).toBeInTheDocument();
    await user.click(menuButton()!);
    expect(await screen.findByRole('button', { name: tr('inputChannels.actions.edit') })).toBeDisabled();
    expect(screen.getByRole('button', { name: tr('inputChannels.actions.test') })).toBeDisabled();
    expect(screen.getByRole('button', { name: tr('inputChannels.actions.delete') })).toBeEnabled();
  });

  it('shows the empty state', async () => {
    setup('administrator', makeList([]));
    expect(await screen.findByText(tr('inputChannels.empty.title'))).toBeInTheDocument();
    expect(screen.getByRole('button', { name: tr('inputChannels.addFirstChannel') })).toBeInTheDocument();
  });

  it('shows the load error with a retry', async () => {
    const { user } = setup('administrator', new Error('boom'));
    expect(await screen.findByText('boom')).toBeInTheDocument();
    apiMock.listInputChannels.mockResolvedValue(makeList([CHANNEL]) as never);
    await user.click(screen.getByRole('button', { name: tr('inputChannels.retry') }));
    expect(await rowLoaded()).toBeInTheDocument();
    expect(screen.queryByText(tr('inputChannels.empty.title'))).not.toBeInTheDocument();
    expect(document.activeElement).not.toBe(document.body);
  });

  it('opens the channel form from the add button', async () => {
    apiMock.listInputChannelProviders.mockResolvedValue([] as never);
    apiMock.listInputChannelAgentOptions.mockResolvedValue([] as never);
    const { user } = setup('administrator');
    await rowLoaded();
    await user.click(addButton()!);
    const dialog = await screen.findByRole('dialog');
    expect(within(dialog).getByText(tr('inputChannels.createTitle'))).toBeInTheDocument();
    expect(await within(dialog).findByLabelText(new RegExp(`^${tr('inputChannels.form.name')}`), { selector: 'input' })).toBeInTheDocument();
  });

  it('edits a channel in the form, saves only what changed and closes it', async () => {
    apiMock.listInputChannelProviders.mockResolvedValue([] as never);
    apiMock.listInputChannelAgentOptions.mockResolvedValue([{ id: 2, name: 'Helper agent', tool_kinds: [] }] as never);
    apiMock.updateInputChannel.mockResolvedValue({ ...CHANNEL, name: 'Renamed' } as never);
    const { user } = setup('administrator');
    await rowLoaded();
    await user.click(menuButton()!);
    await user.click(await screen.findByRole('button', { name: tr('inputChannels.actions.edit') }));
    const dialog = await screen.findByRole('dialog');
    const name = await within(dialog).findByLabelText(new RegExp(`^${tr('inputChannels.form.name')}`), { selector: 'input' });
    expect(name).toHaveValue(CHANNEL.name);
    await user.clear(name);
    await user.type(name, 'Renamed');
    await user.click(within(dialog).getByRole('button', { name: tr('formActions.update') }));
    await waitFor(() => expect(apiMock.updateInputChannel).toHaveBeenCalledWith(7, 5, { name: 'Renamed' }));
    await waitFor(() => expect(screen.queryByRole('dialog')).not.toBeInTheDocument());
    expect(toast.success).toHaveBeenCalledWith(tr('inputChannels.savedToast'));
  });

  it('disables a channel from the row menu', async () => {
    apiMock.updateInputChannel.mockResolvedValue({ ...CHANNEL, enabled: false } as never);
    const { user } = setup('administrator');
    await rowLoaded();
    await user.click(menuButton()!);
    await user.click(await screen.findByRole('button', { name: tr('inputChannels.actions.disable') }));
    await waitFor(() => expect(apiMock.updateInputChannel).toHaveBeenCalledWith(7, 5, { enabled: false }));
  });

  it('turns the kill switch banner on when an action answers INPUT_CHANNELS_DISABLED', async () => {
    apiMock.updateInputChannel.mockRejectedValue(new ApiError('off', 503, undefined, 'INPUT_CHANNELS_DISABLED'));
    const { user } = setup('administrator', makeList([{ ...CHANNEL, enabled: false }]));
    await rowLoaded();
    await user.click(menuButton()!);
    await user.click(await screen.findByRole('button', { name: tr('inputChannels.actions.enable') }));
    expect(await screen.findByText(tr('inputChannels.disabled.title'))).toBeInTheDocument();
    expect(toast.error).toHaveBeenCalledWith(tr('inputChannels.apiErrors.INPUT_CHANNELS_DISABLED'));
  });
  it('disables Add, Enable and Test while the kill switch is off, but keeps Disable and Delete', async () => {
    const { user } = setup('administrator', makeList([CHANNEL, { ...CHANNEL, id: 6, name: 'Second', enabled: false }], { enabled: false }));
    await rowLoaded();
    expect(addButton()).toBeDisabled();
    await user.click(menuButton()!);
    expect(await screen.findByRole('button', { name: tr('inputChannels.actions.test') })).toBeDisabled();
    expect(screen.getByRole('button', { name: tr('inputChannels.actions.disable') })).toBeEnabled();
    expect(screen.getByRole('button', { name: tr('inputChannels.actions.delete') })).toBeEnabled();
    await user.keyboard('{Escape}');
    await user.click(screen.getByRole('button', { name: tr('inputChannels.actions.menuForChannel', { name: 'Second' }) }));
    expect(await screen.findByRole('button', { name: tr('inputChannels.actions.enable') })).toBeDisabled();
  });

  it.each([
    ['ok', 'success', 'inputChannels.testResult.ok'],
    ['invalid_credentials', 'error', 'inputChannels.testResult.invalid_credentials'],
    ['account_not_found', 'error', 'inputChannels.testResult.account_not_found'],
    ['network_error', 'error', 'inputChannels.testResult.network_error'],
    ['unsupported', 'error', 'inputChannels.testResult.unsupported'],
    ['something_new', 'error', 'inputChannels.testFailed'],
  ] as const)('reports the test status %s with a %s toast', async (status, kind, key) => {
    apiMock.testInputChannel.mockResolvedValue({ status } as never);
    const { user } = setup('administrator');
    await rowLoaded();
    await user.click(menuButton()!);
    await user.click(await screen.findByRole('button', { name: tr('inputChannels.actions.test') }));
    await waitFor(() => expect(toast[kind]).toHaveBeenCalledWith(tr(key), { id: 'id' }));
    expect(apiMock.testInputChannel).toHaveBeenCalledWith(7, 5);
  });

  it('reports a failed test request with the translated API error', async () => {
    apiMock.testInputChannel.mockRejectedValue(new ApiError('x', 429, undefined, 'INPUT_CHANNEL_RATE_LIMITED', 4));
    const { user } = setup('administrator');
    await rowLoaded();
    await user.click(menuButton()!);
    await user.click(await screen.findByRole('button', { name: tr('inputChannels.actions.test') }));
    await waitFor(() =>
      expect(toast.error).toHaveBeenCalledWith(tr('inputChannels.apiErrors.rateLimitedRetry', { count: 4 }), { id: 'id' }),
    );
  });

  it('reports an unexpected failure of the test request with the generic text', async () => {
    apiMock.testInputChannel.mockRejectedValue(new Error('boom'));
    const { user } = setup('administrator');
    await rowLoaded();
    await user.click(menuButton()!);
    await user.click(await screen.findByRole('button', { name: tr('inputChannels.actions.test') }));
    await waitFor(() => expect(toast.error).toHaveBeenCalledWith(tr('inputChannels.testFailed'), { id: 'id' }));
  });

  it('deletes after confirmation and reloads the list', async () => {
    apiMock.deleteInputChannel.mockResolvedValue(null as never);
    const { user } = setup('administrator');
    await rowLoaded();
    await user.click(menuButton()!);
    await user.click(await screen.findByRole('button', { name: tr('inputChannels.actions.delete') }));
    const dialog = await screen.findByRole('dialog');
    expect(within(dialog).getByText(tr('inputChannels.confirmDelete', { name: CHANNEL.name }))).toBeInTheDocument();
    apiMock.listInputChannels.mockResolvedValue(makeList([]) as never);
    await user.click(within(dialog).getByRole('button', { name: tr('delete') }));
    await waitFor(() => expect(apiMock.deleteInputChannel).toHaveBeenCalledWith(7, 5));
    await waitFor(() => expect(apiMock.listInputChannels).toHaveBeenCalledTimes(2));
    expect(await screen.findByText(tr('inputChannels.empty.title'))).toBeInTheDocument();
  });

  it('calls nothing when the delete confirmation is cancelled', async () => {
    const { user } = setup('administrator');
    await rowLoaded();
    await user.click(menuButton()!);
    await user.click(await screen.findByRole('button', { name: tr('inputChannels.actions.delete') }));
    const dialog = await screen.findByRole('dialog');
    await user.click(within(dialog).getByRole('button', { name: tr('cancel') }));
    await waitFor(() => expect(screen.queryByRole('dialog')).not.toBeInTheDocument());
    expect(apiMock.deleteInputChannel).not.toHaveBeenCalled();
    expect(apiMock.listInputChannels).toHaveBeenCalledTimes(1);
  });
});
