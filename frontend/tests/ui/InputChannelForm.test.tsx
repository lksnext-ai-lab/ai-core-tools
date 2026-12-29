import { screen, waitFor, within } from '@testing-library/react';
import { axe } from 'vitest-axe';
import { beforeEach, describe, expect, it, vi } from 'vitest';

import InputChannelForm from '../../src/components/inputChannels/InputChannelForm';
import { ApiError } from '../../src/services/api';
import type { InputChannel, InputChannelAgentOption, InputChannelProvider } from '../../src/types/inputChannel';
import { apiMock } from './apiMock';
import { renderWithProviders, tr } from './testUtils';

const APP_ID = 7;
const BOT_APP = '11111111-2222-3333-4444-555555555555';
const OTHER_APP = '99999999-8888-7777-6666-555555555555';
const TENANT = 'aaaaaaaa-bbbb-cccc-dddd-eeeeeeeeeeee';
const ENDPOINT = 'https://mattin.example/public/v1/channels/abc/events';

const PROVIDER: InputChannelProvider = {
  key: 'teams_bot',
  name: 'Microsoft Teams bot',
  capabilities: {
    typing_indicator: true,
    max_reply_chars: 7000,
    reply_format: 'markdown',
    mention_required_in_shared: true,
    credential_bound_fields: ['bot_app_id'],
    connection_test_fields: ['app_type', 'bot_tenant_id'],
  },
  config: { public_config_schema: {}, credential_fields: [{ name: 'client_secret', required: true }] },
};

const AGENTS: InputChannelAgentOption[] = [
  { id: 2, name: 'Helper agent', tool_kinds: ['rag', 'mcp'] },
  { id: 3, name: 'Plain agent', tool_kinds: [] },
];

const CHANNEL: InputChannel = {
  id: 5,
  public_id: 'abc',
  name: 'Support line',
  provider_key: 'teams_bot',
  provider_name: 'Microsoft Teams bot',
  provider_supported: true,
  agent_id: 2,
  agent_name: 'Helper agent',
  enabled: true,
  reply_language: 'en',
  public_config: { app_type: 'single_tenant', bot_app_id: BOT_APP, bot_tenant_id: TENANT, allowed_tenant_ids: [TENANT] },
  has_credentials: true,
  messaging_endpoint_url: ENDPOINT,
  last_event_at: null,
  last_reply_at: null,
  last_error_code: null,
  last_error_at: null,
  warning_code: null,
  created_at: '2026-01-01T00:00:00Z',
  updated_at: '2026-01-01T00:00:00Z',
};

const SECRET = 'S3cr3t-value~';
const AXE_RULES = { rules: { 'color-contrast': { enabled: false }, region: { enabled: false } } };

function setup(channel?: InputChannel, providers: InputChannelProvider[] = [PROVIDER]) {
  apiMock.listInputChannelProviders.mockResolvedValue(providers as never);
  apiMock.listInputChannelAgentOptions.mockResolvedValue(AGENTS as never);
  const onSaved = vi.fn();
  const onCancel = vi.fn();
  const onStale = vi.fn();
  const view = renderWithProviders(
    <InputChannelForm appId={APP_ID} channel={channel} onSaved={onSaved} onCancel={onCancel} onStale={onStale} />,
  );
  return { ...view, onSaved, onCancel, onStale };
}

const escape = (text: string) => text.replaceAll(/[.*+?^${}()|[\]\\]/g, String.raw`\$&`);
const label = (key: string) => new RegExp(`^${escape(tr(key))}`);
const nameInput = () => screen.getByLabelText(label('inputChannels.form.name'), { selector: 'input' });
const agentSelect = () => screen.getByLabelText(label('inputChannels.form.agent'), { selector: 'select' });
const appIdInput = () => screen.getByLabelText(label('inputChannels.teamsBot.fields.botAppId'), { selector: 'input' });
const tenantInput = () => screen.getByLabelText(label('inputChannels.teamsBot.fields.botTenantId'), { selector: 'input' });
const secretInput = () => screen.queryByLabelText(/Client secret/, { selector: 'input' }) as HTMLInputElement | null;
const submit = (editing: boolean) => screen.getByRole('button', { name: tr(editing ? 'formActions.update' : 'formActions.create') });

