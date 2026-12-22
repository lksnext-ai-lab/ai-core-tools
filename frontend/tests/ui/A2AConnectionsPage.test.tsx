import { screen, waitFor, within } from '@testing-library/react';
import { Route, Routes } from 'react-router-dom';
import { toast } from 'sonner';
import { describe, expect, it, vi } from 'vitest';

import A2AConnectionsPage from '../../src/pages/settings/A2AConnectionsPage';
import { canExportConnection, relativeTime, safeHttpUrl } from '../../src/utils/a2aConnections';
import { ApiError } from '../../src/services/api';
import { AppRole } from '../../src/types/roles';
import AppStepSelect from '../../src/components/import/steps/AppStepSelect';
import type { AppImportPreview } from '../../src/types/import';
import { apiMock } from './apiMock';
import { renderWithProviders, tr } from './testUtils';

const CONNECTION = {
  id: 5,
  name: 'Weather',
  tool_name: 'a2a_weather',
  remote_name: '<img src=x onerror=alert(1)>Forecaster',
  card_url: 'javascript:alert(1)',
  last_verified_at: null,
  last_verification_status: null,
  usable: false,
  unusable_reason: 'NOT_VERIFIED',
  send_files_enabled: true,
  used_by_count: 2,
  auth_scheme: 'bearer',
};

function setup(role: string, list: unknown = [CONNECTION]) {
  apiMock.getApp.mockResolvedValue({
    app_id: 7,
    name: 'Demo',
    user_role: role,
  } as never);
  if (list instanceof Error) apiMock.getA2AConnections.mockRejectedValue(list);
  else apiMock.getA2AConnections.mockResolvedValue(list as never);
  return renderWithProviders(
    <Routes>
      <Route path="/apps/:appId/settings/a2a-connections" element={<A2AConnectionsPage />} />
    </Routes>,
    { path: '/apps/7/settings/a2a-connections' },
  );
}

const title = () => screen.findByText(CONNECTION.name);

