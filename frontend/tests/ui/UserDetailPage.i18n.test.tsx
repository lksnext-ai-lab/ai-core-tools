import { screen } from '@testing-library/react';
import { Route, Routes } from 'react-router-dom';
import { beforeEach, describe, expect, it, vi } from 'vitest';

import i18n from '../../src/i18n';
import type { UserDetail } from '../../src/services/admin';
import UserDetailPage from '../../src/pages/admin/UserDetailPage';
import { renderWithProviders, tr } from './testUtils';

const { getUser, getApps, getUserHistory } = vi.hoisted(() => ({ getUser: vi.fn(), getApps: vi.fn(), getUserHistory: vi.fn() }));

vi.mock('../../src/services/admin', async (importOriginal) => {
  const actual = await importOriginal<typeof import('../../src/services/admin')>();
  return { ...actual, adminService: { ...actual.adminService, getUser, getApps, getUserHistory } };
});

vi.mock('../../src/contexts/UserContext', () => ({
  useUser: () => ({ user: { user_id: 1, is_omniadmin: true } }),
}));

const PERMISSIONS = { can_block: true, can_grant: true, can_revoke: true, can_delete_app: false, can_transfer: true };

const DETAIL: UserDetail = {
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
  owned_apps: [{ app_id: 7, name: 'Ventas', is_frozen: false, is_admin_blocked: false, permissions: PERMISSIONS }],
  collaborations: [{
    collaboration_id: 3,
    app_id: 8,
    app_name: 'Compras',
    role: 'editor',
    status: 'accepted',
    invited_at: '2026-02-01T10:00:00Z',
    accepted_at: '2026-02-02T10:00:00Z',
    role_granted_at: null,
    is_frozen: false,
    app_is_admin_blocked: false,
    permissions: PERMISSIONS,
  }],
  api_keys: [{
    key_id: 5,
    name: 'ci-key',
    app_id: 7,
    app_name: 'Ventas',
    is_active: true,
    app_is_admin_blocked: false,
    created_at: '2026-03-01T10:00:00Z',
    last_used_at: null,
    permissions: { can_manage_api_keys: true },
  }],
  usage: { call_count: 12, billing_period_start: '2026-12-01' },
  grantable_app_ids: [],
};

function renderPage() {
  return renderWithProviders(
    <Routes>
      <Route path="/admin/users/:userId" element={<UserDetailPage />} />
    </Routes>,
    { path: '/admin/users/42' },
  );
}

beforeEach(() => {
  getUser.mockResolvedValue(DETAIL);
  getApps.mockResolvedValue([]);
  getUserHistory.mockResolvedValue({ items: [], total: 0 });
});

describe('User detail page: translations', () => {
  it.each(['en', 'es', 'eu'])('renders every section in %s with no raw keys', async (language) => {
    await i18n.changeLanguage(language);
    renderPage();

    expect(await screen.findByText(tr('userDetailPage.identity.title'))).toBeInTheDocument();
    expect(screen.getByText(tr('userDetailPage.ownedApps.title', { count: 1 }))).toBeInTheDocument();
    expect(screen.getByText(tr('userDetailPage.memberships.title', { count: 1 }))).toBeInTheDocument();
    expect(screen.getByText(tr('userDetailPage.apiKeys.title', { count: 1 }))).toBeInTheDocument();
    expect(screen.getByText(tr('userDetailPage.account.title'))).toBeInTheDocument();
    expect(screen.getByText(tr('userDetailPage.apiKeys.neverUsed'))).toBeInTheDocument();
    // Role and status values come from the shared collaboration labels, not the raw API values.
    // ("Accepted" is also the accepted-date label in some languages, hence getAll.)
    expect(screen.getAllByText(tr('collaborationPage.status.accepted')).length).toBeGreaterThan(0);
    expect(screen.getByRole('button', { name: tr('userManagement.deactivate') })).toBeInTheDocument();
    expect(document.body.textContent).not.toMatch(/userDetailPage\.|userManagement\.|collaborationPage\./);
  });

  it('shows no English in the Spanish page', async () => {
    await i18n.changeLanguage('es');
    renderPage();

    expect(await screen.findByText('Identidad y cuenta')).toBeInTheDocument();
    for (const english of ['Owned apps', 'App memberships', 'Edit account', 'Never used', 'Platform role', 'accepted']) {
      expect(document.body.textContent).not.toContain(english);
    }
  });
});
