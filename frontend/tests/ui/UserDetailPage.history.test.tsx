import { screen, waitFor, within } from '@testing-library/react';
import { Route, Routes } from 'react-router-dom';
import { beforeEach, describe, expect, it, vi } from 'vitest';

import i18n from '../../src/i18n';
import type { AdminActionLogEntry, UserDetail } from '../../src/services/admin';
import UserDetailPage from '../../src/pages/admin/UserDetailPage';
import { renderWithProviders, tr } from './testUtils';

const { getUser, getApps, getUserHistory, setAppBlocked } = vi.hoisted(() => ({
  getUser: vi.fn(),
  getApps: vi.fn(),
  getUserHistory: vi.fn(),
  setAppBlocked: vi.fn(),
}));

vi.mock('../../src/services/admin', async (importOriginal) => {
  const actual = await importOriginal<typeof import('../../src/services/admin')>();
  return { ...actual, adminService: { ...actual.adminService, getUser, getApps, getUserHistory, setAppBlocked } };
});

vi.mock('../../src/contexts/UserContext', () => ({
  useUser: () => ({ user: { user_id: 1, is_omniadmin: true } }),
}));

const PERMISSIONS = { can_block: true, can_grant: true, can_revoke: true, can_delete_app: false, can_transfer: false };

function detail(blocked: boolean): UserDetail {
  return {
    identity: {
      user_id: 42,
      email: 'maria@example.com',
      name: 'María',
      created_at: '2026-01-01T10:00:00Z',
      is_active: true,
      auth_method: 'oidc',
      email_verified: true,
      platform_role: 'editor',
      platform_role_changed_at: null,
      is_omniadmin: false,
      permissions: { can_change_platform_role: true, can_delete_user: true },
    },
    owned_apps: [{
      app_id: 7,
      name: 'Ventas',
      is_frozen: false,
      is_admin_blocked: blocked,
      blocked_at: blocked ? '2026-12-20T09:00:00Z' : null,
      block_reason: blocked ? 'Abuse report #12' : null,
      permissions: PERMISSIONS,
    }],
    collaborations: [],
    api_keys: [],
    usage: { call_count: 0, billing_period_start: '2026-12-01' },
    grantable_app_ids: [],
  };
}

function entry(overrides: Partial<AdminActionLogEntry>): AdminActionLogEntry {
  return {
    id: 1,
    created_at: '2026-12-20T09:00:00Z',
    action: 'app.block',
    actor_user_id: 1,
    actor_email: 'admin@example.com',
    target_user_id: null,
    target_email: null,
    related_user_id: 42,
    related_email: 'maria@example.com',
    app_id: 7,
    app_name: 'Ventas',
    details: { reason: 'Abuse report #12' },
    ...overrides,
  };
}

function renderPage(path = '/admin/users/42') {
  return renderWithProviders(
    <Routes>
      <Route path="/admin/users/:userId" element={<UserDetailPage />} />
    </Routes>,
    { path },
  );
}

beforeEach(async () => {
  await i18n.changeLanguage('en');
  getApps.mockResolvedValue([]);
  getUser.mockReset();
  getUserHistory.mockReset();
  setAppBlocked.mockReset();
});

describe('User detail page: history', () => {
  it('lists the actions as translated sentences, with saved emails for deleted people', async () => {
    getUser.mockResolvedValue(detail(true));
    getUserHistory.mockResolvedValue({
      items: [
        entry({}),
        entry({
          id: 2,
          action: 'user.platform_role',
          actor_email: null,
          target_user_id: 42,
          target_email: 'maria@example.com',
          app_id: null,
          app_name: null,
          details: { from: 'editor', to: 'admin' },
        }),
      ],
      total: 2,
    });
    const { user } = renderPage();

    // Loaded only once its tab is opened.
    await screen.findByRole('tab', { name: tr('userDetailPage.history.title') });
    expect(getUserHistory).not.toHaveBeenCalled();
    await user.click(screen.getByRole('tab', { name: tr('userDetailPage.history.title') }));

    const history = await screen.findByRole('region', { name: tr('userDetailPage.history.title') });
    expect(await within(history).findByText('admin@example.com blocked Ventas')).toBeTruthy();
    expect(within(history).getByText(tr('userDetailPage.history.reason', { reason: 'Abuse report #12' }))).toBeTruthy();
    expect(within(history).getByText(
      `${tr('userDetailPage.history.deletedUser')} changed the platform role of maria@example.com from `
      + `${tr('userManagement.roleEditor')} to ${tr('userManagement.roleAdmin')}`,
    )).toBeTruthy();
    expect(getUserHistory).toHaveBeenCalledWith(42, 20, 0);
  });

  it('shows the block reason and date on a blocked owned app', async () => {
    getUser.mockResolvedValue(detail(true));
    getUserHistory.mockResolvedValue({ items: [], total: 0 });
    renderPage();

    expect(await screen.findByText(tr('adminAppManagement.blockedReason', { reason: 'Abuse report #12' }))).toBeTruthy();
    // Details is the default tab: the same query as the history-tab test finds the section here.
    expect(screen.getByRole('region', { name: tr('userDetailPage.ownedApps.title', { count: 1 }) })).toBeTruthy();
  });

  it('opens the history tab from the URL, without the details sections', async () => {
    getUser.mockResolvedValue(detail(false));
    getUserHistory.mockResolvedValue({ items: [], total: 0 });
    renderPage('/admin/users/42?tab=history');

    expect(await screen.findByText(tr('userDetailPage.history.empty'))).toBeTruthy();
    expect(screen.getByRole('tab', { name: tr('userDetailPage.history.title') }).getAttribute('aria-selected')).toBe('true');
    expect(screen.queryByRole('region', { name: tr('userDetailPage.ownedApps.title', { count: 1 }) })).toBeNull();
  });

  it('asks for a required reason before blocking and sends it', async () => {
    getUser.mockResolvedValue(detail(false));
    getUserHistory.mockResolvedValue({ items: [], total: 0 });
    setAppBlocked.mockResolvedValue({ message: 'App blocked.', app_id: 7, is_admin_blocked: true });
    const { user } = renderPage();

    await user.click(await screen.findByRole('button', { name: tr('adminAppManagement.block') }));
    const dialog = await screen.findByRole('dialog');
    const confirm = within(dialog).getByRole('button', { name: tr('adminAppManagement.block') });
    expect((confirm as HTMLButtonElement).disabled).toBe(true);

    await user.type(within(dialog).getByLabelText(tr('adminAppManagement.blockReasonLabel'), { exact: false }), '  Abuse report #12 ');
    expect((confirm as HTMLButtonElement).disabled).toBe(false);
    await user.click(confirm);

    await waitFor(() => expect(setAppBlocked).toHaveBeenCalledWith(7, true, 'Abuse report #12'));
  });
});