describe('A2A connections page', () => {
  it('shows write controls to an administrator', async () => {
    setup('administrator');
    await title();
    expect(screen.getByRole('button', { name: tr('a2aConnectionsPage.import') })).toBeInTheDocument();
    expect(
      screen.getByRole('button', {
        name: new RegExp(tr('a2aConnectionsPage.addConnection')),
      }),
    ).toBeInTheDocument();
    expect(
      screen.getByRole('button', {
        name: tr('a2aConnectionsPage.actions.menuForConnection', {
          name: 'Weather',
        }),
      }),
    ).toBeInTheDocument();
  });

  it('is read-only for a viewer: no import/add, a read-only banner', async () => {
    setup('viewer');
    await title();
    expect(screen.queryByRole('button', { name: tr('a2aConnectionsPage.import') })).not.toBeInTheDocument();
    expect(
      screen.queryByRole('button', {
        name: new RegExp(tr('a2aConnectionsPage.addConnection')),
      }),
    ).not.toBeInTheDocument();
    expect(screen.getByText(tr('readOnlyBanner.title'))).toBeInTheDocument();
  });

  it('renders card-derived text as plain text and never links a non-http(s) URL', async () => {
    const { container } = setup('administrator');
    await title();
    expect(screen.getByText(CONNECTION.remote_name)).toBeInTheDocument();
    expect(container.querySelector('img')).toBeNull();
    expect(container.querySelector('a[href^="javascript"]')).toBeNull();
  });

  it('shows the unusable reason as a hint pointing to Refresh', async () => {
    setup('administrator');
    await title();
    expect(screen.getByText(tr('a2aConnectionsPage.unusableReasons.NOT_VERIFIED'))).toBeInTheDocument();
  });

  it('lists the agents using a connection in the delete dialog', async () => {
    apiMock.getA2AConnectionUsage.mockResolvedValue({
      connection_id: 5,
      count: 2,
      agents: [
        { agent_id: 1, name: 'Support bot' },
        { agent_id: 2, name: 'Sales bot' },
      ],
    } as never);
    const { user } = setup('administrator');
    await title();
    await user.click(
      screen.getByRole('button', {
        name: tr('a2aConnectionsPage.actions.menuForConnection', {
          name: 'Weather',
        }),
      }),
    );
    await user.click(
      await screen.findByRole('button', {
        name: tr('a2aConnectionsPage.delete'),
      }),
    );
    const dialog = await screen.findByRole('dialog');
    expect(within(dialog).getByText('Support bot')).toBeInTheDocument();
    expect(within(dialog).getByText('Sales bot')).toBeInTheDocument();
    expect(apiMock.getA2AConnectionUsage).toHaveBeenCalledWith(7, 5);
  });

  it('shows a non-blocking banner when the A2A client is disabled', async () => {
    setup('administrator', new ApiError('off', 503, undefined, 'A2A_CLIENT_DISABLED'));
    expect(await screen.findByText(tr('a2aConnectionsPage.disabled.title'))).toBeInTheDocument();
    expect(screen.getByText(tr('a2aConnectionsPage.empty.title'))).toBeInTheDocument();
  });

  it('shows the empty state', async () => {
    setup('administrator', []);
    expect(await screen.findByText(tr('a2aConnectionsPage.empty.title'))).toBeInTheDocument();
  });

  it('disables Export for a non-admin on a connection with credentials, without calling export', async () => {
    const { user } = setup('viewer');
    await title();
    await user.click(
      screen.getByRole('button', {
        name: new RegExp(tr('a2aConnectionsPage.actions.menuForConnection', { name: 'Weather' })),
      }),
    );
    const item = await screen.findByRole('button', { name: tr('a2aConnectionsPage.exportAdminOnlyLabel') });
    expect(item).toBeDisabled();
    expect(apiMock.exportA2AConnection).not.toHaveBeenCalled();
  });

  it('lets a viewer export a connection without credentials', async () => {
    URL.createObjectURL = vi.fn(() => 'blob:x');
    URL.revokeObjectURL = vi.fn();
    const success = vi.spyOn(toast, 'success');
    apiMock.exportA2AConnection.mockResolvedValue(new Blob(['{}']) as never);
    const { user } = setup('viewer', [{ ...CONNECTION, auth_scheme: 'none' }]);
    await title();
    await user.click(
      screen.getByRole('button', {
        name: new RegExp(tr('a2aConnectionsPage.actions.menuForConnection', { name: 'Weather' })),
      }),
    );
    await user.click(await screen.findByRole('button', { name: tr('a2aConnectionsPage.export') }));
    await waitFor(() => expect(apiMock.exportA2AConnection).toHaveBeenCalledWith(7, 5));
    await waitFor(() =>
      expect(success).toHaveBeenCalledWith(tr('a2aConnectionsPage.exportSuccess'), expect.anything()),
    );
  });

  it('keeps the row hint after the list reloads following a failed test', async () => {
    apiMock.testA2AConnection.mockResolvedValue({
      status: 'error',
      error_code: 'A2A_NOT_VERIFIED',
      checked_at: '',
    } as never);
    const { user } = setup('administrator');
    await title();
    await user.click(
      screen.getByRole('button', {
        name: new RegExp(tr('a2aConnectionsPage.actions.menuForConnection', { name: 'Weather' })),
      }),
    );
    await user.click(await screen.findByRole('button', { name: tr('a2aConnectionsPage.test') }));
    await waitFor(() => expect(apiMock.getA2AConnections).toHaveBeenCalledTimes(2));
    expect(await screen.findByText(tr('a2aConnectionsPage.hints.A2A_NOT_VERIFIED'))).toBeInTheDocument();
  });

  it('keeps the origin hint after a refresh whose RPC origin changed', async () => {
    apiMock.refreshA2AConnection.mockResolvedValue({
      detail: CONNECTION,
      diff: {
        rpc_url_changed: true,
        rpc_origin_now_differs: true,
        removed_selected_skills: [],
        security_changed: false,
        input_modes_changed: false,
        has_changes: true,
      },
    } as never);
    const { user } = setup('administrator');
    await title();
    await user.click(
      screen.getByRole('button', {
        name: new RegExp(tr('a2aConnectionsPage.actions.menuForConnection', { name: 'Weather' })),
      }),
    );
    await user.click(await screen.findByRole('button', { name: tr('a2aConnectionsPage.refresh') }));
    await waitFor(() => expect(apiMock.getA2AConnections).toHaveBeenCalledTimes(2));
    expect(await screen.findByText(tr('a2aConnectionsPage.hints.A2A_RPC_ORIGIN_NOT_CONFIRMED'))).toBeInTheDocument();
  });

  it('reloads the list on A2A_CONNECTION_CHANGED', async () => {
    apiMock.testA2AConnection.mockRejectedValue(new ApiError('changed', 409, undefined, 'A2A_CONNECTION_CHANGED'));
    const { user } = setup('administrator');
    await title();
    await user.click(
      screen.getByRole('button', {
        name: new RegExp(tr('a2aConnectionsPage.actions.menuForConnection', { name: 'Weather' })),
      }),
    );
    await user.click(await screen.findByRole('button', { name: tr('a2aConnectionsPage.test') }));
    await waitFor(() => expect(apiMock.getA2AConnections).toHaveBeenCalledTimes(2));
  });

  it('shows a friendly rate-limit message using the retry delay', async () => {
    const error = vi.spyOn(toast, 'error');
    apiMock.testA2AConnection.mockRejectedValue(new ApiError('slow', 429, undefined, 'A2A_RATE_LIMITED', 12));
    const { user } = setup('administrator');
    await title();
    await user.click(
      screen.getByRole('button', {
        name: new RegExp(tr('a2aConnectionsPage.actions.menuForConnection', { name: 'Weather' })),
      }),
    );
    await user.click(await screen.findByRole('button', { name: tr('a2aConnectionsPage.test') }));
    await waitFor(() =>
      expect(error).toHaveBeenCalledWith(
        tr('a2aConnectionsPage.errors.rateLimitedRetry', { count: 12 }),
        expect.anything(),
      ),
    );
  });

  it('keeps Import and Add available next to the disabled banner', async () => {
    setup('administrator', new ApiError('off', 503, undefined, 'A2A_CLIENT_DISABLED'));
    expect(await screen.findByText(tr('a2aConnectionsPage.disabled.title'))).toBeInTheDocument();
    expect(screen.getByRole('button', { name: tr('a2aConnectionsPage.import') })).toBeInTheDocument();
    expect(
      screen.getByRole('button', { name: new RegExp(tr('a2aConnectionsPage.addConnection')) }),
    ).toBeInTheDocument();
  });
});

