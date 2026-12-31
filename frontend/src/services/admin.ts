import { apiService, ApiError } from './api';

export interface LocalUserCreated {
  readonly user_id: number;
  readonly email: string;
  readonly name: string;
  readonly set_password_token: string;
  readonly expires_at: string;
}

export interface ResetLinkResult {
  readonly set_password_token: string;
  readonly expires_at: string;
}

export interface User {
  readonly user_id: number;
  readonly email: string;
  readonly name?: string;
  readonly created_at: string;
  readonly owned_apps_count: number;
  readonly api_keys_count: number;
  readonly is_active: boolean;
  readonly is_omniadmin?: boolean;
  readonly platform_role?: 'viewer' | 'editor' | 'admin';
}

export interface UserDetailIdentity {
  readonly user_id: number;
  readonly email: string | null;
  readonly name: string | null;
  readonly created_at: string | null;
  readonly is_active: boolean;
  readonly auth_method: string | null;
  readonly email_verified: boolean;
  readonly platform_role: string | null;
  readonly platform_role_changed_at: string | null;
  readonly is_omniadmin: boolean;
  /** Version of the profile picture (see `apiService.getUserAvatar`); null = no picture. */
  readonly avatar_updated_at?: string | null;
  readonly permissions: UserDetailPlatformPermissions;
}

export interface UserDetailPlatformPermissions {
  readonly can_change_platform_role: boolean;
  readonly can_delete_user: boolean;
}

export interface UserDetailAppPermissions {
  readonly can_block: boolean;
  readonly can_grant: boolean;
  readonly can_revoke: boolean;
  readonly can_delete_app: boolean;
  readonly can_transfer: boolean;
}

/** One row of a user's admin action history; `action` is e.g. `app.block` (see the backend service). */
export interface AdminActionLogEntry {
  readonly id: number;
  readonly created_at: string;
  readonly action: string;
  readonly actor_user_id: number | null;
  readonly actor_email: string | null;
  readonly target_user_id: number | null;
  readonly target_email: string | null;
  readonly related_user_id: number | null;
  readonly related_email: string | null;
  readonly app_id: number | null;
  readonly app_name: string | null;
  readonly details: Readonly<Record<string, unknown>> | null;
}

export interface AdminActionLogPage {
  readonly items: readonly AdminActionLogEntry[];
  readonly total: number;
}

export interface UserDetailOwnedApp {
  readonly app_id: number;
  readonly name: string | null;
  readonly is_frozen: boolean;
  readonly is_admin_blocked: boolean;
  readonly blocked_at?: string | null;
  readonly block_reason?: string | null;
  readonly permissions: UserDetailAppPermissions;
}

export interface UserDetailCollaboration {
  readonly collaboration_id: number;
  readonly app_id: number;
  readonly app_name: string | null;
  readonly role: string;
  readonly status: string;
  readonly invited_at: string;
  readonly accepted_at: string | null;
  readonly role_granted_at: string | null;
  readonly is_frozen: boolean;
  readonly app_is_admin_blocked: boolean;
  readonly permissions: UserDetailAppPermissions;
}

export interface UserDetailApiKeyPermissions {
  readonly can_manage_api_keys: boolean;
}

/** Secret-free API-key metadata returned by the admin user-detail endpoint. */
export interface UserDetailApiKey {
  readonly key_id: number;
  readonly name: string;
  readonly app_id: number;
  readonly app_name: string | null;
  readonly is_active: boolean;
  readonly app_is_admin_blocked: boolean;
  readonly created_at: string;
  readonly last_used_at: string | null;
  readonly permissions: UserDetailApiKeyPermissions;
}

export interface UserDetailUsage {
  /** System LLM calls recorded for the user during this billing period. */
  readonly call_count: number;
  readonly billing_period_start: string;
}

export interface AdminAppOption {
  readonly app_id: number;
  readonly name: string | null;
}

export interface AdminAppManagementResult {
  readonly message: string;
  readonly app_id: number;
  readonly is_admin_blocked: boolean;
}

export type AppAccessRole = 'administrator' | 'editor' | 'viewer';

/** Expanded response from GET /internal/admin/users/{user_id}. */
export interface UserDetail {
  readonly identity: UserDetailIdentity;
  readonly owned_apps: UserDetailOwnedApp[];
  readonly collaborations: UserDetailCollaboration[];
  readonly api_keys: UserDetailApiKey[];
  readonly usage: UserDetailUsage;
  readonly grantable_app_ids: number[];
}

export interface UserListResponse {
  readonly users: User[];
  readonly total: number;
  readonly page: number;
  readonly per_page: number;
  readonly total_pages: number;
}

/** The three deletion modes accepted by DELETE /internal/admin/users/{user_id}. */
export type DeletionMode = 'block' | 'cascade_apps' | 'transfer_apps';

/** A brief summary of a single app, included in the 409 body when the user owns apps. */
export interface OwnedApp {
  readonly app_id: number;
  readonly name: string;
}

/** Typed error thrown when the backend returns 409 because the target user owns apps. */
export class OwnedAppsError extends Error {
  constructor(
    message: string,
    readonly ownedApps: OwnedApp[],
  ) {
    super(message);
    this.name = 'OwnedAppsError';
  }
}

export interface DeleteUserOptions {
  readonly mode?: DeletionMode;
  readonly transferToUserId?: number;
}

/** Summary of an app returned by the admin transfer endpoint (mirrors backend AppTransferSummary). */
export interface AppTransferResult {
  readonly app_id: number;
  readonly name: string;
  readonly previous_owner_id: number;
  readonly new_owner_id: number;
}

