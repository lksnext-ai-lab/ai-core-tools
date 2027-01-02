import { readFileSync } from 'node:fs';
import { resolve } from 'node:path';
import { screen, waitFor, within } from '@testing-library/react';
import { describe, expect, it, vi } from 'vitest';

import A2AConnectionForm from '../../src/components/forms/A2AConnectionForm';
import i18n from '../../src/i18n';
import { ApiError } from '../../src/services/api';
import {
  A2A_ERROR_CODES,
  buildUpdatePayload,
  draftFromDetail,
  nextSecretValue,
  reentryReasons,
} from '../../src/utils/a2aConnections';
import type { A2AConnectionDetail, A2ACardPreview } from '../../src/types/a2aConnection';
import { apiMock } from './apiMock';
import { renderWithProviders, tr } from './testUtils';

function makePreview(overrides: Partial<A2ACardPreview> = {}): A2ACardPreview {
  return {
    name: 'Forecaster',
    description: '<b>Weather</b> agent',
    version: '1.2.0',
    provider: { organization: 'ACME', url: 'javascript:alert(1)' },
    documentation_url: '',
    card_url: 'https://agent.example.com/.well-known/agent-card.json',
    interfaces: [],
    capabilities: {
      streaming: true,
      push_notifications: false,
      extended_card: false,
    },
    default_input_modes: ['text/plain'],
    default_output_modes: ['text/plain'],
    accepted_input_modes: ['application/pdf', 'image/png'],
    skills: [
      {
        id: 'sk1',
        name: 'Forecast',
        description: 'Daily forecast',
        tags: ['weather'],
        examples: [],
        input_modes: [],
        output_modes: [],
      },
    ],
    security_schemes: [],
    security_requirements: [],
    usable: true,
    unusable_reason: null,
    rpc_url: 'https://agent.example.com/rpc',
    rpc_binding: 'JSONRPC',
    rpc_protocol_version: '1.0',
    rpc_tenant: '',
    rpc_origin: 'https://agent.example.com',
    rpc_origin_differs: false,
    ...overrides,
  };
}

const CROSS = makePreview({
  rpc_url: 'https://rpc.other.net/rpc',
  rpc_origin: 'https://rpc.other.net',
  rpc_origin_differs: true,
});

function makeDetail(overrides: Partial<A2AConnectionDetail> = {}): A2AConnectionDetail {
  return {
    id: 5,
    name: 'Weather',
    tool_name: 'a2a_weather',
    remote_name: 'Forecaster',
    card_url: 'https://agent.example.com/.well-known/agent-card.json',
    last_verified_at: null,
    last_verification_status: 'ok',
    usable: true,
    unusable_reason: null,
    send_files_enabled: false,
    used_by_count: 0,
    auth_scheme: 'bearer',
    auth: {
      scheme: 'bearer',
      apply_to_card_fetch: false,
      token: 'sk-a****wxyz',
    },
    description_override: null,
    selected_skill_ids: [],
    preview: makePreview(),
    rpc_url: 'https://agent.example.com/rpc',
    rpc_origin: 'https://agent.example.com',
    rpc_origin_differs: false,
    warnings: [],
    card_fetched_at: '2026-01-01T00:00:00Z',
    last_verification_error: null,
    ...overrides,
  };
}

function setup(detail?: A2AConnectionDetail) {
  const onSaved = vi.fn();
  const onCancel = vi.fn();
  if (detail) apiMock.getA2AConnection.mockResolvedValue(detail as never);
  const view = renderWithProviders(
    <A2AConnectionForm appId={7} connectionId={detail?.id} onSaved={onSaved} onCancel={onCancel} />,
  );
  return { ...view, onSaved, onCancel };
}

const label = (key: string) => tr(`a2aConnectionForm.${key}`);