async function ready(channel?: InputChannel, providers?: InputChannelProvider[]) {
  const result = setup(channel, providers);
  await screen.findByLabelText(label('inputChannels.form.name'), { selector: 'input' });
  return result;
}

async function fillValidCreate(user: ReturnType<typeof setup>['user']) {
  await user.type(nameInput(), 'Support line');
  await user.selectOptions(agentSelect(), '2');
  await user.type(appIdInput(), BOT_APP);
  await user.type(tenantInput(), TENANT);
  await user.type(secretInput() as HTMLInputElement, SECRET);
}

describe('Input channel form', () => {
  beforeEach(() => {
    vi.clearAllMocks();
  });

  describe('Teams bot create', () => {
    it('validates the GUIDs and requires the secret, announcing each problem on its field', async () => {
      const { user } = await ready();
      await user.type(appIdInput(), 'not-a-guid');
      await user.type(tenantInput(), 'also-bad');
      await user.click(submit(false));

      expect(apiMock.createInputChannel).not.toHaveBeenCalled();
      expect(nameInput()).toHaveAttribute('aria-invalid', 'true');
      expect(nameInput()).toHaveAccessibleDescription(tr('inputChannels.form.validation.nameRequired'));
      expect(appIdInput()).toHaveAttribute('aria-invalid', 'true');
      expect(appIdInput()).toHaveAccessibleDescription(tr('inputChannels.teamsBot.validation.guid'));
      expect(tenantInput()).toHaveAttribute('aria-invalid', 'true');
      expect(secretInput()).toHaveAttribute('aria-invalid', 'true');
      expect(secretInput()).toHaveAccessibleDescription(tr('inputChannels.teamsBot.validation.secretRequired'));
      // Focus goes to the first invalid field.
      expect(nameInput()).toHaveFocus();
    });

    it('requires at least one allowed tenant and rejects duplicates', async () => {
      const { user } = await ready();
      await fillValidCreate(user);
      // The allowed tenants followed the bot tenant; add a duplicate of it.
      await user.click(screen.getByRole('button', { name: tr('inputChannels.teamsBot.fields.addTenant') }));
      await user.type(screen.getByLabelText(tr('inputChannels.teamsBot.fields.allowedTenantN', { index: 2 })), TENANT.toUpperCase());
      await user.click(submit(false));
      expect(await screen.findByText(tr('inputChannels.teamsBot.validation.duplicate'))).toBeInTheDocument();
      expect(apiMock.createInputChannel).not.toHaveBeenCalled();
    });

    it('prefills the allowed tenants with the bot tenant', async () => {
      const { user } = await ready();
      await user.type(tenantInput(), TENANT);
      expect(screen.getByLabelText(tr('inputChannels.teamsBot.fields.allowedTenantN', { index: 1 }))).toHaveValue(TENANT);
    });

    it('sends the configuration and the secret, then shows the endpoint to copy', async () => {
      const spies = (['log', 'info', 'warn', 'error', 'debug'] as const).map((method) => vi.spyOn(console, method).mockImplementation(() => {}));
      apiMock.createInputChannel.mockResolvedValue({ ...CHANNEL } as never);
      const { user, onSaved } = await ready();
      await fillValidCreate(user);
      await user.click(submit(false));

      await waitFor(() => expect(apiMock.createInputChannel).toHaveBeenCalledTimes(1));
      expect(apiMock.createInputChannel).toHaveBeenCalledWith(APP_ID, {
        name: 'Support line',
        agent_id: 2,
        enabled: true,
        reply_language: 'en',
        provider_key: 'teams_bot',
        public_config: { app_type: 'single_tenant', bot_app_id: BOT_APP, bot_tenant_id: TENANT, allowed_tenant_ids: [TENANT] },
        credentials: { client_secret: SECRET },
      });
      expect(onSaved).toHaveBeenCalledWith(expect.objectContaining({ id: 5 }), 'create');
      expect(await screen.findByText(tr('inputChannels.form.created.title'))).toBeInTheDocument();
      expect(screen.getByDisplayValue(ENDPOINT)).toBeInTheDocument();
      // The secret input is gone with the form, and the secret reached nothing but the API call.
      expect(document.querySelector('input[type="password"]')).toBeNull();
      expect(JSON.stringify(onSaved.mock.calls)).not.toContain(SECRET);
      for (const spy of spies) expect(JSON.stringify(spy.mock.calls)).not.toContain(SECRET);
    });

    it('rejects a 600-character secret instead of silently truncating it', async () => {
      const { user } = await ready();
      await fillValidCreate(user);
      (secretInput() as HTMLInputElement).focus();
      await user.clear(secretInput() as HTMLInputElement);
      await user.paste('a'.repeat(600));
      expect(secretInput()).toHaveValue('a'.repeat(600));
      await user.click(submit(false));
      expect(secretInput()).toHaveAccessibleDescription(tr('inputChannels.teamsBot.validation.secretInvalid'));
      expect(apiMock.createInputChannel).not.toHaveBeenCalled();
    });

    it('keeps the secret input away from password managers', async () => {
      await ready();
      const input = secretInput() as HTMLInputElement;
      expect(input).toHaveAttribute('autocomplete', 'off');
      expect(input).toHaveAttribute('name', 'ic-provider-secret-client_secret');
      for (const attr of ['data-form-type', 'data-lpignore', 'data-1p-ignore', 'data-bwignore']) expect(input).toHaveAttribute(attr);
    });

    it('creates a multi tenant channel with no bot tenant and hides that field', async () => {
      apiMock.createInputChannel.mockResolvedValue({ ...CHANNEL } as never);
      const { user } = await ready();
      await user.selectOptions(screen.getByLabelText(label('inputChannels.teamsBot.fields.appType'), { selector: 'select' }), 'multi_tenant');
      expect(screen.queryByLabelText(label('inputChannels.teamsBot.fields.botTenantId'))).not.toBeInTheDocument();
      await user.type(nameInput(), 'Support line');
      await user.selectOptions(agentSelect(), '2');
      await user.type(appIdInput(), BOT_APP);
      await user.click(screen.getByRole('button', { name: tr('inputChannels.teamsBot.fields.addTenant') }));
      await user.type(screen.getByLabelText(tr('inputChannels.teamsBot.fields.allowedTenantN', { index: 1 })), TENANT);
      await user.type(secretInput() as HTMLInputElement, SECRET);
      await user.click(submit(false));
      await waitFor(() => expect(apiMock.createInputChannel).toHaveBeenCalledTimes(1));
      expect(apiMock.createInputChannel.mock.calls[0][1]).toMatchObject({
        public_config: { app_type: 'multi_tenant', bot_app_id: BOT_APP, bot_tenant_id: null, allowed_tenant_ids: [TENANT] },
      });
    });

    it('does not overwrite a customised allowed tenants list when the bot tenant changes', async () => {
      const { user } = await ready();
      await user.type(tenantInput(), TENANT);
      const row = screen.getByLabelText(tr('inputChannels.teamsBot.fields.allowedTenantN', { index: 1 }));
      await user.clear(row);
      await user.type(row, OTHER_APP);
      await user.clear(tenantInput());
      await user.type(tenantInput(), '77777777-8888-9999-aaaa-bbbbbbbbbbbb');
      expect(screen.getByLabelText(tr('inputChannels.teamsBot.fields.allowedTenantN', { index: 1 }))).toHaveValue(OTHER_APP);
    });

    it('translates a server failure and never shows its raw text', async () => {
      apiMock.createInputChannel.mockRejectedValue(new ApiError('boom: secret leaked', 400, undefined, 'INPUT_CHANNEL_CONNECTION_TEST_FAILED'));
      const { user } = await ready();
      await fillValidCreate(user);
      await user.click(submit(false));
      expect(await screen.findByText(tr('inputChannels.apiErrors.INPUT_CHANNEL_CONNECTION_TEST_FAILED'))).toBeInTheDocument();
      expect(screen.queryByText(/boom/)).not.toBeInTheDocument();
    });
  });

  describe('Teams bot edit and the write-only secret', () => {
    it('never pre-fills the secret: it shows "configured" and a replace button', async () => {
      await ready(CHANNEL);
      expect(screen.getByText(tr('inputChannels.secret.configured'))).toBeInTheDocument();
      expect(secretInput()).toBeNull();
      expect(document.querySelector('input[type="password"]')).toBeNull();
      expect(screen.getByRole('button', { name: tr('inputChannels.secret.replaceFor', { field: tr('inputChannels.teamsBot.fields.clientSecret') }) })).toBeInTheDocument();
    });

    it('does not send credentials when the secret is not replaced', async () => {
      apiMock.updateInputChannel.mockResolvedValue(CHANNEL as never);
      const { user, onSaved } = await ready(CHANNEL);
      await user.clear(nameInput());
      await user.type(nameInput(), 'Renamed');
      await user.click(submit(true));

      await waitFor(() => expect(apiMock.updateInputChannel).toHaveBeenCalledTimes(1));
      const [appId, channelId, body] = apiMock.updateInputChannel.mock.calls[0] as unknown as [number, number, Record<string, unknown>];
      expect([appId, channelId]).toEqual([APP_ID, 5]);
      expect(body).toEqual({ name: 'Renamed' });
      expect('credentials' in body).toBe(false);
      expect('public_config' in body).toBe(false);
      expect(onSaved).toHaveBeenCalledWith(expect.anything(), 'edit');
    });

    it('sends the secret only after choosing to replace it, and can go back to keeping it', async () => {
      apiMock.updateInputChannel.mockResolvedValue(CHANNEL as never);
      const { user } = await ready(CHANNEL);
      const field = tr('inputChannels.teamsBot.fields.clientSecret');
      await user.click(screen.getByRole('button', { name: tr('inputChannels.secret.replaceFor', { field }) }));
      expect(secretInput()).toHaveFocus();
      expect(secretInput()).toHaveValue('');

      await user.click(screen.getByRole('button', { name: tr('inputChannels.secret.keepFor', { field }) }));
      expect(secretInput()).toBeNull();
      await user.click(submit(true));
      await waitFor(() => expect(apiMock.updateInputChannel).toHaveBeenCalledTimes(1));
      expect(apiMock.updateInputChannel.mock.calls[0][2]).toEqual({});

      await user.click(screen.getByRole('button', { name: tr('inputChannels.secret.replaceFor', { field }) }));
      await user.type(secretInput() as HTMLInputElement, SECRET);
      await user.click(submit(true));
      await waitFor(() => expect(apiMock.updateInputChannel).toHaveBeenCalledTimes(2));
      expect(apiMock.updateInputChannel.mock.calls[1][2]).toEqual({ credentials: { client_secret: SECRET } });
    });

    it('asks for the secret when "replace" is chosen but nothing is typed', async () => {
      const { user } = await ready(CHANNEL);
      await user.click(screen.getByRole('button', { name: new RegExp(tr('inputChannels.secret.replace')) }));
      await user.click(submit(true));
      expect(apiMock.updateInputChannel).not.toHaveBeenCalled();
      expect(secretInput()).toHaveAccessibleDescription(tr('inputChannels.secret.required'));
    });

    it('requires the secret again when bot_app_id (a credential-bound field) changes', async () => {
      apiMock.updateInputChannel.mockResolvedValue(CHANNEL as never);
      const { user } = await ready(CHANNEL);
      expect(secretInput()).toBeNull();

      await user.clear(appIdInput());
      await user.type(appIdInput(), OTHER_APP);
      // The secret input appears, required, with the reason and a notice that saving tests the connection.
      expect(secretInput()).toBeRequired();
      expect(screen.getByText(tr('inputChannels.secret.reentry'))).toBeInTheDocument();
      expect(screen.getByText(tr('inputChannels.form.testOnSave'))).toBeInTheDocument();
      expect(screen.queryByRole('button', { name: new RegExp(tr('inputChannels.secret.keep')) })).not.toBeInTheDocument();

      await user.click(submit(true));
      expect(apiMock.updateInputChannel).not.toHaveBeenCalled();
      expect(secretInput()).toHaveAccessibleDescription(tr('inputChannels.teamsBot.validation.secretRequired'));
      expect(secretInput()).toHaveFocus();

      await user.type(secretInput() as HTMLInputElement, SECRET);
      await user.click(submit(true));
      await waitFor(() => expect(apiMock.updateInputChannel).toHaveBeenCalledTimes(1));
      expect(apiMock.updateInputChannel.mock.calls[0][2]).toEqual({
        public_config: { app_type: 'single_tenant', bot_app_id: OTHER_APP, bot_tenant_id: TENANT, allowed_tenant_ids: [TENANT] },
        credentials: { client_secret: SECRET },
      });
    });

    it('sends only public_config, and no credentials, when only the configuration changed', async () => {
      apiMock.updateInputChannel.mockResolvedValue(CHANNEL as never);
      const { user } = await ready(CHANNEL);
      await user.click(screen.getByRole('button', { name: tr('inputChannels.teamsBot.fields.addTenant') }));
      await user.type(screen.getByLabelText(tr('inputChannels.teamsBot.fields.allowedTenantN', { index: 2 })), OTHER_APP);
      await user.click(submit(true));
      await waitFor(() => expect(apiMock.updateInputChannel).toHaveBeenCalledTimes(1));
      expect(apiMock.updateInputChannel.mock.calls[0][2]).toEqual({
        public_config: { app_type: 'single_tenant', bot_app_id: BOT_APP, bot_tenant_id: TENANT, allowed_tenant_ids: [TENANT, OTHER_APP] },
      });
    });

    it('shows the test-on-save notice when the app type changes, without asking for the secret', async () => {
      const { user } = await ready(CHANNEL);
      expect(screen.queryByText(tr('inputChannels.form.testOnSave'))).not.toBeInTheDocument();
      await user.selectOptions(screen.getByLabelText(label('inputChannels.teamsBot.fields.appType'), { selector: 'select' }), 'multi_tenant');
      expect(screen.getByText(tr('inputChannels.form.testOnSave'))).toBeInTheDocument();
      expect(secretInput()).toBeNull();
    });

    it('keeps a stored tenant and unknown stored keys when switching to multi tenant', async () => {
      apiMock.updateInputChannel.mockResolvedValue(CHANNEL as never);
      const withExtra = { ...CHANNEL, public_config: { ...CHANNEL.public_config, future_option: 'x' } };
      const { user } = await ready(withExtra);
      await user.selectOptions(screen.getByLabelText(label('inputChannels.teamsBot.fields.appType'), { selector: 'select' }), 'multi_tenant');
      await user.click(submit(true));
      await waitFor(() => expect(apiMock.updateInputChannel).toHaveBeenCalledTimes(1));
      expect(apiMock.updateInputChannel.mock.calls[0][2]).toEqual({
        public_config: { app_type: 'multi_tenant', bot_app_id: BOT_APP, bot_tenant_id: TENANT, allowed_tenant_ids: [TENANT], future_option: 'x' },
      });
    });

    it('uses credential_bound_fields from the API, not a hardcoded field', async () => {
      const unbound: InputChannelProvider = {
        ...PROVIDER,
        capabilities: { ...PROVIDER.capabilities, credential_bound_fields: [], connection_test_fields: ['app_type', 'bot_tenant_id', 'bot_app_id'] },
      };
      apiMock.updateInputChannel.mockResolvedValue(CHANNEL as never);
      const { user } = await ready(CHANNEL, [unbound]);
      await user.clear(appIdInput());
      await user.type(appIdInput(), OTHER_APP);
      expect(secretInput()).toBeNull();
      // Still a field that needs a re-test, so the notice is shown.
      expect(screen.getByText(tr('inputChannels.form.testOnSave'))).toBeInTheDocument();
      await user.click(submit(true));
      await waitFor(() => expect(apiMock.updateInputChannel).toHaveBeenCalledTimes(1));
      expect('credentials' in (apiMock.updateInputChannel.mock.calls[0][2] as object)).toBe(false);
    });

    it('focuses the secret when the server asks for credentials', async () => {
      apiMock.updateInputChannel.mockRejectedValue(new ApiError('x', 400, undefined, 'INPUT_CHANNEL_CREDENTIALS_REQUIRED'));
      const { user } = await ready(CHANNEL);
      await user.clear(nameInput());
      await user.type(nameInput(), 'Renamed');
      await user.click(submit(true));
      expect(await screen.findByText(tr('inputChannels.apiErrors.INPUT_CHANNEL_CREDENTIALS_REQUIRED'))).toBeInTheDocument();
      await waitFor(() => expect(secretInput()).toHaveFocus());
    });

    it('asks the caller to reload when the channel changed meanwhile', async () => {
      apiMock.updateInputChannel.mockRejectedValue(new ApiError('x', 409, undefined, 'INPUT_CHANNEL_CHANGED'));
      const { user, onStale } = await ready(CHANNEL);
      await user.clear(nameInput());
      await user.type(nameInput(), 'Renamed');
      await user.click(submit(true));
      await waitFor(() => expect(onStale).toHaveBeenCalledWith(tr('inputChannels.apiErrors.INPUT_CHANNEL_CHANGED')));
    });
  });

  describe('unknown provider', () => {
    const UNKNOWN: InputChannel = { ...CHANNEL, provider_key: 'mystery', provider_name: 'Mystery', public_config: { x: 1 } };

    it('shows "not supported" and never the Teams form', async () => {
      await ready(UNKNOWN, [{ ...PROVIDER, key: 'mystery', name: 'Mystery' }]);
      expect(screen.getByText(tr('inputChannels.unsupportedProvider.title'))).toBeInTheDocument();
      expect(screen.queryByLabelText(label('inputChannels.teamsBot.fields.botAppId'))).not.toBeInTheDocument();
      expect(screen.queryByText(tr('inputChannels.teamsBot.fields.clientSecret'))).not.toBeInTheDocument();
    });

    it('still saves the generic fields without touching the provider configuration', async () => {
      apiMock.updateInputChannel.mockResolvedValue(UNKNOWN as never);
      const { user } = await ready(UNKNOWN, [{ ...PROVIDER, key: 'mystery', name: 'Mystery' }]);
      await user.click(screen.getByRole('checkbox', { name: tr('inputChannels.form.enabled') }));
      await user.click(submit(true));
      await waitFor(() => expect(apiMock.updateInputChannel).toHaveBeenCalledTimes(1));
      expect(apiMock.updateInputChannel.mock.calls[0][2]).toEqual({ enabled: false });
    });

    it('offers no way to create a channel of a provider this version has no form for', async () => {
      await ready(undefined, [{ ...PROVIDER, key: 'mystery', name: 'Mystery' }]);
      expect(screen.getByText(tr('inputChannels.form.noProviders'))).toBeInTheDocument();
      expect(screen.queryByRole('option', { name: 'Mystery' })).not.toBeInTheDocument();
      expect(submit(false)).toBeDisabled();
    });
  });

  describe('messaging endpoint', () => {
    it('copies the URL and announces it in a live region', async () => {
      const { user } = await ready(CHANNEL);
      expect(screen.getByDisplayValue(ENDPOINT)).toHaveAttribute('readonly');
      const status = screen.getAllByRole('status').find((el) => el.getAttribute('aria-live') === 'polite' && el.className.includes('min-h-4'));
      expect(status).toBeDefined();
      expect(status).toBeEmptyDOMElement();

      await user.click(screen.getByRole('button', { name: tr('inputChannels.endpoint.copyAria') }));
      expect(await navigator.clipboard.readText()).toBe(ENDPOINT);
      expect(status).toHaveTextContent(tr('inputChannels.endpoint.copied'));
    });

    it('announces a failed copy', async () => {
      const { user } = await ready(CHANNEL);
      vi.spyOn(navigator.clipboard, 'writeText').mockRejectedValue(new Error('denied'));
      await user.click(screen.getByRole('button', { name: tr('inputChannels.endpoint.copyAria') }));
      expect(await screen.findByText(tr('inputChannels.endpoint.copyFailed'))).toBeInTheDocument();
    });

    it('explains that the public URL is not configured instead of showing a URL', async () => {
      await ready({ ...CHANNEL, messaging_endpoint_url: null });
      expect(screen.getByText(tr('inputChannels.endpoint.unavailable'))).toBeInTheDocument();
      expect(screen.queryByRole('button', { name: tr('inputChannels.endpoint.copyAria') })).not.toBeInTheDocument();
    });
  });

  describe('connection test', () => {
    it.each([
      ['ok', 'inputChannels.testResult.ok'],
      ['invalid_credentials', 'inputChannels.testResult.invalid_credentials'],
      ['network_error', 'inputChannels.testResult.network_error'],
    ])('shows the translated result of status %s', async (status, key) => {
      apiMock.testInputChannel.mockResolvedValue({ status } as never);
      const { user } = await ready(CHANNEL);
      await user.click(screen.getByRole('button', { name: tr('inputChannels.actions.test') }));
      expect(await screen.findByText(tr(key))).toBeInTheDocument();
      expect(apiMock.testInputChannel).toHaveBeenCalledWith(APP_ID, 5);
    });

    it('translates a failed request by its code', async () => {
      apiMock.testInputChannel.mockRejectedValue(new ApiError('x', 429, undefined, 'INPUT_CHANNEL_RATE_LIMITED'));
      const { user } = await ready(CHANNEL);
      await user.click(screen.getByRole('button', { name: tr('inputChannels.actions.test') }));
      expect(await screen.findByText(tr('inputChannels.apiErrors.INPUT_CHANNEL_RATE_LIMITED'))).toBeInTheDocument();
    });

    it('is not offered before the channel exists', async () => {
      await ready();
      expect(screen.queryByRole('button', { name: tr('inputChannels.actions.test') })).not.toBeInTheDocument();
    });
  });

  describe('exposure notice', () => {
    it('lists the tools of the selected agent, billing, display names and the sender hint', async () => {
      const { user } = await ready();
      expect(screen.getByText(tr('inputChannels.exposure.selectAgent'))).toBeInTheDocument();

      await user.selectOptions(agentSelect(), '2');
      const tools = within(screen.getByRole('list', { name: tr('inputChannels.exposure.toolsListLabel') }));
      expect(tools.getByText(tr('inputChannels.exposure.toolKinds.rag'))).toBeInTheDocument();
      expect(tools.getByText(tr('inputChannels.exposure.toolKinds.mcp'))).toBeInTheDocument();
      expect(tools.queryByText(tr('inputChannels.exposure.toolKinds.a2a'))).not.toBeInTheDocument();
      expect(screen.getByText(tr('inputChannels.exposure.billing'))).toBeInTheDocument();
      expect(screen.getByText(tr('inputChannels.exposure.names'))).toBeInTheDocument();
      expect(screen.getByText(tr('inputChannels.exposure.hint'))).toBeInTheDocument();
      expect(tr('inputChannels.exposure.hint')).toMatch(/\[sender: /);
    });

    it('says so when the agent has no tools', async () => {
      const { user } = await ready();
      await user.selectOptions(agentSelect(), '3');
      expect(screen.getByText(tr('inputChannels.exposure.noTools', { agent: 'Plain agent' }))).toBeInTheDocument();
    });
  });

  describe('accessibility', () => {
    it('labels every control, reaches them by keyboard and has no axe violations (create)', async () => {
      const { user, container } = await ready();
      for (const input of container.querySelectorAll('input, select')) {
        expect(input).toHaveAccessibleName();
      }
      await user.tab();
      expect(nameInput()).toHaveFocus();
      await user.tab();
      expect(agentSelect()).toHaveFocus();
      expect(await axe(container, AXE_RULES)).toHaveNoViolations();
    });

    it('has no axe violations in edit mode, with the secret replace field open and with errors', async () => {
      const { user, container } = await ready(CHANNEL);
      expect(await axe(container, AXE_RULES)).toHaveNoViolations();
      await user.click(screen.getByRole('button', { name: new RegExp(tr('inputChannels.secret.replace')) }));
      await user.clear(nameInput());
      await user.click(submit(true));
      expect(await axe(container, AXE_RULES)).toHaveNoViolations();
    });

    it('lets the allowed tenants be added and removed with the keyboard, keeping focus sensible', async () => {
      const { user } = await ready(CHANNEL);
      const add = screen.getByRole('button', { name: tr('inputChannels.teamsBot.fields.addTenant') });
      add.focus();
      await user.keyboard('{Enter}');
      expect(screen.getByLabelText(tr('inputChannels.teamsBot.fields.allowedTenantN', { index: 2 }))).toHaveFocus();
      const remove = screen.getByRole('button', { name: tr('inputChannels.teamsBot.fields.removeTenant', { index: 2 }) });
      remove.focus();
      await user.keyboard('{Enter}');
      expect(screen.queryByLabelText(tr('inputChannels.teamsBot.fields.allowedTenantN', { index: 2 }))).not.toBeInTheDocument();
      expect(screen.getByRole('button', { name: tr('inputChannels.teamsBot.fields.addTenant') })).toHaveFocus();
    });
  });
});
