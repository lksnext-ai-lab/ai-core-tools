from datetime import date, datetime
from typing import List, Literal, Optional

from pydantic import BaseModel, ConfigDict, Field, model_validator


class UserListResponse(BaseModel):
    users: List[dict]
    total: int
    page: int
    per_page: int
    total_pages: int


class UserDetailPlatformPermissions(BaseModel):
    """What the acting admin may do to this user, computed by the backend."""

    can_change_platform_role: bool
    can_delete_user: bool

    model_config = ConfigDict(from_attributes=True)


class UserDetailAppPermissions(BaseModel):
    """What the acting admin may do to this user's relationship with an app."""

    can_block: bool
    can_grant: bool
    can_revoke: bool
    can_delete_app: bool
    can_transfer: bool

    model_config = ConfigDict(from_attributes=True)


class UserDetailAPIKeyPermissions(BaseModel):
    """Whether the acting admin may enable/disable this key (same rule as blocking its app)."""

    can_manage_api_keys: bool

    model_config = ConfigDict(from_attributes=True)


class UserDetailIdentity(BaseModel):
    user_id: int
    email: Optional[str] = None
    name: Optional[str] = None
    created_at: Optional[datetime] = None
    is_active: bool
    auth_method: Optional[str] = None
    email_verified: bool
    platform_role: Optional[str] = None
    platform_role_changed_at: Optional[datetime] = None
    is_omniadmin: bool = False
    # Version of the profile picture (GET /admin/users/{id}/avatar); null = no picture, show initials.
    avatar_updated_at: Optional[datetime] = None
    permissions: UserDetailPlatformPermissions

    model_config = ConfigDict(from_attributes=True)


class UserDetailOwnedApp(BaseModel):
    app_id: int
    name: Optional[str] = None
    is_frozen: bool
    is_admin_blocked: bool
    blocked_at: Optional[datetime] = None
    block_reason: Optional[str] = None
    permissions: UserDetailAppPermissions

    model_config = ConfigDict(from_attributes=True)


class UserDetailCollaboration(BaseModel):
    collaboration_id: int
    app_id: int
    app_name: Optional[str] = None
    role: str
    status: str
    invited_at: datetime
    accepted_at: Optional[datetime] = None
    role_granted_at: Optional[datetime] = None
    is_frozen: bool
    app_is_admin_blocked: bool
    permissions: UserDetailAppPermissions

    model_config = ConfigDict(from_attributes=True)


class UserDetailAPIKey(BaseModel):
    key_id: int
    name: str
    app_id: int
    app_name: Optional[str] = None
    is_active: bool
    app_is_admin_blocked: bool
    created_at: datetime
    last_used_at: Optional[datetime] = None
    permissions: UserDetailAPIKeyPermissions

    model_config = ConfigDict(from_attributes=True)


class UserDetailUsage(BaseModel):
    """System LLM calls recorded for the user during the billing period."""

    call_count: int = Field(
        description="System LLM calls recorded for this user during this billing period."
    )
    billing_period_start: date

    model_config = ConfigDict(from_attributes=True)


class UserDetailResponse(BaseModel):
    identity: UserDetailIdentity
    owned_apps: List[UserDetailOwnedApp]
    collaborations: List[UserDetailCollaboration]
    api_keys: List[UserDetailAPIKey]
    usage: UserDetailUsage
    grantable_app_ids: List[int]

    model_config = ConfigDict(from_attributes=True)


class AdminAppOption(BaseModel):
    app_id: int
    name: Optional[str] = None


class SetUserAppRoleRequest(BaseModel):
    role: Literal["administrator", "editor", "viewer"]


class UserAppAccessResponse(BaseModel):
    message: str
    app_id: int
    role: Optional[str] = None


class SetUserAPIKeyStatusRequest(BaseModel):
    is_active: bool


BLOCK_REASON_MAX_LENGTH = 500