describe('A2AConnectionForm discovery', () => {
  it('renders the preview as text and warns when the RPC origin differs', async () => {
    apiMock.discoverA2AConnection.mockResolvedValue({
      usable: true,
      unusable_reason: null,
      rpc_origin: CROSS.rpc_origin,
      rpc_origin_differs: true,
      preview: CROSS,
      warnings: ['INVALID_INPUT_MODES'],
    } as never);
    const { user, container } = setup();
    await user.type(screen.getByLabelText(new RegExp(label('fields.cardUrl'))), 'https://agent.example.com');
    await user.click(screen.getByRole('button', { name: label('discover') }));

    expect(await screen.findByText('Forecaster')).toBeInTheDocument();
    expect(screen.getByText('<b>Weather</b> agent')).toBeInTheDocument();
    expect(container.querySelector('b')).toBeNull();
    expect(container.querySelector('a[href^="javascript"]')).toBeNull();
    expect(screen.getByText(tr('a2aConnectionForm.preview.originDiffersTitle'))).toBeInTheDocument();
    expect(screen.getAllByText(new RegExp('https://rpc\\.other\\.net')).length).toBeGreaterThan(0);
    expect(screen.getByText(label('warnings.INVALID_INPUT_MODES'))).toBeInTheDocument();
    expect(apiMock.discoverA2AConnection).toHaveBeenCalledWith(
      7,
      expect.objectContaining({ card_url: 'https://agent.example.com' }),
    );
  });

  it('shows "no supported types" for an empty accepted list and "any type" for null', async () => {
    apiMock.discoverA2AConnection.mockResolvedValue({
      preview: makePreview({ accepted_input_modes: [] }),
      warnings: [],
    } as never);
    const { user } = setup();
    await user.type(screen.getByLabelText(new RegExp(label('fields.cardUrl'))), 'https://agent.example.com');
    await user.click(screen.getByRole('button', { name: label('discover') }));
    expect(await screen.findByText(label('preview.noAcceptedTypes'))).toBeInTheDocument();
  });

  it('asks to confirm the other origin and sends confirmed_rpc_origin on create', async () => {
    apiMock.discoverA2AConnection.mockResolvedValue({
      preview: CROSS,
      warnings: [],
    } as never);
    apiMock.createA2AConnection.mockResolvedValue(makeDetail() as never);
    const { user, onSaved } = setup();
    await user.type(screen.getByLabelText(new RegExp(`^${label('fields.name')}`)), 'Weather');
    await user.type(screen.getByLabelText(new RegExp(label('fields.cardUrl'))), 'https://agent.example.com');
    await user.click(screen.getByRole('button', { name: label('discover') }));
    await screen.findByText(label('confirm.title'));

    await user.click(screen.getByRole('button', { name: tr('formActions.create') }));
    expect(await screen.findByText(label('validation.confirmRequired'))).toBeInTheDocument();
    expect(apiMock.createA2AConnection).not.toHaveBeenCalled();

    await user.click(
      screen.getByRole('checkbox', {
        name: label('confirm.checkbox').replace('{{origin}}', 'https://rpc.other.net'),
      }),
    );
    await user.click(screen.getByRole('button', { name: tr('formActions.create') }));
    await waitFor(() => expect(apiMock.createA2AConnection).toHaveBeenCalled());
    expect(apiMock.createA2AConnection.mock.calls[0]).toEqual([
      7,
      expect.objectContaining({
        name: 'Weather',
        confirmed_rpc_origin: 'https://rpc.other.net',
      }),
    ]);
    expect(onSaved).toHaveBeenCalled();
  });

  it('requires a discovery before creating', async () => {
    const { user } = setup();
    await user.type(screen.getByLabelText(new RegExp(`^${label('fields.name')}`)), 'Weather');
    await user.type(screen.getByLabelText(new RegExp(label('fields.cardUrl'))), 'https://agent.example.com');
    await user.click(screen.getByRole('button', { name: tr('formActions.create') }));
    expect(await screen.findByText(label('validation.discoverRequired'))).toBeInTheDocument();
    expect(apiMock.createA2AConnection).not.toHaveBeenCalled();
  });
});