export interface SystemStats {
  total_users: number;
  active_users: number;
  inactive_users: number;
  total_apps: number;
  total_agents: number;
  total_api_keys: number;
  active_api_keys: number;
  inactive_api_keys: number;
  recent_users: Array<{
    user_id: number;
    email: string;
    name?: string;
    created_at: string;
  }>;
  users_with_apps: number;
}

class AdminService {
  private readonly baseUrl = '/internal/admin';

  async getUsers(page: number = 1, perPage: number = 10, search?: string): Promise<UserListResponse> {
    const params = new URLSearchParams({
      page: page.toString(),
      per_page: perPage.toString(),
    });
    
    if (search) {
      params.append('search', search);
    }

    return await apiService.request(`${this.baseUrl}/users?${params}`);
  }

  async getUser(userId: number): Promise<UserDetail> {
    return await apiService.request(`${this.baseUrl}/users/${userId}`);
  }

  async getApps(): Promise<AdminAppOption[]> {
    return await apiService.request(`${this.baseUrl}/apps`);
  }

  /** Blocking needs a `blockReason` (shown to the app's owner and members); unblocking ignores it. */
  async setAppBlocked(appId: number, isAdminBlocked: boolean, blockReason?: string): Promise<AdminAppManagementResult> {
    return await apiService.request(`${this.baseUrl}/apps/${appId}/block`, {
      method: 'PATCH',
      body: JSON.stringify({ is_admin_blocked: isAdminBlocked, block_reason: blockReason ?? null }),
    });
  }

  /** Admin actions done by, to, or involving the user, newest first. */
  async getUserHistory(userId: number, limit: number, offset: number): Promise<AdminActionLogPage> {
    return await apiService.request(`${this.baseUrl}/users/${userId}/history?limit=${limit}&offset=${offset}`);
  }

  async deleteApp(appId: number): Promise<{ message: string; app_id: number }> {
    return await apiService.request(`${this.baseUrl}/apps/${appId}`, { method: 'DELETE' });
  }

  async setUserAppRole(userId: number, appId: number, role: AppAccessRole): Promise<{ message: string; app_id: number; role: string }> {
    return await apiService.request(`${this.baseUrl}/users/${userId}/apps/${appId}`, {
      method: 'PUT',
      body: JSON.stringify({ role }),
    });
  }

  async removeUserAppAccess(userId: number, appId: number): Promise<{ message: string; app_id: number }> {
    return await apiService.request(`${this.baseUrl}/users/${userId}/apps/${appId}`, {
      method: 'DELETE',
    });
  }

  async setUserAPIKeyStatus(userId: number, keyId: number, isActive: boolean): Promise<{ message: string; key_id: number; is_active: boolean }> {
    return await apiService.request(`${this.baseUrl}/users/${userId}/api-keys/${keyId}`, {
      method: 'PATCH',
      body: JSON.stringify({ is_active: isActive }),
    });
  }

  async deleteUser(
    userId: number,
    opts?: DeleteUserOptions,
  ): Promise<{ message: string }> {
    const mode = opts?.mode ?? 'block';
    const body: Record<string, unknown> = { mode };
    if (opts?.transferToUserId !== undefined) {
      body['transfer_to_user_id'] = opts.transferToUserId;
    }
    try {
      return await apiService.request(`${this.baseUrl}/users/${userId}`, {
        method: 'DELETE',
        body: JSON.stringify(body),
      }) as { message: string };
    } catch (err: unknown) {
      if (err instanceof ApiError && err.status === 409) {
        // api.ts has already consumed the response body, so owned_apps cannot be
        // recovered here. Callers should pre-check owned_apps_count; typed error
        // still allows instanceof branching.
        throw new OwnedAppsError(err.message, []);
      }
      throw err;
    }
  }

  async transferAppOwner(
    appId: number,
    newOwnerId: number,
  ): Promise<AppTransferResult> {
    return await apiService.request(`${this.baseUrl}/apps/${appId}/transfer`, {
      method: 'POST',
      body: JSON.stringify({ new_owner_id: newOwnerId }),
    }) as AppTransferResult;
  }

  async getSystemStats(): Promise<SystemStats> {
    return await apiService.request(`${this.baseUrl}/stats`);
  }

  async activateUser(userId: number): Promise<{ message: string; user_id: number; is_active: boolean }> {
    return await apiService.request(`${this.baseUrl}/users/${userId}/activate`, {
      method: 'POST',
    });
  }

  async deactivateUser(userId: number): Promise<{ message: string; user_id: number; is_active: boolean }> {
    return await apiService.request(`${this.baseUrl}/users/${userId}/deactivate`, {
      method: 'POST',
    });
  }

  async resetUserMarketplaceQuota(userId: number): Promise<{ message: string; user_id: number; previous_count: number; new_count: number; reset_by: string; timestamp: string }> {
    return await apiService.request(`${this.baseUrl}/users/${userId}/reset-marketplace-quota`, {
      method: 'POST',
    });
  }

  async createLocalUser(email: string, name: string): Promise<LocalUserCreated> {
    return await apiService.request(`${this.baseUrl}/users/local`, {
      method: 'POST',
      body: JSON.stringify({ email, name }),
    }) as LocalUserCreated;
  }

  async issueResetLink(userId: number): Promise<ResetLinkResult> {
    return await apiService.request(`${this.baseUrl}/users/${userId}/reset-link`, {
      method: 'POST',
    }) as ResetLinkResult;
  }

  async setPlatformRole(userId: number, role: 'viewer' | 'editor' | 'admin'): Promise<{ message: string; user_id: number; platform_role: string; warnings?: string[] }> {
    return await apiService.request(`${this.baseUrl}/users/${userId}/set-platform-role`, {
      method: 'POST',
      body: JSON.stringify({ role }),
    });
  }
}

export const adminService = new AdminService(); 