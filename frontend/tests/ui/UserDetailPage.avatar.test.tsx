import { screen, waitFor } from '@testing-library/react';
import { Route, Routes } from 'react-router-dom';
import { beforeEach, describe, expect, it, vi } from 'vitest';

import type { UserDetail } from '../../src/services/admin';
import UserDetailPage from '../../src/pages/admin/UserDetailPage';
import { renderWithProviders } from './testUtils';

const { getUser, getApps, getUserHistory, getUserAvatar } = vi.hoisted(() => ({
  getUser: vi.fn(),
  getApps: vi.fn(),
  getUserHistory: vi.fn(),
  getUserAvatar: vi.fn(),
}));

vi.mock('../../src/services/admin', async (importOriginal) => {
  const actual = await importOriginal<typeof import('../../src/services/admin')>();
  return { ...actual, adminService: { ...actual.adminService, getUser, getApps, getUserHistory } };
});

vi.mock('../../src/services/api', async (importOriginal) => {
  const actual = await importOriginal<typeof import('../../src/services/api')>();
  return { ...actual, apiService: Object.assign(Object.create(actual.apiService), { getUserAvatar }) };
});

vi.mock('../../src/contexts/UserContext', () => ({
  useUser: () => ({ user: { user_id: 1, is_omniadmin: true } }),
}));

function detail(avatarUpdatedAt: string | null): UserDetail {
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
      avatar_updated_at: avatarUpdatedAt,
      permissions: { can_change_platform_role: true, can_delete_user: true },
    },
    owned_apps: [],
    collaborations: [],
    api_keys: [],
    usage: { call_count: 0, billing_period_start: '2026-12-01' },
    grantable_app_ids: [],
  };
}

function renderPage() {
  return renderWithProviders(
    <Routes>
      <Route path="/admin/users/:userId" element={<UserDetailPage />} />
    </Routes>,
    { path: '/admin/users/42' },
  );
}

beforeEach(() => {
  getApps.mockResolvedValue([]);
  getUserHistory.mockResolvedValue({ items: [], total: 0 });
  getUserAvatar.mockReset();
  URL.createObjectURL = vi.fn(() => 'blob:avatar-42');
  URL.revokeObjectURL = vi.fn();
});

describe('User detail page: avatar', () => {
  it('shows the user profile picture loaded with its version', async () => {
    getUser.mockResolvedValue(detail('2026-12-01T10:00:00Z'));
    getUserAvatar.mockResolvedValue(new Blob(['x'], { type: 'image/webp' }));
    const { container } = renderPage();

    await waitFor(() => expect(container.querySelector('header img')).not.toBeNull());
    expect(container.querySelector('header img')?.getAttribute('src')).toBe('blob:avatar-42');
    expect(getUserAvatar).toHaveBeenCalledWith(42, '2026-12-01T10:00:00Z');
  });

  it('shows initials and does not request a picture when the user has none', async () => {
    getUser.mockResolvedValue(detail(null));
    const { container } = renderPage();

    await screen.findByRole('heading', { name: 'María' });
    expect(container.querySelector('header img')).toBeNull();
    expect(getUserAvatar).not.toHaveBeenCalled();
  });
});