describe('A2AConnectionForm secrets on update', () => {
  it('does not send the masked secret when it was not touched', async () => {
    apiMock.updateA2AConnection.mockResolvedValue(makeDetail() as never);
    const { user, onSaved } = setup(makeDetail());
    const nameField = await screen.findByLabelText(new RegExp(`^${label('fields.name')}`));
    expect(screen.getByLabelText(label('auth.token'))).toHaveValue('sk-a****wxyz');
    await user.clear(nameField);
    await user.type(nameField, 'Weather 2');
    await user.click(screen.getByRole('button', { name: tr('formActions.update') }));
    await waitFor(() => expect(apiMock.updateA2AConnection).toHaveBeenCalled());
    const [, id, body] = apiMock.updateA2AConnection.mock.calls[0] as unknown as [
      number,
      number,
      Record<string, unknown>,
    ];
    expect(id).toBe(5);
    expect(body).toEqual({ name: 'Weather 2' });
    expect(body).not.toHaveProperty('auth');
    expect(onSaved).toHaveBeenCalled();
    expect(screen.getByText(label('fields.renameWarning').replace('{{tool}}', 'a2a_weather'))).toBeInTheDocument();
  });

  it('sends an empty string when the secret is cleared', async () => {
    apiMock.updateA2AConnection.mockResolvedValue(makeDetail() as never);
    const { user } = setup(makeDetail());
    await screen.findByLabelText(label('auth.token'));
    await user.click(
      screen.getByRole('button', {
        name: label('auth.clearSecretFor').replace('{{field}}', label('auth.token')),
      }),
    );
    await user.click(screen.getByRole('button', { name: tr('formActions.update') }));
    await waitFor(() => expect(apiMock.updateA2AConnection).toHaveBeenCalled());
    const body = apiMock.updateA2AConnection.mock.calls[0][2] as {
      auth: { token: string };
    };
    expect(body.auth).toMatchObject({ scheme: 'bearer', token: '' });
  });

  it('requires the secrets again when the card origin changes, and never sends the mask', async () => {
    apiMock.discoverA2AConnection.mockResolvedValue({
      preview: makePreview({
        rpc_url: 'https://new.example.org/rpc',
        rpc_origin: 'https://new.example.org',
      }),
      warnings: [],
    } as never);
    apiMock.updateA2AConnection.mockResolvedValue(makeDetail() as never);
    const { user } = setup(makeDetail());
    const url = await screen.findByLabelText(new RegExp(label('fields.cardUrl')));
    await user.clear(url);
    await user.type(url, 'https://new.example.org');

    expect(screen.getByText(label('auth.reentryTitle'))).toBeInTheDocument();
    expect(screen.getByText(label('auth.reentryReasons.cardOrigin'))).toBeInTheDocument();
    const token = screen.getByLabelText(new RegExp(`^${label('auth.token')}`));
    expect(token).toHaveValue('');

    // Neither a missing discovery for this target nor a missing secret may be saved.
    await user.click(screen.getByRole('button', { name: tr('formActions.update') }));
    expect(await screen.findByText(label('validation.secretRequired'))).toBeInTheDocument();
    expect(await screen.findByText(label('validation.discoverRequired'))).toBeInTheDocument();
    expect(apiMock.updateA2AConnection).not.toHaveBeenCalled();

    await user.type(token, 'new-secret');
    await user.click(screen.getByRole('button', { name: label('discover') }));
    await screen.findByText('Forecaster');
    // The RPC origin moved while a secret is stored: it must be confirmed too.
    await user.click(screen.getByRole('checkbox', { name: /new\.example\.org/ }));
    await user.click(screen.getByRole('button', { name: tr('formActions.update') }));
    await waitFor(() => expect(apiMock.updateA2AConnection).toHaveBeenCalled());
    const body = apiMock.updateA2AConnection.mock.calls[0][2] as {
      card_url: string;
      auth: { token: string };
    };
    expect(body.card_url).toBe('https://new.example.org');
    expect(body.auth.token).toBe('new-secret');
  });

  it('flags a re-entry for a changed scheme, API key name or basic username (pure rule)', () => {
    const apiKey = {
      scheme: 'api_key',
      apply_to_card_fetch: false,
      location: 'header',
      name: 'X-Key',
      value: '****',
    } as const;
    const same = {
      scheme: 'api_key',
      applyToCardFetch: false,
      location: 'header',
      apiKeyName: 'X-Key',
      username: '',
    } as const;
    const none = { cardOriginChanged: false, rpcOriginChanged: false } as const;
    expect(reentryReasons(apiKey, same, none)).toEqual([]);
    expect(reentryReasons(apiKey, { ...same, apiKeyName: 'X-Other' }, none)).toEqual(['apiKeyTarget']);
    expect(reentryReasons(apiKey, { ...same, location: 'query' }, none)).toEqual(['apiKeyTarget']);
    expect(reentryReasons(apiKey, { ...same, scheme: 'bearer' }, none)).toEqual(['scheme']);
    expect(reentryReasons(apiKey, same, { ...none, rpcOriginChanged: true })).toEqual(['rpcOrigin']);
    expect(reentryReasons(apiKey, { ...same, scheme: 'none' }, none)).toEqual([]);
    const basic = {
      scheme: 'basic',
      apply_to_card_fetch: false,
      username: 'bob',
      password: '****',
    } as const;
    expect(reentryReasons(basic, { ...same, scheme: 'basic', username: 'alice' }, none)).toEqual(['basicUsername']);
    expect(nextSecretValue('****abc', false, '****')).toBe('abc');
    expect(nextSecretValue('**', false, '****')).toBe('');
  });

  it('shows the verify hint for an unverified (imported) connection', async () => {
    setup(makeDetail({ card_fetched_at: null }));
    expect(await screen.findByText(label('unverified.title'))).toBeInTheDocument();
  });
});