class AdminAppBlockRequest(BaseModel):
    is_admin_blocked: bool
    # Required when blocking (shown to the app's owner and members); ignored when unblocking.
    block_reason: Optional[str] = Field(default=None, max_length=BLOCK_REASON_MAX_LENGTH)

    @model_validator(mode="after")
    def _reason_required_when_blocking(self) -> "AdminAppBlockRequest":
        reason = (self.block_reason or "").strip()
        if self.is_admin_blocked and not reason:
            raise ValueError("block_reason is required when blocking an app")
        self.block_reason = reason or None
        return self


class AdminAppManagementResponse(BaseModel):
    message: str
    app_id: int
    is_admin_blocked: bool
    blocked_at: Optional[datetime] = None
    block_reason: Optional[str] = None


class UserAPIKeyStatusResponse(BaseModel):
    message: str
    key_id: int
    is_active: bool


class SetPlatformRoleRequest(BaseModel):
    role: str


class SystemStatsResponse(BaseModel):
    total_users: int
    active_users: int
    inactive_users: int
    total_apps: int
    total_agents: int
    total_api_keys: int
    active_api_keys: int
    inactive_api_keys: int
    recent_users: List[dict]
    users_with_apps: int


class MarketplaceQuotaResetResponse(BaseModel):
    message: str
    user_id: int
    user_email: str
    previous_count: int
    new_count: int
    reset_by: str
    timestamp: str


class UserAdminRead(BaseModel):
    """Extended user info for OMNIADMIN SaaS dashboard."""
    user_id: int
    email: str
    name: Optional[str] = None
    is_active: bool
    auth_method: Optional[str] = 'oidc'
    email_verified: bool = True
    tier: Optional[str] = None
    billing_status: Optional[str] = None
    stripe_customer_id: Optional[str] = None
    call_count: int = 0
    call_limit: int = 0
    owned_apps_count: int = 0

    model_config = ConfigDict(from_attributes=True)


class TierOverrideRequest(BaseModel):
    """Request body for OMNIADMIN manual tier override."""
    tier: str  # 'free', 'starter', or 'pro'


class TransferOwnerRequest(BaseModel):
    """Request body for OMNIADMIN administrative-direct ownership transfer."""

    new_owner_id: int


class AppTransferSummary(BaseModel):
    """Minimal app summary returned after an ownership transfer."""

    app_id: int
    name: Optional[str] = None
    previous_owner_id: int
    new_owner_id: int

    model_config = ConfigDict(from_attributes=True)


class DeleteUserRequest(BaseModel):
    """Optional body for ``DELETE /admin/users/{user_id}``; defaults to mode='block'.

    mode: 'block' — 409 if user owns apps; 'cascade_apps' — delete all owned apps first;
    'transfer_apps' — reassign owned apps to transfer_to_user_id, then delete user.
    """

    mode: Literal["block", "cascade_apps", "transfer_apps"] = "block"
    transfer_to_user_id: Optional[int] = None


class OwnedAppConflictItem(BaseModel):
    app_id: int
    name: str


class OwnedAppsConflictResponse(BaseModel):
    """HTTP 409 body when deleting a user who owns apps with mode='block'."""

    detail: str
    owned_apps: List[OwnedAppConflictItem]


class AdminActionLogEntry(BaseModel):
    """One row of a user's admin action history (see services/admin_action_log_service.py)."""

    id: int
    created_at: datetime
    action: str
    actor_user_id: Optional[int] = None
    actor_email: Optional[str] = None
    target_user_id: Optional[int] = None
    target_email: Optional[str] = None
    related_user_id: Optional[int] = None
    related_email: Optional[str] = None
    app_id: Optional[int] = None
    app_name: Optional[str] = None
    details: Optional[dict] = None

    model_config = ConfigDict(from_attributes=True)


class AdminActionLogPage(BaseModel):
    items: List[AdminActionLogEntry]
    total: int