describe('relativeTime', () => {
  const now = Date.parse('2026-01-10T12:00:00Z');
  it('formats minutes, hours and days in the given locale', () => {
    expect(relativeTime('2026-01-10T11:55:00Z', 'en', now)).toBe('5 minutes ago');
    expect(relativeTime('2026-01-10T09:00:00Z', 'en', now)).toBe('3 hours ago');
    expect(relativeTime('2026-01-08T12:00:00Z', 'en', now)).toBe('2 days ago');
  });
  it('returns null for missing or invalid dates', () => {
    expect(relativeTime(null, 'en', now)).toBeNull();
    expect(relativeTime('nope', 'en', now)).toBeNull();
  });
});

describe('A2A export permission rule', () => {
  it('allows VIEWER only for scheme none; ADMINISTRATOR for every scheme', () => {
    expect(canExportConnection(AppRole.VIEWER, 'none')).toBe(true);
    expect(canExportConnection(AppRole.EDITOR, 'bearer')).toBe(false);
    expect(canExportConnection(AppRole.VIEWER, undefined)).toBe(false);
    expect(canExportConnection(AppRole.ADMINISTRATOR, 'basic')).toBe(true);
  });

  it('only accepts http(s) URLs', () => {
    expect(safeHttpUrl('https://a.example/x')).toBe('https://a.example/x');
    expect(safeHttpUrl('javascript:alert(1)')).toBeNull();
    expect(safeHttpUrl('data:text/html,hi')).toBeNull();
  });
});

describe('App import stepper: a2a_connection section', () => {
  it('lists the connections of the export and selects them by a2a_connection:<name>', () => {
    const item = {
      component_type: 'a2a_connection' as const,
      component_name: 'Weather',
      bundled: true,
      has_conflict: false,
      existing_id: null,
      warnings: [],
      needs_api_key: false,
      provider: null,
    };
    const preview = {
      valid: true,
      export_version: '1',
      app_name: 'Demo',
      ai_services: [],
      embedding_services: [],
      system_one_services: [],
      output_parsers: [],
      mcp_configs: [],
      a2a_connections: [item],
      silos: [],
      repositories: [],
      domains: [],
      agents: [],
      dependencies: [],
      component_counts: {},
      global_warnings: [],
    } satisfies AppImportPreview;
    renderWithProviders(
      <AppStepSelect preview={preview} selection={{ 'a2a_connection:Weather': true }} onSelectionChange={() => {}} />,
    );
    expect(screen.getByRole('checkbox', { name: 'Weather' })).toBeChecked();
    expect(screen.getByText(tr('importModal.appUpload.components.a2aConnections', { count: 1 }))).toBeInTheDocument();
  });
});