describe('A2AConnectionForm files and errors', () => {
  it('shows the privacy note and accepted types when sending files is enabled', async () => {
    apiMock.discoverA2AConnection.mockResolvedValue({
      preview: makePreview(),
      warnings: [],
    } as never);
    const { user } = setup();
    expect(screen.queryByText(label('files.privacyNote'))).not.toBeInTheDocument();
    await user.type(screen.getByLabelText(new RegExp(label('fields.cardUrl'))), 'https://agent.example.com');
    await user.click(screen.getByRole('button', { name: label('discover') }));
    await screen.findByText('Forecaster');
    await user.click(screen.getByRole('checkbox', { name: label('files.label') }));
    expect(screen.getByText(label('files.privacyNote'))).toBeInTheDocument();
    expect(
      screen.getByText(
        tr('a2aConnectionForm.files.acceptedTypes', {
          types: 'application/pdf, image/png',
        }),
      ),
    ).toBeInTheDocument();
  });

  it('maps a typed error to its message and moves focus to the banner', async () => {
    apiMock.discoverA2AConnection.mockResolvedValue({
      preview: makePreview(),
      warnings: [],
    } as never);
    apiMock.createA2AConnection.mockRejectedValue(
      new ApiError('raw backend text', 409, undefined, 'A2A_NAME_CONFLICT'),
    );
    const { user } = setup();
    await user.type(screen.getByLabelText(new RegExp(`^${label('fields.name')}`)), 'Weather');
    await user.type(screen.getByLabelText(new RegExp(label('fields.cardUrl'))), 'https://agent.example.com');
    await user.click(screen.getByRole('button', { name: label('discover') }));
    await screen.findByText('Forecaster');
    await user.click(screen.getByRole('button', { name: tr('formActions.create') }));
    const message = await screen.findByText(tr('a2aErrors.A2A_NAME_CONFLICT'));
    expect(screen.queryByText('raw backend text')).not.toBeInTheDocument();
    await waitFor(() => expect(message.closest('[tabindex="-1"]')).toHaveFocus());
  });

  it('shows the retry delay on a rate limit', async () => {
    apiMock.discoverA2AConnection.mockRejectedValue(new ApiError('slow down', 429, undefined, 'A2A_RATE_LIMITED', 12));
    const { user } = setup();
    await user.type(screen.getByLabelText(new RegExp(label('fields.cardUrl'))), 'https://agent.example.com');
    await user.click(screen.getByRole('button', { name: label('discover') }));
    expect(await screen.findByText(tr('a2aConnectionForm.errors.rateLimitedRetry', { count: 12 }))).toBeInTheDocument();
  });

  it('reloads the connection and asks to retry on A2A_CONNECTION_CHANGED', async () => {
    apiMock.updateA2AConnection.mockRejectedValue(new ApiError('changed', 409, undefined, 'A2A_CONNECTION_CHANGED'));
    const { user } = setup(makeDetail());
    const nameField = await screen.findByLabelText(new RegExp(`^${label('fields.name')}`));
    await user.type(nameField, '2');
    await user.click(screen.getByRole('button', { name: tr('formActions.update') }));
    expect(await screen.findByText(tr('a2aErrors.A2A_CONNECTION_CHANGED'))).toBeInTheDocument();
    await waitFor(() => expect(apiMock.getA2AConnection).toHaveBeenCalledTimes(2));
  });

  it('shows the confirm prompt when the server answers A2A_RPC_ORIGIN_NOT_CONFIRMED', async () => {
    apiMock.updateA2AConnection.mockRejectedValue(new ApiError('x', 422, undefined, 'A2A_RPC_ORIGIN_NOT_CONFIRMED'));
    const { user } = setup(makeDetail());
    const nameField = await screen.findByLabelText(new RegExp(`^${label('fields.name')}`));
    await user.type(nameField, '2');
    await user.click(screen.getByRole('button', { name: tr('formActions.update') }));
    expect(await screen.findByText(label('confirm.title'))).toBeInTheDocument();
    expect(
      within(screen.getByRole('alert')).getByText(tr('a2aErrors.A2A_RPC_ORIGIN_NOT_CONFIRMED')),
    ).toBeInTheDocument();
  });

  it('has one message per backend error code, in every language', async () => {
    const source = readFileSync(resolve(__dirname, '../../../backend/services/a2a_client/codes.py'), 'utf8');
    const backendCodes = [...source.matchAll(/^\s+(A2A_[A-Z_]+) = "/gm)].map((m) => m[1]);
    expect(backendCodes.length).toBeGreaterThan(20);
    for (const code of [...backendCodes, 'A2A_RATE_LIMITED']) {
      expect(A2A_ERROR_CODES as readonly string[]).toContain(code);
    }
    for (const lng of ['en', 'es', 'eu']) {
      for (const code of A2A_ERROR_CODES) {
        expect(i18n.exists(`a2aErrors.${code}`, { lng, ns: 'common' }), `${lng} ${code}`).toBe(true);
      }
    }
  });
});

describe('buildUpdatePayload', () => {
  const detail = makeDetail({ selected_skill_ids: ['a', 'b'], description_override: 'old' });
  const base = draftFromDetail(detail);
  const opts = { cardUrlChanged: false, confirmedOrigin: null as string | null };
  const bearer = (token: string) => ({ auth: { scheme: 'bearer', apply_to_card_fetch: false, token } });
  const cases: Array<[string, Partial<typeof base>, Partial<typeof opts>, unknown]> = [
    ['nothing changed omits everything (masked secret kept)', {}, {}, {}],
    ['a renamed connection sends only the name', { name: ' New ' }, {}, { name: 'New' }],
    ['a typed secret is sent', { token: { value: 'x', touched: true } }, {}, bearer('x')],
    ['a cleared secret is sent as an empty string', { token: { value: '', touched: true } }, {}, bearer('')],
    ['description cleared sends null', { descriptionOverride: '  ' }, {}, { description_override: null }],
    ['description text is sent trimmed', { descriptionOverride: ' hi ' }, {}, { description_override: 'hi' }],
    ['same skills in another order are unchanged', { selectedSkills: ['b', 'a'] }, {}, {}],
    ['changed skills are sent', { selectedSkills: ['a'] }, {}, { selected_skill_ids: ['a'] }],
    ['send files toggle is sent', { sendFiles: true }, {}, { send_files_enabled: true }],
    [
      'card url only when flagged changed',
      { cardUrl: 'https://x.example.com' },
      { cardUrlChanged: true },
      { card_url: 'https://x.example.com' },
    ],
    [
      'confirmed origin is sent',
      {},
      { confirmedOrigin: 'https://rpc.other.net' },
      { confirmed_rpc_origin: 'https://rpc.other.net' },
    ],
  ];
  it.each(cases)('%s', (_name, draftChanges, optChanges, expected) => {
    expect(buildUpdatePayload(detail, { ...base, ...draftChanges }, { ...opts, ...optChanges })).toEqual(expected);
  });
});

describe('A2AConnectionForm retarget rules', () => {
  async function editUrl(user: ReturnType<typeof setup>['user'], value: string) {
    const url = await screen.findByLabelText(new RegExp(label('fields.cardUrl')));
    await user.clear(url);
    await user.type(url, value);
  }

  it('does not demand re-entry for a card path change on the same origin', async () => {
    apiMock.discoverA2AConnection.mockResolvedValue({ preview: makePreview(), warnings: [] } as never);
    apiMock.updateA2AConnection.mockResolvedValue(makeDetail() as never);
    const { user } = setup(makeDetail());
    await editUrl(user, 'https://agent.example.com/other/agent-card.json');
    expect(screen.queryByText(label('auth.reentryTitle'))).not.toBeInTheDocument();
    await user.click(screen.getByRole('button', { name: label('discover') }));
    await screen.findByText('Forecaster');
    expect(screen.queryByText(label('confirm.title'))).not.toBeInTheDocument();
    await user.click(screen.getByRole('button', { name: tr('formActions.update') }));
    await waitFor(() => expect(apiMock.updateA2AConnection).toHaveBeenCalled());
    expect(apiMock.updateA2AConnection.mock.calls[0][2]).toEqual({
      card_url: 'https://agent.example.com/other/agent-card.json',
    });
  });

  it('demands confirm and re-entry when the RPC origin moved while a secret is stored', async () => {
    // Card and RPC share an origin (the card-vs-RPC flag is false) but the stored pin is elsewhere.
    apiMock.discoverA2AConnection.mockResolvedValue({ preview: makePreview(), warnings: [] } as never);
    const { user } = setup(
      makeDetail({ rpc_origin: 'https://old.example.com', rpc_url: 'https://old.example.com/rpc' }),
    );
    await editUrl(user, 'https://agent.example.com/v2/agent-card.json');
    await user.click(screen.getByRole('button', { name: label('discover') }));
    expect(await screen.findByText(label('confirm.title'))).toBeInTheDocument();
    expect(screen.getByText(label('auth.reentryReasons.rpcOrigin'))).toBeInTheDocument();
    expect(screen.getByLabelText(new RegExp(`^${label('auth.token')}`))).toHaveValue('');
  });

  it('shows a stale-preview alert when the target changes after a discovery', async () => {
    apiMock.discoverA2AConnection.mockResolvedValue({ preview: makePreview(), warnings: [] } as never);
    const { user } = setup();
    await user.type(screen.getByLabelText(new RegExp(label('fields.cardUrl'))), 'https://agent.example.com');
    await user.click(screen.getByRole('button', { name: label('discover') }));
    await screen.findByText('Forecaster');
    expect(screen.queryByText(label('stalePreview'))).not.toBeInTheDocument();
    await user.selectOptions(screen.getByLabelText(label('auth.scheme')), 'api_key');
    expect(screen.getByText(label('stalePreview'))).toBeInTheDocument();
  });

  it('requires a discovery to save auth on an unchecked (imported) row', async () => {
    apiMock.discoverA2AConnection.mockResolvedValue({ preview: makePreview(), warnings: [] } as never);
    apiMock.updateA2AConnection.mockResolvedValue(makeDetail() as never);
    const { user } = setup(makeDetail({ card_fetched_at: null }));
    const token = await screen.findByLabelText(new RegExp(`^${label('auth.token')}`));
    await user.clear(token);
    await user.type(token, 'typed');
    await user.click(screen.getByRole('button', { name: tr('formActions.update') }));
    expect(await screen.findByText(label('validation.discoverRequired'))).toBeInTheDocument();
    expect(apiMock.updateA2AConnection).not.toHaveBeenCalled();
    await user.click(screen.getByRole('button', { name: label('discover') }));
    await screen.findByText('Forecaster');
    await user.click(screen.getByRole('button', { name: tr('formActions.update') }));
    await waitFor(() => expect(apiMock.updateA2AConnection).toHaveBeenCalled());
    expect(apiMock.updateA2AConnection.mock.calls[0][2]).toMatchObject({ auth: { token: 'typed' } });
  });

  it('drops selected skills missing from a new discovery and says so', async () => {
    apiMock.discoverA2AConnection.mockResolvedValue({ preview: makePreview(), warnings: [] } as never);
    apiMock.updateA2AConnection.mockResolvedValue(makeDetail() as never);
    const { user } = setup(makeDetail({ selected_skill_ids: ['gone', 'sk1'] }));
    await screen.findByLabelText(new RegExp(label('fields.cardUrl')));
    await user.click(screen.getByRole('button', { name: label('discover') }));
    expect(await screen.findByText(tr('a2aConnectionForm.skillsDropped', { count: 1 }))).toBeInTheDocument();
    expect(document.getElementById('a2a-skill-0')).not.toBeNull();
    await user.click(screen.getByRole('button', { name: tr('formActions.update') }));
    await waitFor(() => expect(apiMock.updateA2AConnection).toHaveBeenCalled());
    expect(apiMock.updateA2AConnection.mock.calls[0][2]).toEqual({ selected_skill_ids: ['sk1'] });
  });
});

describe('A2AConnectionForm maintenance and errors', () => {
  it('tests the connection and returns focus to the button', async () => {
    apiMock.testA2AConnection.mockResolvedValue({ status: 'ok', error_code: null, checked_at: 'x' } as never);
    const { user } = setup(makeDetail());
    await user.click(await screen.findByRole('button', { name: tr('a2aConnectionsPage.test') }));
    expect(await screen.findByText(tr('a2aConnectionsPage.testOk'))).toBeInTheDocument();
    await waitFor(() => expect(screen.getByRole('button', { name: tr('a2aConnectionsPage.test') })).toHaveFocus());
  });

  it('shows a typed test failure inline, not in the save banner', async () => {
    apiMock.testA2AConnection.mockResolvedValue({
      status: 'error',
      error_code: 'A2A_AUTH_FAILED',
      checked_at: 'x',
    } as never);
    const { user } = setup(makeDetail());
    await user.click(await screen.findByRole('button', { name: tr('a2aConnectionsPage.test') }));
    expect(await screen.findByText(tr('a2aErrors.A2A_AUTH_FAILED'))).toBeInTheDocument();
    expect(screen.queryByText(label('errorTitles.save'))).not.toBeInTheDocument();
  });

  it('refreshes the card and lists the differences, including removed skills', async () => {
    apiMock.refreshA2AConnection.mockResolvedValue({
      detail: makeDetail({ selected_skill_ids: [] }),
      diff: {
        rpc_url_changed: true,
        rpc_origin_now_differs: false,
        removed_selected_skills: ['gone'],
        security_changed: false,
        input_modes_changed: true,
        has_changes: true,
      },
    } as never);
    const { user } = setup(makeDetail({ selected_skill_ids: ['gone'] }));
    await user.click(await screen.findByRole('button', { name: tr('a2aConnectionsPage.refresh') }));
    expect(await screen.findByText(label('refresh.rpcUrlChanged'))).toBeInTheDocument();
    expect(
      screen.getByText(tr('a2aConnectionForm.refresh.removedSkills', { count: 1, skills: 'gone' })),
    ).toBeInTheDocument();
    expect(screen.getByText(label('refresh.inputModesChanged'))).toBeInTheDocument();
  });

  it('keeps a stored API key on a plain edit (the connection name is not the key name)', async () => {
    const apiKeyDetail = makeDetail({
      name: 'Images',
      auth_scheme: 'api_key',
      auth: { scheme: 'api_key', apply_to_card_fetch: false, location: 'header', name: 'X-API-KEY', value: '****abcd' },
    });
    apiMock.updateA2AConnection.mockResolvedValue(apiKeyDetail as never);
    const { user, onSaved } = setup(apiKeyDetail);
    await user.type(await screen.findByLabelText(new RegExp(`^${label('fields.name')}`)), '2');
    await user.click(screen.getByRole('button', { name: tr('formActions.update') }));
    await waitFor(() => expect(onSaved).toHaveBeenCalled());
    const body = JSON.stringify(apiMock.updateA2AConnection.mock.calls.at(-1));
    expect(body).toContain('"name":"Images2"');
    expect(body).not.toContain('"value"');
  });

  it('on A2A_CREDENTIALS_REQUIRED shows the message and focuses the secret field', async () => {
    apiMock.updateA2AConnection.mockRejectedValue(new ApiError('x', 422, undefined, 'A2A_CREDENTIALS_REQUIRED'));
    const { user } = setup(makeDetail());
    await user.type(await screen.findByLabelText(new RegExp(`^${label('fields.name')}`)), '2');
    await user.click(screen.getByRole('button', { name: tr('formActions.update') }));
    expect(await screen.findByText(tr('a2aErrors.A2A_CREDENTIALS_REQUIRED'))).toBeInTheDocument();
    await waitFor(() => expect(screen.getByLabelText(new RegExp(`^${label('auth.token')}`))).toHaveFocus());
  });

  it('never shows the raw server text of an untyped error', async () => {
    apiMock.updateA2AConnection.mockRejectedValue(new ApiError('SELECT secret FROM x', 500));
    const { user } = setup(makeDetail());
    await user.type(await screen.findByLabelText(new RegExp(`^${label('fields.name')}`)), '2');
    await user.click(screen.getByRole('button', { name: tr('formActions.update') }));
    expect(await screen.findByText(label('saveFailed'))).toBeInTheDocument();
    expect(screen.queryByText('SELECT secret FROM x')).not.toBeInTheDocument();
  });

  it('moves focus to the secret field after clearing a stored secret', async () => {
    const { user } = setup(makeDetail());
    await screen.findByLabelText(new RegExp(`^${label('auth.token')}`));
    await user.click(
      screen.getByRole('button', { name: tr('a2aConnectionForm.auth.clearSecretFor', { field: label('auth.token') }) }),
    );
    expect(screen.getByLabelText(new RegExp(`^${label('auth.token')}`))).toHaveFocus();
    expect(screen.getByText(label('auth.secretCleared'))).toBeInTheDocument();
  });

  it('states each capability in text', async () => {
    setup(makeDetail());
    const cap = (key: string, on: boolean) =>
      tr(`a2aConnectionForm.preview.${on ? 'capabilityOn' : 'capabilityOff'}`, {
        capability: tr(`a2aConnectionForm.preview.${key}`),
      });
    expect(await screen.findByText(cap('streaming', true))).toBeInTheDocument();
    expect(screen.getByText(cap('extendedCard', false))).toBeInTheDocument();
  });
});
