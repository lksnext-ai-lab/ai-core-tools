from datetime import datetime, timedelta, timezone
from typing import Annotated, Optional

from fastapi import APIRouter, Depends, File, HTTPException, Query, Response, UploadFile, status
from fastapi.concurrency import run_in_threadpool
from lks_idprovider import AuthContext
from pydantic import BaseModel
from sqlalchemy.orm import Session

from db.database import get_db
from models.agent import Agent
from models.api_key import APIKey
from models.app import App
from models.app_collaborator import CollaborationRole, CollaborationStatus
from routers.internal.auth_utils import get_current_user_oauth
from routers.internal.stored_image_endpoints import IMAGE_GET_RESPONSES, image_response
from schemas.admin_schemas import (
    AdminActionLogEntry,
    AdminActionLogPage,
    AdminAppOption,
    AdminAppBlockRequest,
    AdminAppManagementResponse,
    AppTransferSummary,
    DeleteUserRequest,
    MarketplaceQuotaResetResponse,
    OwnedAppsConflictResponse,
    OwnedAppConflictItem,
    SetPlatformRoleRequest,
    SetUserAPIKeyStatusRequest,
    SetUserAppRoleRequest,
    SystemStatsResponse,
    TransferOwnerRequest,
    UserDetailAPIKey,
    UserDetailAPIKeyPermissions,
    UserDetailAppPermissions,
    UserDetailCollaboration,
    UserDetailIdentity,
    UserDetailOwnedApp,
    UserDetailPlatformPermissions,
    UserDetailResponse,
    UserDetailUsage,
    UserListResponse,
    UserAPIKeyStatusResponse,
    UserAppAccessResponse,
)
from schemas.system_setting_schemas import SystemSettingRead, SystemSettingUpdate
from services.admin_user_detail_service import AdminUserDetailService
from repositories.admin_user_detail_repository import AdminUserDetailRepository
from repositories.api_key_repository import APIKeyRepository
from repositories.app_collaboration_repository import AppCollaborationRepository
from services.admin_user_policy import AppPolicyFlags
from services.marketplace_quota_service import MarketplaceQuotaService
from services.admin_app_management_service import AdminAppManagementService
from services.api_key_service import APIKeyService
from services.app_collaboration_service import AppCollaborationService
from schemas.service_lifecycle_schemas import ServiceUsageSchema
from services.service_lifecycle_service import ServiceLifecycleService
from services import admin_action_log_service as action_log
from services.admin_action_log_service import AdminActionLogService, app_ref, user_ref
from services.stored_image_service import StoredImageService
from services.system_settings_service import SystemSettingsService
from utils.service_lifecycle import SERVICE_KIND_AI, SERVICE_KIND_EMBEDDING
from services.user_service import UserService
from utils.config import is_omniadmin
from utils.logger import get_logger

logger = get_logger(__name__)

router = APIRouter(tags=["admin"])

USER_NOT_FOUND = "User not found"
APP_NOT_FOUND = "App not found"
SYSTEM_AI_SERVICE_NOT_FOUND = "System AI service not found"
SYSTEM_EMBEDDING_SERVICE_NOT_FOUND = "System embedding service not found"
SYSTEM_SANDBOX_SERVICE_NOT_FOUND = "System sandbox service not found"
SYSTEM_SKILL_NOT_FOUND = "System skill not found"
NOT_FOUND_MESSAGE = "Not found."
TEST_CONNECTION_FAILED_MESSAGE = "Test failed"


def _app_permissions(flags: AppPolicyFlags) -> UserDetailAppPermissions:
    return UserDetailAppPermissions(
        can_block=flags.can_block,
        can_grant=flags.can_grant,
        can_revoke=flags.can_revoke,
        can_delete_app=flags.can_delete_app,
        can_transfer=flags.can_transfer,
    )


def _record_app_access_change(
    db: Session, actor_user_id: int, user_id: int, app_id: int, new_role: Optional[str]
) -> None:
    """Attach the history record of an app access grant / change / removal (``new_role`` None).

    Written by the action's commit; nothing is recorded when the role does not change.
    """
    rows = AppCollaborationRepository(db).get_collaborations_by_app_and_user(app_id, user_id)
    current = next(
        (
            row for row in rows
            if row.role is not CollaborationRole.OWNER and row.status is CollaborationStatus.ACCEPTED
        ),
        None,
    )
    current_role = current.role.value if current is not None else None
    if new_role is None:
        if not rows:
            return
        action, details = action_log.APP_ACCESS_REMOVE, {"from": current_role}
    elif current_role is None:
        action, details = action_log.APP_ACCESS_GRANT, {"to": new_role.lower()}
    elif current_role == new_role.lower():
        return
    else:
        action, details = action_log.APP_ACCESS_CHANGE, {"from": current_role, "to": new_role.lower()}
    action_log.record_admin_action(
        db,
        action,
        actor=user_ref(db, actor_user_id),
        target=user_ref(db, user_id),
        app=app_ref(db, app_id),
        details=details,
    )


def require_admin(
    auth_context: Annotated[AuthContext, Depends(get_current_user_oauth)],
    db: Annotated[Session, Depends(get_db)],
):
    """Dependency to require omniadmin access (env var or DB platform_role)"""
    email = auth_context.identity.email
    if is_omniadmin(email):
        return auth_context
    user = UserService.get_user_by_email(db, email)
    if user and user.platform_role == 'admin':
        return auth_context
    raise HTTPException(status_code=403, detail="Admin access required")


@router.get(
    "/users",
    response_model=UserListResponse,
    responses={500: {"description": "Internal server error"}},
)
async def list_users(
    auth_context: Annotated[AuthContext, Depends(require_admin)],
    db: Annotated[Session, Depends(get_db)],
    page: Annotated[int, Query(ge=1, description="Page number")] = 1,
    per_page: Annotated[int, Query(ge=1, le=100, description="Users per page")] = 10,
    search: Annotated[Optional[str], Query(description="Search query for name or email")] = None,
):
    """List all users with pagination and optional search"""
    try:
        if search:
            users, total = UserService.search_users(db, search, page, per_page)
        else:
            users, total = UserService.get_all_users(db, page, per_page)
        
        total_pages = (total + per_page - 1) // per_page
        
        return UserListResponse(
            users=users,
            total=total,
            page=page,
            per_page=per_page,
            total_pages=total_pages
        )
    except Exception as e:
        raise HTTPException(status_code=500, detail=f"Error retrieving users: {str(e)}")


@router.get(
    "/users/{user_id}",
    response_model=UserDetailResponse,
    responses={
        404: {"description": USER_NOT_FOUND},
        500: {"description": "Internal server error"},
    },
)
async def get_user(
    user_id: int,
    auth_context: Annotated[AuthContext, Depends(require_admin)],
    db: Annotated[Session, Depends(get_db)],
):
    """Get explicitly selected user, app, collaboration, API-key, and usage metadata."""
    detail = await run_in_threadpool(
        AdminUserDetailService.get_user_detail,
        db,
        user_id,
        int(auth_context.identity.id),
    )
    if detail is None:
        raise HTTPException(status_code=404, detail=USER_NOT_FOUND)

    user = detail.user
    return UserDetailResponse(
        identity=UserDetailIdentity(
            user_id=user.user_id,
            email=user.email,
            name=user.name,
            created_at=user.create_date,
            is_active=user.is_active,
            auth_method=user.auth_method,
            email_verified=user.email_verified,
            platform_role=user.platform_role,
            platform_role_changed_at=user.platform_role_changed_at,
            is_omniadmin=detail.is_omniadmin,
            avatar_updated_at=StoredImageService.user_avatars(db).get_updated_at(user.user_id),
            permissions=UserDetailPlatformPermissions(
                can_change_platform_role=detail.user_flags.can_change_platform_role,
                can_delete_user=detail.user_flags.can_delete_user,
            ),
        ),
        owned_apps=[
            UserDetailOwnedApp(
                app_id=app.app_id,
                name=app.name,
                is_frozen=app.is_frozen,
                is_admin_blocked=app.is_admin_blocked,
                blocked_at=app.blocked_at,
                block_reason=app.block_reason,
                permissions=_app_permissions(detail.owned_app_flags[app.app_id]),
            )
            for app in detail.owned_apps
        ],
        collaborations=[
            UserDetailCollaboration(
                collaboration_id=collaboration.collaboration_id,
                app_id=collaboration.app_id,
                app_name=collaboration.app_name,
                role=collaboration.role.value,
                status=collaboration.status.value,
                invited_at=collaboration.invited_at,
                accepted_at=collaboration.accepted_at,
                role_granted_at=collaboration.role_granted_at,
                is_frozen=collaboration.is_frozen,
                app_is_admin_blocked=collaboration.app_is_admin_blocked,
                permissions=_app_permissions(
                    detail.collaboration_flags[collaboration.app_id]
                ),
            )
            for collaboration in detail.collaborations
        ],
        api_keys=[
            UserDetailAPIKey(
                key_id=api_key.key_id,
                name=api_key.name,
                app_id=api_key.app_id,
                app_name=api_key.app_name,
                is_active=api_key.is_active,
                app_is_admin_blocked=api_key.app_is_admin_blocked,
                created_at=api_key.created_at,
                last_used_at=api_key.last_used_at,
                permissions=UserDetailAPIKeyPermissions(
                    can_manage_api_keys=detail.api_key_flags[api_key.key_id]
                ),
            )
            for api_key in detail.api_keys
        ],
        usage=UserDetailUsage(
            call_count=detail.call_count,
            billing_period_start=detail.billing_period_start,
        ),
        grantable_app_ids=detail.grantable_app_ids,
    )


@router.get("/apps")
async def list_admin_apps(
    auth_context: Annotated[AuthContext, Depends(require_admin)],
    db: Annotated[Session, Depends(get_db)],
) -> list[AdminAppOption]:
    """List apps available to platform admins when assigning user access."""
    apps = await run_in_threadpool(AdminUserDetailService.get_apps, db)
    return [AdminAppOption(app_id=app_id, name=name) for app_id, name in apps]


@router.patch(
    "/apps/{app_id}/block",
    responses={404: {"description": APP_NOT_FOUND}},
)
async def set_admin_app_blocked(
    app_id: int,
    body: AdminAppBlockRequest,
    auth_context: Annotated[AuthContext, Depends(require_admin)],
    db: Annotated[Session, Depends(get_db)],
) -> AdminAppManagementResponse:
    app_service = AdminAppManagementService(db)
    if await run_in_threadpool(app_service.app_repository.get_by_id, app_id) is None:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail=APP_NOT_FOUND)
    if not await run_in_threadpool(app_service.can_block_app, int(auth_context.identity.id), app_id):
        raise HTTPException(status_code=status.HTTP_403_FORBIDDEN, detail="Not allowed to block this app")
    app = await run_in_threadpool(
        lambda: app_service.set_blocked(
            app_id,
            body.is_admin_blocked,
            actor_user_id=int(auth_context.identity.id),
            reason=body.block_reason,
        )
    )
    if app is None:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail=APP_NOT_FOUND)
    logger.info(
        "admin:set_app_blocked app_id=%s blocked=%s actor=%s",
        app_id,
        body.is_admin_blocked,
        auth_context.identity.email,
    )
    return AdminAppManagementResponse(
        message="App blocked." if body.is_admin_blocked else "App unblocked.",
        app_id=app_id,
        is_admin_blocked=app.is_admin_blocked,
        blocked_at=app.blocked_at,
        block_reason=app.block_reason,
    )


@router.delete(
    "/apps/{app_id}",
    responses={404: {"description": APP_NOT_FOUND}, 500: {"description": "App deletion failed"}},
)
async def delete_admin_app(
    app_id: int,
    auth_context: Annotated[AuthContext, Depends(require_admin)],
    db: Annotated[Session, Depends(get_db)],
) -> UserAppAccessResponse:
    app_service = AdminAppManagementService(db)
    if await run_in_threadpool(app_service.app_repository.get_by_id, app_id) is None:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail=APP_NOT_FOUND)
    if not await run_in_threadpool(app_service.can_delete_app, int(auth_context.identity.id), app_id):
        raise HTTPException(status_code=status.HTTP_403_FORBIDDEN, detail="Not allowed to delete this app")
    # Snapshot before the app (and its name) is gone; the deletion commits several times. The record
    # is written afterwards, so it keeps only the name (app_id would break the foreign key).
    deleted_app = app_ref(db, app_id)
    app_owner = user_ref(db, app_service.app_repository.get_by_id(app_id).owner_id)
    deleted = await run_in_threadpool(app_service.delete_app, app_id)
    if deleted is None:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail=APP_NOT_FOUND)
    if not deleted:
        raise HTTPException(
            status_code=status.HTTP_500_INTERNAL_SERVER_ERROR,
            detail="App deletion failed. The app remains blocked; retry the deletion.",
        )
    logger.info("admin:delete_app app_id=%s actor=%s", app_id, auth_context.identity.email)
    action_log.write_admin_action(
        db,
        action_log.APP_DELETE,
        actor=user_ref(db, int(auth_context.identity.id)),
        related=app_owner,
        app=action_log.AppRef(app_id=None, name=deleted_app.name if deleted_app else None),
        details={"app_id": app_id},
    )
    return UserAppAccessResponse(message="App deleted.", app_id=app_id)


@router.get(
    "/users/{user_id}/history",
    summary="Admin action history of a user",
    description="Actions done by, to, or involving the user (e.g. as owner of a blocked app), newest first.",
    responses={404: {"description": USER_NOT_FOUND}},
)
async def get_user_history(
    user_id: int,
    auth_context: Annotated[AuthContext, Depends(require_admin)],
    db: Annotated[Session, Depends(get_db)],
    limit: Annotated[int, Query(ge=1, le=100)] = 20,
    offset: Annotated[int, Query(ge=0)] = 0,
) -> AdminActionLogPage:
    if await run_in_threadpool(UserService.get_user_by_id, db, user_id) is None:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail=USER_NOT_FOUND)
    items, total = await run_in_threadpool(
        lambda: AdminActionLogService.list_for_user(db, user_id, limit=limit, offset=offset)
    )
    return AdminActionLogPage(items=[AdminActionLogEntry.model_validate(item) for item in items], total=total)


@router.get(
    "/users/{user_id}/avatar",
    summary="Get a user's profile picture",
    description="Pass `v` (the identity's `avatar_updated_at` in GET /users/{user_id}) to get a response the browser may cache.",
    response_class=Response,
    responses=IMAGE_GET_RESPONSES,
)
async def get_user_avatar(
    user_id: int,
    auth_context: Annotated[AuthContext, Depends(require_admin)],
    db: Annotated[Session, Depends(get_db)],
    v: Annotated[Optional[str], Query(max_length=64)] = None,
):
    """Profile picture of any user, for the admin user detail page. 404 when the user has none."""
    return image_response(StoredImageService.user_avatars(db), user_id, v)


@router.put(
    "/users/{user_id}/apps/{app_id}",
    responses={
        400: {"description": "The target user already owns this app or cannot hold the requested role"},
        403: {"description": "The target account is protected"},
        404: {"description": "User or app not found"},
    },
)
async def set_user_app_role(
    user_id: int,
    app_id: int,
    body: SetUserAppRoleRequest,
    auth_context: Annotated[AuthContext, Depends(require_admin)],
    db: Annotated[Session, Depends(get_db)],
) -> UserAppAccessResponse:
    """Grant immediate app access or update an existing collaborator role."""
    try:
        target_user = await run_in_threadpool(
            AdminUserDetailService.get_manageable_user,
            db,
            user_id,
            int(auth_context.identity.id),
        )
    except ValueError as exc:
        raise HTTPException(status_code=status.HTTP_403_FORBIDDEN, detail=str(exc)) from exc
    if target_user is None:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail=USER_NOT_FOUND)
    app_service = AdminAppManagementService(db)
    if not await run_in_threadpool(
        app_service.can_change_app_access,
        int(auth_context.identity.id),
        app_id,
        user_id,
        CollaborationRole(body.role),
    ):
        raise HTTPException(status_code=status.HTTP_403_FORBIDDEN, detail="Not allowed to change this app access")
    _record_app_access_change(db, int(auth_context.identity.id), user_id, app_id, body.role)
    try:
        collaboration = await run_in_threadpool(
            lambda: AppCollaborationService(db).grant_access_directly(
                app_id,
                user_id,
                body.role,
                int(auth_context.identity.id),
            )
        )
    except ValueError as exc:
        raise HTTPException(status_code=status.HTTP_400_BAD_REQUEST, detail=str(exc)) from exc
    if collaboration is None:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="User or app not found")
    return UserAppAccessResponse(
        message="App access granted.",
        app_id=app_id,
        role=collaboration.role.value,
    )


@router.delete(
    "/users/{user_id}/apps/{app_id}",
    responses={
        400: {"description": "App ownership cannot be removed here"},
        403: {"description": "The target account is protected"},
        404: {"description": "Membership not found"},
    },
)
async def remove_user_app_access(
    user_id: int,
    app_id: int,
    auth_context: Annotated[AuthContext, Depends(require_admin)],
    db: Annotated[Session, Depends(get_db)],
) -> UserAppAccessResponse:
    """Remove a user's app collaboration, including pending invitations."""
    try:
        target_user = await run_in_threadpool(
            AdminUserDetailService.get_manageable_user,
            db,
            user_id,
            int(auth_context.identity.id),
        )
    except ValueError as exc:
        raise HTTPException(status_code=status.HTTP_403_FORBIDDEN, detail=str(exc)) from exc
    if target_user is None:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail=USER_NOT_FOUND)
    app_service = AdminAppManagementService(db)
    if not await run_in_threadpool(
        app_service.can_change_app_access,
        int(auth_context.identity.id),
        app_id,
        user_id,
        None,
    ):
        raise HTTPException(status_code=status.HTTP_403_FORBIDDEN, detail="Not allowed to change this app access")
    _record_app_access_change(db, int(auth_context.identity.id), user_id, app_id, None)
    try:
        removed = await run_in_threadpool(
            lambda: AppCollaborationService(db).remove_user_access_directly(
                app_id,
                user_id,
            )
        )
    except ValueError as exc:
        raise HTTPException(status_code=status.HTTP_400_BAD_REQUEST, detail=str(exc)) from exc
    if not removed:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="Membership not found")
    return UserAppAccessResponse(message="App access removed.", app_id=app_id)


@router.patch(
    "/users/{user_id}/api-keys/{key_id}",
    responses={
        403: {"description": "The target account is protected"},
        404: {"description": "API key not found for this user"},
    },
)
async def set_user_api_key_status(
    user_id: int,
    key_id: int,
    body: SetUserAPIKeyStatusRequest,
    auth_context: Annotated[AuthContext, Depends(require_admin)],
    db: Annotated[Session, Depends(get_db)],
) -> UserAPIKeyStatusResponse:
    """Activate or deactivate one API key belonging to the selected user."""
    try:
        target_user = await run_in_threadpool(
            AdminUserDetailService.get_manageable_user,
            db,
            user_id,
            int(auth_context.identity.id),
        )
    except ValueError as exc:
        raise HTTPException(status_code=status.HTTP_403_FORBIDDEN, detail=str(exc)) from exc
    if target_user is None:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail=USER_NOT_FOUND)
    api_key = await run_in_threadpool(APIKeyRepository.get_by_id_and_user, db, key_id, user_id)
    if api_key is None:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="API key not found for this user")
    if not await run_in_threadpool(
        AdminAppManagementService(db).can_block_app,
        int(auth_context.identity.id),
        api_key.app_id,
    ):
        raise HTTPException(status_code=status.HTTP_403_FORBIDDEN, detail="Not allowed to manage this API key")
    if bool(api_key.is_active) != body.is_active:
        action_log.record_admin_action(
            db,
            action_log.API_KEY_ENABLE if body.is_active else action_log.API_KEY_DISABLE,
            actor=user_ref(db, int(auth_context.identity.id)),
            target=user_ref(db, user_id),
            app=app_ref(db, api_key.app_id),
            details={"key_id": key_id, "key_name": api_key.name},
        )
    try:
        is_active = await run_in_threadpool(
            lambda: APIKeyService().set_status_for_user(
                db,
                user_id,
                key_id,
                body.is_active,
            )
        )
    except ValueError as exc:
        raise HTTPException(status_code=status.HTTP_409_CONFLICT, detail=str(exc)) from exc
    if is_active is None:
        raise HTTPException(
            status_code=status.HTTP_404_NOT_FOUND,
            detail="API key not found for this user",
        )
    status_text = "activated" if is_active else "deactivated"
    return UserAPIKeyStatusResponse(
        message=f"API key {status_text}.",
        key_id=key_id,
        is_active=is_active,
    )


_VALID_DELETE_MODES = {"block", "cascade_apps", "transfer_apps"}


def _resolve_delete_mode(
    body: Optional[DeleteUserRequest],
    mode: Optional[str],
    transfer_to_user_id: Optional[int],
) -> tuple[str, Optional[int]]:
    """Deletion mode and transfer recipient: the body wins over the query-param fallback; default ``block``."""
    if body is not None:
        return body.mode, body.transfer_to_user_id
    if mode is None:
        return "block", None
    if mode not in _VALID_DELETE_MODES:
        raise HTTPException(
            status_code=status.HTTP_400_BAD_REQUEST,
            detail=f"Invalid mode '{mode}'. Must be one of: {sorted(_VALID_DELETE_MODES)}.",
        )
    return mode, transfer_to_user_id


def _user_delete_details(user_id: int, mode: str, owned_apps: list[dict]) -> dict:
    details: dict = {"user_id": user_id, "mode": mode}
    if owned_apps:
        details["owned_apps"] = owned_apps
    return details


@router.delete(
    "/users/{user_id}",
    status_code=status.HTTP_200_OK,
    responses={
        400: {"description": "Bad request — self-deletion or invalid transfer recipient"},
        403: {"description": "Forbidden — target user is an omniadmin"},
        404: {"description": USER_NOT_FOUND},
        409: {
            "description": "Conflict — user owns apps (mode=block) or tier limit exceeded",
            "model": OwnedAppsConflictResponse,
        },
        501: {"description": "Not implemented — transfer_apps stub not yet wired"},
        500: {"description": "Internal server error"},
    },
)
async def delete_user(
    user_id: int,
    auth_context: Annotated[AuthContext, Depends(require_admin)],
    db: Annotated[Session, Depends(get_db)],
    body: Optional[DeleteUserRequest] = None,
    mode: Annotated[
        Optional[str],
        Query(description="Deletion mode: block | cascade_apps | transfer_apps (query-param fallback)"),
    ] = None,
    transfer_to_user_id: Annotated[
        Optional[int],
        Query(description="Recipient user_id for mode=transfer_apps (query-param fallback)"),
    ] = None,
) -> dict:
    """Delete a user account and orchestrate all associated data.

    Body fields take precedence over query-param fallbacks; omitting both defaults to ``mode='block'``.
    Actor identity is always resolved from the session (NFR-1 / IDOR prevention).
    """
    from services.user_deletion_errors import (
        OmniadminDeletionError,
        OwnedAppsPresentError,
        SelfDeletionError,
        UserNotFoundError,
    )
    from services.app_ownership_errors import (
        TierLimitExceededError,
        TransferRecipientInvalidError,
    )

    effective_mode, effective_transfer_to = _resolve_delete_mode(body, mode, transfer_to_user_id)
    actor_user_id: int = int(auth_context.identity.id)
    # Self-deletion keeps its 400 (SelfDeletionError) from the service.
    await _ensure_can_act_on_user(db, user_id, actor_user_id, "delete")
    # Snapshot before the user and their apps are gone; the deletion commits several times. The
    # record is written afterwards, so it keeps only the email (user_id would break the foreign key).
    deleted_user = user_ref(db, user_id)
    owned_apps = [
        {"app_id": app.app_id, "name": app.name}
        for app in await run_in_threadpool(AdminUserDetailRepository(db).get_owned_apps, user_id)
    ]
    transfer_recipient = user_ref(db, effective_transfer_to) if effective_mode == "transfer_apps" else None

    try:
        # Off the loop: deleting owned apps can wait for a repository lock.
        await run_in_threadpool(
            UserService.delete_user,
            db,
            user_id,
            actor_user_id=actor_user_id,
            mode=effective_mode,  # type: ignore[arg-type]
            transfer_to_user_id=effective_transfer_to,
        )
    except UserNotFoundError as exc:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail=exc.message)
    except SelfDeletionError as exc:
        raise HTTPException(status_code=status.HTTP_400_BAD_REQUEST, detail=exc.message)
    except OmniadminDeletionError as exc:
        raise HTTPException(status_code=status.HTTP_403_FORBIDDEN, detail=exc.message)
    except OwnedAppsPresentError as exc:
        raise HTTPException(
            status_code=status.HTTP_409_CONFLICT,
            detail=OwnedAppsConflictResponse(
                detail=exc.message,
                owned_apps=[
                    OwnedAppConflictItem(app_id=a["app_id"], name=a["name"])
                    for a in exc.owned_apps
                ],
            ).model_dump(),
        )
    except TransferRecipientInvalidError as exc:
        raise HTTPException(status_code=status.HTTP_400_BAD_REQUEST, detail=exc.message)
    except TierLimitExceededError as exc:
        raise HTTPException(status_code=status.HTTP_409_CONFLICT, detail=exc.message)
    except NotImplementedError as exc:
        logger.warning(
            "delete_user: transfer_apps stub hit — user_id=%s actor=%s",
            user_id,
            auth_context.identity.email,
        )
        raise HTTPException(
            status_code=status.HTTP_501_NOT_IMPLEMENTED,
            detail=str(exc) or "transfer_apps mode is not yet implemented.",
        )
    except HTTPException:
        raise
    except Exception:
        logger.error(
            "delete_user: unexpected error user_id=%s actor=%s",
            user_id,
            auth_context.identity.email,
            exc_info=True,
        )
        raise HTTPException(
            status_code=status.HTTP_500_INTERNAL_SERVER_ERROR,
            detail="Failed to delete user due to an unexpected error.",
        )

    logger.info(
        "admin:delete_user user_id=%s mode=%s actor=%s",
        user_id,
        effective_mode,
        auth_context.identity.email,
    )
    action_log.write_admin_action(
        db,
        action_log.USER_DELETE,
        actor=user_ref(db, actor_user_id),
        target=action_log.UserRef(user_id=None, email=deleted_user.email if deleted_user else None),
        related=transfer_recipient,
        details=_user_delete_details(user_id, effective_mode, owned_apps),
    )
    return {"message": f"User {user_id} and all associated data have been deleted successfully"}


@router.post(
    "/apps/{app_id}/transfer",
    status_code=status.HTTP_200_OK,
    responses={
        400: {"description": "Recipient user is invalid (inactive, same as current owner, or does not exist)"},
        404: {"description": APP_NOT_FOUND},
        409: {"description": "Transfer would exceed the recipient's SaaS app-count limit"},
        500: {"description": "Internal server error"},
    },
)
async def transfer_app_ownership(
    app_id: int,
    body: TransferOwnerRequest,
    auth_context: Annotated[AuthContext, Depends(require_admin)],
    db: Annotated[Session, Depends(get_db)],
) -> AppTransferSummary:
    """Immediately reassign app ownership to another user (no handshake).

    Allowed by can_transfer_app: OMNIADMIN may transfer any app not owned by another OMNIADMIN;
    a non-OMNIADMIN admin may only transfer apps whose current owner is a regular user.
    """
    from services.admin_app_management_service import AdminAppManagementService
    from services.app_ownership_service import AppOwnershipService
    from services.app_ownership_errors import (
        AppNotFoundError,
        TierLimitExceededError,
        TransferRecipientInvalidError,
    )

    actor_user_id: int = int(auth_context.identity.id)
    app_service = AdminAppManagementService(db)
    if await run_in_threadpool(app_service.app_repository.get_by_id, app_id) is None:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail=APP_NOT_FOUND)
    if not await run_in_threadpool(app_service.can_transfer_app, actor_user_id, app_id):
        raise HTTPException(status_code=status.HTTP_403_FORBIDDEN, detail="Not allowed to transfer this app")

    current_owner_id = (await run_in_threadpool(app_service.app_repository.get_by_id, app_id)).owner_id
    action_log.record_admin_action(
        db,
        action_log.APP_TRANSFER,
        actor=user_ref(db, actor_user_id),
        target=user_ref(db, body.new_owner_id),
        related=user_ref(db, current_owner_id),
        app=app_ref(db, app_id),
    )
    try:
        app, previous_owner_id = AppOwnershipService.transfer_direct(
            db,
            app_id=app_id,
            new_owner_id=body.new_owner_id,
            actor_user_id=actor_user_id,
        )
    except AppNotFoundError as exc:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail=exc.message)
    except TransferRecipientInvalidError as exc:
        raise HTTPException(status_code=status.HTTP_400_BAD_REQUEST, detail=exc.message)
    except TierLimitExceededError as exc:
        raise HTTPException(status_code=status.HTTP_409_CONFLICT, detail=exc.message)
    except HTTPException:
        raise
    except Exception:
        logger.error(
            "transfer_app_ownership: unexpected error app_id=%s new_owner_id=%s actor=%s",
            app_id,
            body.new_owner_id,
            auth_context.identity.email,
            exc_info=True,
        )
        raise HTTPException(status_code=500, detail="Transfer failed due to an unexpected error.")

    logger.info(
        "admin:transfer_app app_id=%s previous_owner_id=%s new_owner_id=%s by=%s",
        app_id,
        previous_owner_id,
        body.new_owner_id,
        auth_context.identity.email,
    )

    return AppTransferSummary(
        app_id=app.app_id,
        name=app.name,
        previous_owner_id=previous_owner_id,
        new_owner_id=app.owner_id,
    )


async def _ensure_can_act_on_user(db: Session, user_id: int, actor_user_id: int, action: str) -> None:
    """Apply the user policy (block / delete user) to another user: 404 if missing, 403 if not allowed.

    One rule for delete, deactivate and activate: an admin acts on another admin only within the
    24 h window, and nobody acts on an omniadmin. Acting on yourself is left to the service.
    """
    from services.admin_user_detail_service import AdminUserDetailService

    flags = await run_in_threadpool(AdminUserDetailService.get_user_flags, db, user_id, actor_user_id)
    if flags is None:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail=USER_NOT_FOUND)
    if actor_user_id != user_id and not flags.can_delete_user:
        raise HTTPException(status_code=status.HTTP_403_FORBIDDEN, detail=f"Not allowed to {action} this user")


@router.post(
    "/users/{user_id}/activate",
    responses={
        400: {"description": "Bad request"},
        403: {"description": "The user policy does not allow this action on the target"},
        404: {"description": USER_NOT_FOUND},
        500: {"description": "Internal server error"},
    },
)
async def activate_user(
    user_id: int,
    auth_context: Annotated[AuthContext, Depends(require_admin)],
    db: Annotated[Session, Depends(get_db)],
):
    """Activate a user account"""
    await _ensure_can_act_on_user(db, user_id, int(auth_context.identity.id), "activate")
    target = UserService.get_user_by_id(db, user_id)
    if target is not None and bool(target.is_active) != True:
        action_log.record_admin_action(
            db,
            action_log.USER_ACTIVATE,
            actor=user_ref(db, int(auth_context.identity.id)),
            target=user_ref(db, user_id),
        )
    try:
        user = UserService.activate_user(db, user_id, auth_context.identity.email)
        logger.info(f"User {user.email} activated by admin {auth_context.identity.email}")
        return {
            "message": f"User {user.email} has been activated successfully",
            "user_id": user.user_id,
            "is_active": user.is_active
        }
    except ValueError as e:
        raise HTTPException(status_code=400, detail=str(e))
    except Exception as e:
        logger.error(f"Error activating user {user_id}: {str(e)}")
        raise HTTPException(status_code=500, detail=f"Error activating user: {str(e)}")


@router.post(
    "/users/{user_id}/deactivate",
    responses={
        400: {"description": "Bad request"},
        403: {"description": "The user policy does not allow this action on the target"},
        404: {"description": USER_NOT_FOUND},
        500: {"description": "Internal server error"},
    },
)
async def deactivate_user(
    user_id: int,
    auth_context: Annotated[AuthContext, Depends(require_admin)],
    db: Annotated[Session, Depends(get_db)],
):
    """Deactivate a user account"""
    # Self-deactivation keeps its 400 from the service.
    await _ensure_can_act_on_user(db, user_id, int(auth_context.identity.id), "deactivate")
    target = UserService.get_user_by_id(db, user_id)
    if target is not None and bool(target.is_active) != False:
        action_log.record_admin_action(
            db,
            action_log.USER_DEACTIVATE,
            actor=user_ref(db, int(auth_context.identity.id)),
            target=user_ref(db, user_id),
        )
    try:
        user = UserService.deactivate_user(db, user_id, auth_context.identity.email)
        logger.info(f"User {user.email} deactivated by admin {auth_context.identity.email}")
        return {
            "message": f"User {user.email} has been deactivated successfully",
            "user_id": user.user_id,
            "is_active": user.is_active
        }
    except ValueError as e:
        raise HTTPException(status_code=400, detail=str(e))
    except Exception as e:
        logger.error(f"Error deactivating user {user_id}: {str(e)}")
        raise HTTPException(status_code=500, detail=f"Error deactivating user: {str(e)}")


@router.post(
    "/users/{user_id}/set-platform-role",
    responses={
        400: {"description": "Bad request — invalid role value or self-change attempt"},
        403: {"description": "Forbidden — cannot modify an omniadmin"},
        404: {"description": USER_NOT_FOUND},
        500: {"description": "Internal server error"},
    },
)
async def set_user_platform_role(
    user_id: int,
    body: SetPlatformRoleRequest,
    auth_context: Annotated[AuthContext, Depends(require_admin)],
    db: Annotated[Session, Depends(get_db)],
):
    """Set a user's platform role (viewer, editor, or admin).

    Allowed only when the user-level policy grants can_change_platform_role
    (see docs/guides/permissions-matrix.md).
    """
    from services.admin_user_detail_service import AdminUserDetailService

    actor_user_id: int = int(auth_context.identity.id)
    flags = await run_in_threadpool(AdminUserDetailService.get_user_flags, db, user_id, actor_user_id)
    if flags is None:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail=USER_NOT_FOUND)
    if not flags.can_change_platform_role:
        raise HTTPException(status_code=status.HTTP_403_FORBIDDEN, detail="Not allowed to change this user's platform role")

    target = UserService.get_user_by_id(db, user_id)
    if target is not None and target.platform_role != body.role:
        action_log.record_admin_action(
            db,
            action_log.USER_PLATFORM_ROLE,
            actor=user_ref(db, actor_user_id),
            target=user_ref(db, user_id),
            details={"from": target.platform_role, "to": body.role},
        )
    try:
        result = UserService.set_platform_role(db, user_id, body.role, auth_context.identity.email)
        user = result["user"]
        warnings = result["warnings"]
        logger.info(f"Platform role set to '{body.role}' for user {user.email} by {auth_context.identity.email}")
        return {
            "message": f"Platform role updated to '{body.role}' for {user.email}",
            "user_id": user.user_id,
            "platform_role": user.platform_role,
            "warnings": warnings,
        }
    except PermissionError as e:
        raise HTTPException(status_code=403, detail=str(e))
    except ValueError as e:
        raise HTTPException(status_code=400, detail=str(e))
    except Exception as e:
        logger.error(f"Error setting platform role for user {user_id}: {str(e)}")
        raise HTTPException(status_code=500, detail=f"Error setting platform role: {str(e)}")


@router.post(
    "/users/{user_id}/reset-marketplace-quota",
    response_model=MarketplaceQuotaResetResponse,
    responses={
        404: {"description": USER_NOT_FOUND},
        500: {"description": "Internal server error"},
    },
)
async def reset_user_marketplace_quota(
    user_id: int,
    auth_context: Annotated[AuthContext, Depends(require_admin)],
    db: Annotated[Session, Depends(get_db)]
):
    """Reset a user's current-month marketplace quota to 0 (OMNIADMIN only)."""
    try:
        user = UserService.get_user_by_id(db, user_id)
        if not user:
            raise HTTPException(status_code=404, detail=USER_NOT_FOUND)
        
        previous_count = MarketplaceQuotaService.get_current_month_usage(user_id, db)
        if previous_count:
            action_log.record_admin_action(
                db,
                action_log.USER_MARKETPLACE_QUOTA_RESET,
                actor=user_ref(db, int(auth_context.identity.id)),
                target=user_ref(db, user_id),
                details={"previous_count": previous_count},
            )
        try:
            MarketplaceQuotaService.reset_user_current_month_usage(user_id, db)
        except ValueError:
            # No usage record for the current month — idempotent, already at 0.
            logger.info(
                f"OMNIADMIN {auth_context.identity.email} attempted to reset marketplace quota "
                f"for user {user.email} (ID: {user_id}) but no usage record exists. "
                f"User already has 0 usage for current month."
            )
        
        timestamp = datetime.now(timezone.utc).isoformat().replace("+00:00", "Z")
        logger.info(
            f"OMNIADMIN {auth_context.identity.email} (email) reset marketplace quota "
            f"for user {user.email} (ID: {user_id}). Previous count: {previous_count}, New count: 0. "
            f"Timestamp: {timestamp}"
        )
        
        return MarketplaceQuotaResetResponse(
            message="Marketplace quota reset successfully",
            user_id=user_id,
            user_email=user.email,
            previous_count=previous_count,
            new_count=0,
            reset_by=auth_context.identity.email,
            timestamp=timestamp
        )
    except HTTPException:
        raise
    except Exception as e:
        logger.error(f"Error resetting marketplace quota for user {user_id}: {str(e)}")
        raise HTTPException(status_code=500, detail=f"Error resetting marketplace quota: {str(e)}")


@router.get(
    "/stats",
    response_model=SystemStatsResponse,
    responses={500: {"description": "Internal server error"}},
)
async def get_system_stats(
    auth_context: Annotated[AuthContext, Depends(require_admin)],
    db: Annotated[Session, Depends(get_db)],
):
    """Get system-wide statistics"""
    try:
        user_stats = UserService.get_user_stats(db)
        active_users = UserService.get_active_users_count(db)
        inactive_users = UserService.get_inactive_users_count(db)
        total_apps = db.query(App).count()
        total_agents = db.query(Agent).filter(Agent.visible_clause()).count()
        total_api_keys = db.query(APIKey).count()
        active_api_keys = db.query(APIKey).filter(APIKey.is_active == True).count()
        
        return SystemStatsResponse(
            total_users=user_stats['total_users'],
            active_users=active_users,
            inactive_users=inactive_users,
            total_apps=total_apps,
            total_agents=total_agents,
            total_api_keys=total_api_keys,
            active_api_keys=active_api_keys,
            inactive_api_keys=total_api_keys - active_api_keys,
            recent_users=user_stats['recent_users_list'],
            users_with_apps=user_stats['users_with_apps']
        )
    except Exception as e:
        logger.error(f"Error retrieving system stats: {str(e)}")
        raise HTTPException(status_code=500, detail=f"Error retrieving system stats: {str(e)}")


@router.get(
    "/settings",
    response_model=list[SystemSettingRead],
    responses={500: {"description": "Internal server error"}},
)
async def list_settings(
    auth_context: Annotated[AuthContext, Depends(require_admin)],
    db: Annotated[Session, Depends(get_db)],
):
    """List all system settings with resolved values and metadata"""
    try:
        service = SystemSettingsService(db)
        settings = service.get_all_settings()
        return [SystemSettingRead(**setting) for setting in settings]
    except Exception as e:
        logger.error(f"Error retrieving system settings: {str(e)}")
        raise HTTPException(status_code=500, detail=f"Error retrieving system settings: {str(e)}")


@router.put(
    "/settings/{key}",
    response_model=SystemSettingRead,
    responses={
        404: {"description": "Setting not found"},
        422: {"description": "Validation error"},
        500: {"description": "Internal server error"},
    },
)
async def update_setting(
    key: str,
    update: SystemSettingUpdate,
    auth_context: Annotated[AuthContext, Depends(require_admin)],
    db: Annotated[Session, Depends(get_db)],
):
    """Update a system setting value"""
    try:
        service = SystemSettingsService(db)
        service.update_setting(key, update.value)
        all_settings = service.get_all_settings()
        updated_setting = next((s for s in all_settings if s["key"] == key), None)
        
        if updated_setting is None:
            raise HTTPException(status_code=500, detail="Failed to retrieve updated setting")
        
        logger.info(f"Setting '{key}' updated by admin {auth_context.identity.email}")
        return SystemSettingRead(**updated_setting)
    except KeyError as e:
        raise HTTPException(status_code=404, detail=str(e))
    except ValueError as e:
        raise HTTPException(status_code=422, detail=str(e))
    except Exception as e:
        logger.error(f"Error updating setting '{key}': {str(e)}")
        raise HTTPException(status_code=500, detail=f"Error updating setting: {str(e)}")


@router.delete(
    "/settings/{key}",
    responses={
        404: {"description": "Setting not found"},
        500: {"description": "Internal server error"},
    },
)
async def reset_setting(
    key: str,
    auth_context: Annotated[AuthContext, Depends(require_admin)],
    db: Annotated[Session, Depends(get_db)],
):
    """Reset a system setting to its default value"""
    try:
        service = SystemSettingsService(db)
        service.reset_setting(key)
        logger.info(f"Setting '{key}' reset to default by admin {auth_context.identity.email}")
        return {"message": f"Setting '{key}' has been reset to its default value"}
    except KeyError as e:
        raise HTTPException(status_code=404, detail=str(e))
    except Exception as e:
        logger.error(f"Error resetting setting '{key}': {str(e)}")
        raise HTTPException(status_code=500, detail=f"Error resetting setting: {str(e)}")


from schemas.admin_schemas import UserAdminRead, TierOverrideRequest
from schemas.tier_config_schemas import TierConfigRead, TierConfigUpdate
from schemas.ai_service_schemas import AIServiceListItemSchema, AIServiceDetailSchema, CreateUpdateAIServiceSchema
from schemas.provider_models_schemas import (
    ListProviderModelsRequest,
    ListProviderModelsResponse,
)
from services.provider_models_service import (
    PROVIDER_ERROR_STATUS,
    ProviderModelsService,
)
from tools.ai.provider_model_clients import ProviderListingError
from schemas.embedding_service_schemas import (
    EmbeddingServiceListItemSchema,
    EmbeddingServiceDetailSchema,
    CreateUpdateEmbeddingServiceSchema,
    SystemEmbeddingServiceImpactSchema,
)
from schemas.sandbox_service_schemas import (
    SandboxServiceListItemSchema,
    SandboxServiceDetailSchema,
    CreateUpdateSandboxServiceSchema,
)
from schemas.skill_schemas import (
    CreateUpdateSkillSchema,
    SkillDetailSchema,
    SkillEnabledUpdateSchema,
    SkillFileContentSchema,
    SkillListItemSchema,
)
from routers.controls.skill_router_helpers import (
    read_upload_bounded,
    skill_error_boundary,
    zip_download_response,
)
from services.skill_errors import SkillServiceError
from services.skill_package_service import SkillPackageService
from services.skill_service import SkillService
from typing import List


@router.get("/saas/users", response_model=List[UserAdminRead])
async def list_saas_users(
    auth_context: Annotated[AuthContext, Depends(require_admin)],
    db: Annotated[Session, Depends(get_db)],
):
    """List all users with tier, billing status, and usage stats (OMNIADMIN only)."""
    from models.user import User
    from repositories.subscription_repository import SubscriptionRepository
    from repositories.usage_record_repository import UsageRecordRepository
    from repositories.tier_config_repository import TierConfigRepository

    users = db.query(User).order_by(User.create_date.desc()).all()
    sub_repo = SubscriptionRepository(db)
    usage_repo = UsageRecordRepository(db)
    tier_repo = TierConfigRepository(db)
    result = []
    for user in users:
        sub = sub_repo.get_by_user_id(user.user_id)
        tier = "free"
        billing_status = "none"
        stripe_customer_id = None
        if sub:
            tier = sub.admin_override_tier or (sub.tier.value if sub.tier else "free")
            billing_status = sub.billing_status.value if sub.billing_status else "none"
            stripe_customer_id = sub.stripe_customer_id

        usage = usage_repo.get_current(user.user_id)
        call_count = usage.call_count if usage else 0
        call_limit = tier_repo.get_limit(tier, "llm_calls")
        owned_apps = db.query(App).filter(App.owner_id == user.user_id).count()

        result.append(UserAdminRead(
            user_id=user.user_id,
            email=user.email or "",
            name=user.name,
            is_active=user.is_active,
            auth_method=getattr(user, 'auth_method', 'oidc'),
            email_verified=getattr(user, 'email_verified', True),
            tier=tier,
            billing_status=billing_status,
            stripe_customer_id=stripe_customer_id,
            call_count=call_count,
            call_limit=call_limit,
            owned_apps_count=owned_apps,
        ))
    return result


@router.put("/saas/users/{user_id}/tier")
async def override_user_tier(
    user_id: int,
    body: TierOverrideRequest,
    auth_context: Annotated[AuthContext, Depends(require_admin)],
    db: Annotated[Session, Depends(get_db)],
):
    """Manually override a user's subscription tier (OMNIADMIN only)."""
    from repositories.subscription_repository import SubscriptionRepository
    from services.freeze_service import FreezeService

    sub_repo = SubscriptionRepository(db)
    sub = sub_repo.get_by_user_id(user_id)
    if not sub:
        sub = sub_repo.create(user_id)

    sub_repo.set_admin_override(user_id, body.tier)
    db.commit()

    try:
        FreezeService.apply_freeze(db, user_id, body.tier)
        db.commit()
    except Exception as exc:
        logger.error("FreezeService failed after tier override for user %s: %s", user_id, exc)

    return {"message": f"Tier overridden to '{body.tier}' for user {user_id}"}


@router.get("/saas/tier-config", response_model=List[TierConfigRead])
async def get_tier_config(
    auth_context: Annotated[AuthContext, Depends(require_admin)],
    db: Annotated[Session, Depends(get_db)],
):
    """Return all tier limit configuration entries (OMNIADMIN only)."""
    from repositories.tier_config_repository import TierConfigRepository
    repo = TierConfigRepository(db)
    return repo.get_all()


@router.put("/saas/tier-config")
async def update_tier_config(
    body: TierConfigUpdate,
    auth_context: Annotated[AuthContext, Depends(require_admin)],
    db: Annotated[Session, Depends(get_db)],
):
    """Create or update a tier limit configuration entry (OMNIADMIN only)."""
    from repositories.tier_config_repository import TierConfigRepository
    repo = TierConfigRepository(db)
    row = repo.upsert(body.tier, body.resource_type, body.limit_value)
    db.commit()
    return {"id": row.id, "tier": row.tier, "resource_type": row.resource_type, "limit_value": row.limit_value}


@router.get("/system-ai-services", response_model=List[AIServiceDetailSchema])
async def list_system_ai_services(
    auth_context: Annotated[AuthContext, Depends(require_admin)],
    db: Annotated[Session, Depends(get_db)],
):
    """List all platform-level AI Services (OMNIADMIN only, available in all deployment modes)."""
    from repositories.ai_service_repository import AIServiceRepository
    from services.ai_service_service import AIServiceService
    from services.service_lifecycle_service import ServiceLifecycleService
    services = AIServiceRepository.get_system_services(db)
    warning_days = ServiceLifecycleService.warning_days(db)
    return [AIServiceService.to_detail(svc, warning_days) for svc in services]


@router.get(
    "/system-ai-services/{service_id}",
    response_model=AIServiceDetailSchema,
    responses={404: {"description": "System AI service not found"}},
)
async def get_system_ai_service(
    service_id: int,
    auth_context: Annotated[AuthContext, Depends(require_admin)],
    db: Annotated[Session, Depends(get_db)],
):
    """Get a single platform-level AI Service by ID (OMNIADMIN only)."""
    from repositories.ai_service_repository import AIServiceRepository
    from services.ai_service_service import AIServiceService
    from services.service_lifecycle_service import ServiceLifecycleService

    svc = AIServiceRepository.get_by_id(db, service_id)
    if not svc or svc.app_id is not None:
        raise HTTPException(status_code=404, detail=SYSTEM_AI_SERVICE_NOT_FOUND)
    return AIServiceService.to_detail(svc, ServiceLifecycleService.warning_days(db))


@router.post("/system-ai-services", response_model=AIServiceListItemSchema, status_code=201)
async def create_system_ai_service(
    body: CreateUpdateAIServiceSchema,
    auth_context: Annotated[AuthContext, Depends(require_admin)],
    db: Annotated[Session, Depends(get_db)],
):
    """Create a new platform-level AI Service (OMNIADMIN only, available in all deployment modes)."""
    from models.ai_service import AIService
    from repositories.ai_service_repository import AIServiceRepository
    from services.ai_service_service import AIServiceService
    from services.service_lifecycle_service import ServiceLifecycleService
    from tools.aws_bedrock_utils import build_extra_config
    from utils.service_lifecycle import SERVICE_KIND_AI
    from datetime import datetime

    svc = AIService()
    svc.app_id = None
    svc.name = body.name
    svc.provider = body.provider
    svc.description = body.model_name  # stored in description column
    svc.api_key = body.api_key
    svc.endpoint = body.base_url or ""
    svc.supports_video = body.supports_video
    svc.extra_config = build_extra_config(body.aws_access_key_id, body.aws_region)
    AIServiceService.apply_lifecycle_fields(svc, body, int(auth_context.identity.id))
    svc.create_date = datetime.now()
    svc = AIServiceRepository.create(db, svc)
    if svc.end_of_service_at is not None:
        ServiceLifecycleService.log_change(
            svc, SERVICE_KIND_AI, None, svc.end_of_service_at, int(auth_context.identity.id)
        )
    return AIServiceService._to_list_item(svc, is_system=True, warning_days=ServiceLifecycleService.warning_days(db))


@router.put(
    "/system-ai-services/{service_id}",
    response_model=AIServiceListItemSchema,
    responses={404: {"description": "System AI service not found"}},
)
async def update_system_ai_service(
    service_id: int,
    body: CreateUpdateAIServiceSchema,
    auth_context: Annotated[AuthContext, Depends(require_admin)],
    db: Annotated[Session, Depends(get_db)],
):
    """Update a platform-level AI Service (OMNIADMIN only, available in all deployment modes)."""
    from repositories.ai_service_repository import AIServiceRepository
    from services.ai_service_service import AIServiceService
    from services.service_lifecycle_service import ServiceLifecycleService
    from utils.stored_api_key import StoredKeyTargetChangedError, apply_submitted_api_key
    from tools.aws_bedrock_utils import build_extra_config

    svc = AIServiceRepository.get_by_id(db, service_id)
    if not svc or svc.app_id is not None:
        raise HTTPException(status_code=404, detail=SYSTEM_AI_SERVICE_NOT_FOUND)

    try:
        apply_submitted_api_key(svc, body.api_key, body.provider, body.base_url)
    except StoredKeyTargetChangedError as e:
        raise HTTPException(status_code=e.status_code, detail=e.message)
    svc.name = body.name
    svc.provider = body.provider
    svc.description = body.model_name
    svc.endpoint = body.base_url or ""
    svc.supports_video = body.supports_video
    svc.extra_config = build_extra_config(body.aws_access_key_id, body.aws_region)
    AIServiceService.apply_lifecycle_fields(svc, body, int(auth_context.identity.id))
    svc = AIServiceRepository.update(db, svc)
    return AIServiceService._to_list_item(svc, is_system=True, warning_days=ServiceLifecycleService.warning_days(db))


@router.delete(
    "/system-ai-services/{service_id}",
    status_code=204,
    responses={404: {"description": "System AI service not found"}},
)
async def delete_system_ai_service(
    service_id: int,
    auth_context: Annotated[AuthContext, Depends(require_admin)],
    db: Annotated[Session, Depends(get_db)],
):
    """Delete a platform-level AI Service (OMNIADMIN only, available in all deployment modes)."""
    from repositories.ai_service_repository import AIServiceRepository

    svc = AIServiceRepository.get_by_id(db, service_id)
    if not svc or svc.app_id is not None:
        raise HTTPException(status_code=404, detail=SYSTEM_AI_SERVICE_NOT_FOUND)
    AIServiceRepository.delete(db, svc)


@router.get("/system-embedding-services", response_model=List[EmbeddingServiceDetailSchema])
async def list_system_embedding_services(
    auth_context: Annotated[AuthContext, Depends(require_admin)],
    db: Annotated[Session, Depends(get_db)],
):
    """List all platform-level Embedding Services (OMNIADMIN only)."""
    from repositories.embedding_service_repository import EmbeddingServiceRepository
    from services.embedding_service_service import EmbeddingServiceService
    from services.service_lifecycle_service import ServiceLifecycleService
    services = EmbeddingServiceRepository.get_system_services(db)
    warning_days = ServiceLifecycleService.warning_days(db)
    return [EmbeddingServiceService.to_detail(svc, warning_days) for svc in services]


@router.post("/system-embedding-services", response_model=EmbeddingServiceListItemSchema, status_code=201)
async def create_system_embedding_service(
    body: CreateUpdateEmbeddingServiceSchema,
    auth_context: Annotated[AuthContext, Depends(require_admin)],
    db: Annotated[Session, Depends(get_db)],
):
    """Create a new platform-level Embedding Service (OMNIADMIN only)."""
    from models.embedding_service import EmbeddingService
    from repositories.embedding_service_repository import EmbeddingServiceRepository
    from services.embedding_service_service import EmbeddingServiceService
    from services.service_lifecycle_service import ServiceLifecycleService
    from tools.aws_bedrock_utils import build_extra_config
    from utils.service_lifecycle import SERVICE_KIND_EMBEDDING
    from datetime import datetime

    svc = EmbeddingService()
    svc.app_id = None
    svc.name = body.name
    svc.provider = body.provider
    svc.description = body.model_name  # stored in description column
    svc.api_key = body.api_key
    svc.endpoint = body.base_url or ""
    svc.api_version = body.api_version
    svc.extra_config = build_extra_config(body.aws_access_key_id, body.aws_region)
    EmbeddingServiceService.apply_lifecycle_fields(svc, body, int(auth_context.identity.id))
    svc.create_date = datetime.now()
    svc = EmbeddingServiceRepository.create(db, svc)
    if svc.end_of_service_at is not None:
        ServiceLifecycleService.log_change(
            svc, SERVICE_KIND_EMBEDDING, None, svc.end_of_service_at, int(auth_context.identity.id)
        )
    return EmbeddingServiceService._to_list_item(
        svc, is_system=True, warning_days=ServiceLifecycleService.warning_days(db)
    )


@router.put(
    "/system-embedding-services/{service_id}",
    response_model=EmbeddingServiceListItemSchema,
    responses={404: {"description": "System embedding service not found"}},
)
async def update_system_embedding_service(
    service_id: int,
    body: CreateUpdateEmbeddingServiceSchema,
    auth_context: Annotated[AuthContext, Depends(require_admin)],
    db: Annotated[Session, Depends(get_db)],
):
    """Update a platform-level Embedding Service (OMNIADMIN only)."""
    from repositories.embedding_service_repository import EmbeddingServiceRepository
    from services.embedding_service_service import EmbeddingServiceService
    from services.service_lifecycle_service import ServiceLifecycleService
    from utils.stored_api_key import StoredKeyTargetChangedError, apply_submitted_api_key
    from tools.aws_bedrock_utils import build_extra_config

    svc = EmbeddingServiceRepository.get_by_id(db, service_id)
    if not svc or svc.app_id is not None:
        raise HTTPException(status_code=404, detail=SYSTEM_EMBEDDING_SERVICE_NOT_FOUND)

    try:
        apply_submitted_api_key(svc, body.api_key, body.provider, body.base_url)
    except StoredKeyTargetChangedError as e:
        raise HTTPException(status_code=e.status_code, detail=e.message)
    svc.name = body.name
    svc.provider = body.provider
    svc.description = body.model_name
    svc.endpoint = body.base_url or ""
    svc.api_version = body.api_version
    svc.extra_config = build_extra_config(body.aws_access_key_id, body.aws_region)
    EmbeddingServiceService.apply_lifecycle_fields(svc, body, int(auth_context.identity.id))
    svc = EmbeddingServiceRepository.update(db, svc)
    return EmbeddingServiceService._to_list_item(
        svc, is_system=True, warning_days=ServiceLifecycleService.warning_days(db)
    )


@router.get(
    "/system-ai-services/{service_id}/used-by",
    response_model=ServiceUsageSchema,
    responses={404: {"description": "System AI service not found"}},
)
async def get_system_ai_service_used_by(
    service_id: int,
    auth_context: Annotated[AuthContext, Depends(require_admin)],
    db: Annotated[Session, Depends(get_db)],
):
    """What depends on a platform-level AI service, across all apps (platform admin only)."""
    usage = ServiceLifecycleService.get_usage(db, SERVICE_KIND_AI, service_id, None)
    if usage is None:
        raise HTTPException(status_code=404, detail="System AI service not found")
    return usage


@router.get(
    "/system-embedding-services/{service_id}/used-by",
    response_model=ServiceUsageSchema,
    responses={404: {"description": "System embedding service not found"}},
)
async def get_system_embedding_service_used_by(
    service_id: int,
    auth_context: Annotated[AuthContext, Depends(require_admin)],
    db: Annotated[Session, Depends(get_db)],
):
    """What depends on a platform-level embedding service, across all apps (platform admin only)."""
    usage = ServiceLifecycleService.get_usage(db, SERVICE_KIND_EMBEDDING, service_id, None)
    if usage is None:
        raise HTTPException(status_code=404, detail=SYSTEM_EMBEDDING_SERVICE_NOT_FOUND)
    return usage


@router.get(
    "/system-embedding-services/{service_id}/impact",
    response_model=SystemEmbeddingServiceImpactSchema,
    responses={404: {"description": "System embedding service not found"}},
)
async def get_system_embedding_service_impact(
    service_id: int,
    auth_context: Annotated[AuthContext, Depends(require_admin)],
    db: Annotated[Session, Depends(get_db)],
):
    """Get deletion impact for a platform-level Embedding Service (OMNIADMIN only)."""
    from repositories.embedding_service_repository import EmbeddingServiceRepository
    from schemas.embedding_service_schemas import AffectedSiloSchema
    from models.silo import Silo
    from models.app import App

    svc = EmbeddingServiceRepository.get_by_id(db, service_id)
    if not svc or svc.app_id is not None:
        raise HTTPException(status_code=404, detail=SYSTEM_EMBEDDING_SERVICE_NOT_FOUND)

    rows = db.query(Silo, App).join(App, Silo.app_id == App.app_id).filter(
        Silo.embedding_service_id == service_id
    ).all()

    affected_silos = [
        AffectedSiloSchema(
            silo_id=silo.silo_id,
            silo_name=silo.name,
            app_id=app.app_id,
            app_name=app.name,
        )
        for silo, app in rows
    ]
    affected_apps_count = len({s.app_id for s in affected_silos})

    return SystemEmbeddingServiceImpactSchema(
        service_id=svc.service_id,
        service_name=svc.name,
        affected_silos_count=len(affected_silos),
        affected_apps_count=affected_apps_count,
        affected_silos=affected_silos,
    )


@router.delete(
    "/system-embedding-services/{service_id}",
    status_code=204,
    responses={404: {"description": "System embedding service not found"}},
)
async def delete_system_embedding_service(
    service_id: int,
    auth_context: Annotated[AuthContext, Depends(require_admin)],
    db: Annotated[Session, Depends(get_db)],
):
    """Delete a platform-level Embedding Service (OMNIADMIN only)."""
    from repositories.embedding_service_repository import EmbeddingServiceRepository
    from models.silo import Silo

    svc = EmbeddingServiceRepository.get_by_id(db, service_id)
    if not svc or svc.app_id is not None:
        raise HTTPException(status_code=404, detail=SYSTEM_EMBEDDING_SERVICE_NOT_FOUND)

    db.query(Silo).filter(Silo.embedding_service_id == service_id).update(
        {Silo.embedding_service_id: None}, synchronize_session='fetch'
    )
    EmbeddingServiceRepository.delete(db, svc)


@router.get("/system-skills", response_model=List[SkillListItemSchema])
async def list_system_skills(
    auth_context: Annotated[AuthContext, Depends(require_admin)],
    db: Annotated[Session, Depends(get_db)],
):
    """List all system (platform) skills, including disabled ones (platform admin (AICT_OMNIADMINS or platform_role='admin'))."""
    with skill_error_boundary("Error listing system skills"):
        return SkillService.list_system_skills(db, enabled_only=False)


@router.get("/system-skills/{skill_id}", response_model=SkillDetailSchema)
async def get_system_skill(
    skill_id: int,
    auth_context: Annotated[AuthContext, Depends(require_admin)],
    db: Annotated[Session, Depends(get_db)],
):
    """Get a system skill in any enabled state (platform admin (AICT_OMNIADMINS or platform_role='admin')). 404 when missing or app-scoped."""
    with skill_error_boundary(f"Error retrieving system skill {skill_id}"):
        detail = SkillService.get_system_skill_detail(db, skill_id)
        if detail is None:
            raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail=SYSTEM_SKILL_NOT_FOUND)
        return detail


@router.post("/system-skills", response_model=SkillDetailSchema, status_code=status.HTTP_201_CREATED)
async def create_system_skill(
    body: CreateUpdateSkillSchema,
    auth_context: Annotated[AuthContext, Depends(require_admin)],
    db: Annotated[Session, Depends(get_db)],
):
    """Create a new system skill (platform admin (AICT_OMNIADMINS or platform_role='admin')). Never subject to the per-app skill quota."""
    with skill_error_boundary(f"create_system_skill: unexpected error by={auth_context.identity.email}"):
        detail = SkillService.create_or_update_system_skill(db, 0, body)
        logger.info("admin:create_system_skill skill_id=%s by=%s", detail.skill_id, auth_context.identity.email)
        return detail


@router.put("/system-skills/{skill_id}", response_model=SkillDetailSchema)
async def update_system_skill(
    skill_id: int,
    body: CreateUpdateSkillSchema,
    auth_context: Annotated[AuthContext, Depends(require_admin)],
    db: Annotated[Session, Depends(get_db)],
):
    """Update a system skill (platform admin (AICT_OMNIADMINS or platform_role='admin')). ``source`` is immutable after creation."""
    with skill_error_boundary(
        f"update_system_skill: unexpected error skill_id={skill_id} by={auth_context.identity.email}"
    ):
        if skill_id == 0:
            # Sentinel-0 create is POST-only; a PUT to id 0 can never resolve an existing skill.
            raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail=SYSTEM_SKILL_NOT_FOUND)

        detail = SkillService.create_or_update_system_skill(db, skill_id, body)
        if detail is None:
            raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail=SYSTEM_SKILL_NOT_FOUND)

        logger.info("admin:update_system_skill skill_id=%s by=%s", skill_id, auth_context.identity.email)
        return detail


@router.delete("/system-skills/{skill_id}", status_code=status.HTTP_204_NO_CONTENT)
async def delete_system_skill(
    skill_id: int,
    auth_context: Annotated[AuthContext, Depends(require_admin)],
    db: Annotated[Session, Depends(get_db)],
):
    """Delete a system skill (platform admin (AICT_OMNIADMINS or platform_role='admin')).

    Refuses (409) skills seeded from system_defaults.yaml, frozen skills, and skills still attached
    to at least one agent — disable it instead in those cases.
    """
    with skill_error_boundary(
        f"delete_system_skill: unexpected error skill_id={skill_id} by={auth_context.identity.email}"
    ):
        deleted = SkillService.delete_system_skill(db, skill_id)
        if not deleted:
            raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail=SYSTEM_SKILL_NOT_FOUND)

        logger.info("admin:delete_system_skill skill_id=%s by=%s", skill_id, auth_context.identity.email)


@router.get("/system-skills/{skill_id}/files/content", response_model=SkillFileContentSchema)
async def get_system_skill_file_content(
    skill_id: int,
    path: str,
    auth_context: Annotated[AuthContext, Depends(require_admin)],
    db: Annotated[Session, Depends(get_db)],
):
    """Fetch the text content of one file of a system skill in any enabled state (platform admin).

    404 when the skill is missing/app-scoped, or when ``path`` does not resolve to a file of THIS
    skill. A binary file, or a ``path`` that fails the shared path-safety validation, is rejected
    with 400.
    """
    with skill_error_boundary(f"Error reading system skill file content for skill {skill_id}"):
        content = SkillService.get_file_content_for_system_skill(db, skill_id, path)
        if content is None:
            raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail=SYSTEM_SKILL_NOT_FOUND)
        return content


@router.post("/system-skills/import", response_model=SkillDetailSchema, status_code=status.HTTP_201_CREATED)
async def import_system_skill(
    auth_context: Annotated[AuthContext, Depends(require_admin)],
    db: Annotated[Session, Depends(get_db)],
    file: Annotated[UploadFile, File(...)],
):
    """Import a system skill package (ZIP with SKILL.md). platform admin (AICT_OMNIADMINS or platform_role='admin'), never subject to a quota."""
    import config as settings

    with skill_error_boundary(f"import_system_skill: unexpected error by={auth_context.identity.email}"):
        try:
            with SkillPackageService.upload_admission_slot():
                data = await read_upload_bounded(
                    file, settings.SKILL_IMPORT_MAX_ARCHIVE_BYTES, log_context="system"
                )
                detail = await run_in_threadpool(
                    SkillPackageService.import_package, db, app_id=None, data=data, source='admin',
                )
        except SkillServiceError as exc:
            logger.info(
                "admin:import_system_skill rejected by=%s: %s (%s) %s",
                auth_context.identity.email, exc.__class__.__name__, exc.status_code, exc.detail,
            )
            raise
        logger.info(
            "admin:import_system_skill accepted skill_id=%s bytes=%s files=%s by=%s",
            detail.skill_id, len(data), len(detail.files), auth_context.identity.email,
        )
        return detail


@router.get("/system-skills/{skill_id}/export")
async def export_system_skill(
    skill_id: int,
    auth_context: Annotated[AuthContext, Depends(require_admin)],
    db: Annotated[Session, Depends(get_db)],
):
    """Export a system skill as a ZIP package (platform admin (AICT_OMNIADMINS or platform_role='admin')). Works for any enabled state."""
    with skill_error_boundary(
        f"export_system_skill: unexpected error skill_id={skill_id} by={auth_context.identity.email}"
    ):
        result = await run_in_threadpool(SkillPackageService.export_system_skill, db, skill_id)
        if result is None:
            raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail=SYSTEM_SKILL_NOT_FOUND)

        filename, data = result
        return zip_download_response(filename, data)


@router.patch("/system-skills/{skill_id}/enabled", response_model=SkillDetailSchema)
async def set_system_skill_enabled(
    skill_id: int,
    body: SkillEnabledUpdateSchema,
    auth_context: Annotated[AuthContext, Depends(require_admin)],
    db: Annotated[Session, Depends(get_db)],
):
    """Enable or disable a system skill (platform admin (AICT_OMNIADMINS or platform_role='admin'))."""
    with skill_error_boundary(
        f"set_system_skill_enabled: unexpected error skill_id={skill_id} by={auth_context.identity.email}"
    ):
        detail = SkillService.set_system_skill_enabled(db, skill_id, body.is_enabled)
        if detail is None:
            raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail=SYSTEM_SKILL_NOT_FOUND)

        logger.info(
            "admin:set_system_skill_enabled skill_id=%s is_enabled=%s by=%s",
            skill_id, body.is_enabled, auth_context.identity.email,
        )
        return detail


@router.post(
    "/system-ai-services/list-models",
    response_model=ListProviderModelsResponse,
    responses={500: {"description": "Internal server error"}},
)
async def list_system_ai_service_provider_models(
    body: ListProviderModelsRequest,
    auth_context: Annotated[AuthContext, Depends(require_admin)],
):
    """List models for a provider using the credentials in the body (System AI Service wizard, OMNIADMIN only)."""
    body.purpose = "chat"
    try:
        return await run_in_threadpool(ProviderModelsService.list_models, body)
    except ProviderListingError as exc:
        raise HTTPException(
            status_code=PROVIDER_ERROR_STATUS.get(exc.code, 500),
            detail=exc.message,
        )
    except Exception as e:
        logger.error(
            "Unexpected error listing system AI models (provider: %s): %s",
            body.provider,
            type(e).__name__,
            exc_info=True,
        )
        raise HTTPException(status_code=500, detail="Failed to list provider models")


@router.post(
    "/system-embedding-services/list-models",
    response_model=ListProviderModelsResponse,
    responses={500: {"description": "Internal server error"}},
)
async def list_system_embedding_service_provider_models(
    body: ListProviderModelsRequest,
    auth_context: Annotated[AuthContext, Depends(require_admin)],
):
    """List embedding models for a provider using the credentials in the body (System Embedding Service wizard, OMNIADMIN only)."""
    body.purpose = "embedding"
    try:
        return await run_in_threadpool(ProviderModelsService.list_models, body)
    except ProviderListingError as exc:
        raise HTTPException(
            status_code=PROVIDER_ERROR_STATUS.get(exc.code, 500),
            detail=exc.message,
        )
    except Exception as e:
        logger.error(
            "Unexpected error listing system embedding models (provider: %s): %s",
            body.provider,
            type(e).__name__,
            exc_info=True,
        )
        raise HTTPException(status_code=500, detail="Failed to list provider models")


@router.post(
    "/system-ai-services/test-connection",
    responses={500: {"description": "Internal server error"}},
)
async def test_system_ai_service_connection_with_config(
    config: CreateUpdateAIServiceSchema,
    auth_context: Annotated[AuthContext, Depends(require_admin)],
    db: Annotated[Session, Depends(get_db)],
    service_id: Annotated[
        Optional[int],
        Query(description="Edit-mode: recover stored API key when the request sends a masked placeholder"),
    ] = None,
):
    """Test a system AI service connection (OMNIADMIN). Falls back to the stored key when api_key is empty or masked."""
    from services.ai_service_service import AIServiceService
    from repositories.ai_service_repository import AIServiceRepository
    from utils.stored_api_key import StoredKeyTargetChangedError, resolve_test_api_key
    from tools.aws_bedrock_utils import build_extra_config

    try:
        stored = AIServiceRepository.get_by_id(db, service_id) if service_id is not None else None
        # Only use stored key for system services (app_id IS NULL) — never leak an app-scoped key.
        if stored and stored.app_id is not None:
            stored = None
        try:
            api_key = resolve_test_api_key(config.api_key, stored, config.provider, config.base_url)
        except StoredKeyTargetChangedError as e:
            return {"status": "error", "message": e.message}

        service_config = {
            "provider": config.provider,
            "description": config.model_name,
            "api_key": api_key,
            "endpoint": config.base_url,
            "api_version": getattr(config, "api_version", None),
            "extra_config": build_extra_config(
                getattr(config, "aws_access_key_id", None),
                getattr(config, "aws_region", None),
            ),
        }
        result = await run_in_threadpool(AIServiceService.test_connection_with_config, service_config)
        if isinstance(result, dict) and len(str(result.get("response", ""))) > 500:
            result["response"] = str(result["response"])[:500] + "... (truncated)"
        return result
    except HTTPException:
        raise
    except Exception as e:
        logger.error(
            "Error testing system AI service connection (provider: %s): %s",
            config.provider,
            type(e).__name__,
            exc_info=True,
        )
        raise HTTPException(status_code=500, detail=TEST_CONNECTION_FAILED_MESSAGE)


@router.get("/system-sandbox-services", response_model=List[SandboxServiceDetailSchema])
async def list_system_sandbox_services(
    auth_context: Annotated[AuthContext, Depends(require_admin)],
    db: Annotated[Session, Depends(get_db)],
):
    """List all platform-level Sandbox Services (OMNIADMIN only, available in all deployment modes)."""
    from repositories.sandbox_service_repository import SandboxServiceRepository
    from services.sandbox_service_service import SandboxServiceService
    from services.service_lifecycle_service import ServiceLifecycleService
    services = SandboxServiceRepository.get_system_services(db)
    warning_days = ServiceLifecycleService.warning_days(db)
    return [SandboxServiceService.to_detail(svc, warning_days) for svc in services]


@router.get(
    "/system-sandbox-services/{service_id}",
    response_model=SandboxServiceDetailSchema,
    responses={404: {"description": "System sandbox service not found"}},
)
async def get_system_sandbox_service(
    service_id: int,
    auth_context: Annotated[AuthContext, Depends(require_admin)],
    db: Annotated[Session, Depends(get_db)],
):
    """Get a single platform-level Sandbox Service by ID (OMNIADMIN only)."""
    from repositories.sandbox_service_repository import SandboxServiceRepository
    from services.sandbox_service_service import SandboxServiceService
    from services.service_lifecycle_service import ServiceLifecycleService

    svc = SandboxServiceRepository.get_by_id(db, service_id)
    if not svc or svc.app_id is not None:
        raise HTTPException(status_code=404, detail=SYSTEM_SANDBOX_SERVICE_NOT_FOUND)
    return SandboxServiceService.to_detail(svc, ServiceLifecycleService.warning_days(db))


@router.get(
    "/system-sandbox-services/{service_id}/used-by",
    response_model=ServiceUsageSchema,
    responses={404: {"description": "System sandbox service not found"}},
)
async def get_system_sandbox_service_used_by(
    service_id: int,
    auth_context: Annotated[AuthContext, Depends(require_admin)],
    db: Annotated[Session, Depends(get_db)],
):
    """What depends on a platform-level sandbox service, across all apps (platform admin only)."""
    from services.service_lifecycle_service import ServiceLifecycleService
    from utils.service_lifecycle import SERVICE_KIND_SANDBOX

    usage = ServiceLifecycleService.get_usage(db, SERVICE_KIND_SANDBOX, service_id, None)
    if usage is None:
        raise HTTPException(status_code=404, detail=SYSTEM_SANDBOX_SERVICE_NOT_FOUND)
    return usage


@router.post(
    "/system-sandbox-services",
    response_model=SandboxServiceListItemSchema,
    status_code=201,
    responses={400: {"description": "Sandbox provider is not available"}},
)
async def create_system_sandbox_service(
    body: CreateUpdateSandboxServiceSchema,
    auth_context: Annotated[AuthContext, Depends(require_admin)],
    db: Annotated[Session, Depends(get_db)],
):
    """Create a new platform-level Sandbox Service (OMNIADMIN only, available in all deployment modes)."""
    from models.sandbox_service import SandboxService
    from repositories.sandbox_service_repository import SandboxServiceRepository
    from services.sandbox_service_service import SandboxServiceService
    from services.service_lifecycle_service import ServiceLifecycleService
    from tools.sandbox.factory import SandboxProviderUnavailableError
    from tools.sandbox_service_utils import build_extra_config
    from utils.service_lifecycle import SERVICE_KIND_SANDBOX
    from datetime import datetime

    try:
        SandboxServiceService._validate_provider_allowed(body.provider)
    except SandboxProviderUnavailableError as e:
        raise HTTPException(status_code=400, detail=str(e))

    actor_id = int(auth_context.identity.id)
    svc = SandboxService()
    svc.app_id = None
    svc.name = body.name
    svc.provider = body.provider
    svc.api_key = body.api_key
    svc.endpoint = body.base_url or ""
    svc.extra_config = build_extra_config(
        body.provider,
        image=body.opensandbox_image,
        target=body.daytona_target,
        workspace=body.daytona_workspace or body.e2b_workspace,
        cpu=body.daytona_cpu,
        memory_gb=body.daytona_memory_gb,
        template=body.e2b_template,
    )
    svc.create_date = datetime.now()
    SandboxServiceService.apply_lifecycle_fields(svc, body, actor_id)
    svc = SandboxServiceRepository.create(db, svc)
    if svc.end_of_service_at is not None:
        ServiceLifecycleService.log_change(svc, SERVICE_KIND_SANDBOX, None, svc.end_of_service_at, actor_id)
    return SandboxServiceService._to_list_item(
        svc, is_system=True, warning_days=ServiceLifecycleService.warning_days(db)
    )


@router.put(
    "/system-sandbox-services/{service_id}",
    response_model=SandboxServiceListItemSchema,
    responses={
        400: {"description": "Sandbox provider is not available"},
        404: {"description": "System sandbox service not found"},
    },
)
async def update_system_sandbox_service(
    service_id: int,
    body: CreateUpdateSandboxServiceSchema,
    auth_context: Annotated[AuthContext, Depends(require_admin)],
    db: Annotated[Session, Depends(get_db)],
):
    """Update a platform-level Sandbox Service (OMNIADMIN only, available in all deployment modes)."""
    from repositories.sandbox_service_repository import SandboxServiceRepository
    from services.sandbox_service_service import SandboxServiceService
    from services.service_lifecycle_service import ServiceLifecycleService
    from tools.sandbox.factory import SandboxProviderUnavailableError
    from utils.stored_api_key import StoredKeyTargetChangedError, apply_submitted_api_key
    from tools.sandbox_service_utils import build_extra_config

    svc = SandboxServiceRepository.get_by_id(db, service_id)
    if not svc or svc.app_id is not None:
        raise HTTPException(status_code=404, detail=SYSTEM_SANDBOX_SERVICE_NOT_FOUND)

    try:
        SandboxServiceService._validate_provider_allowed(body.provider)
    except SandboxProviderUnavailableError as e:
        raise HTTPException(status_code=400, detail=str(e))

    try:
        apply_submitted_api_key(svc, body.api_key, body.provider, body.base_url)
    except StoredKeyTargetChangedError as e:
        raise HTTPException(status_code=e.status_code, detail=e.message)
    svc.name = body.name
    svc.provider = body.provider
    svc.endpoint = body.base_url or ""
    svc.extra_config = build_extra_config(
        body.provider,
        image=body.opensandbox_image,
        target=body.daytona_target,
        workspace=body.daytona_workspace or body.e2b_workspace,
        cpu=body.daytona_cpu,
        memory_gb=body.daytona_memory_gb,
        template=body.e2b_template,
    )
    SandboxServiceService.apply_lifecycle_fields(svc, body, int(auth_context.identity.id))
    svc = SandboxServiceRepository.update(db, svc)
    return SandboxServiceService._to_list_item(
        svc, is_system=True, warning_days=ServiceLifecycleService.warning_days(db)
    )


@router.delete(
    "/system-sandbox-services/{service_id}",
    status_code=204,
    responses={404: {"description": "System sandbox service not found"}},
)
async def delete_system_sandbox_service(
    service_id: int,
    auth_context: Annotated[AuthContext, Depends(require_admin)],
    db: Annotated[Session, Depends(get_db)],
):
    """Delete a platform-level Sandbox Service (OMNIADMIN only, available in all deployment modes)."""
    from repositories.sandbox_service_repository import SandboxServiceRepository

    svc = SandboxServiceRepository.get_by_id(db, service_id)
    if not svc or svc.app_id is not None:
        raise HTTPException(status_code=404, detail=SYSTEM_SANDBOX_SERVICE_NOT_FOUND)
    SandboxServiceRepository.delete(db, svc)


@router.post(
    "/system-sandbox-services/test-connection",
    responses={500: {"description": "Internal server error"}},
)
async def test_system_sandbox_service_connection_with_config(
    config: CreateUpdateSandboxServiceSchema,
    auth_context: Annotated[AuthContext, Depends(require_admin)],
    db: Annotated[Session, Depends(get_db)],
    service_id: Annotated[
        Optional[int],
        Query(description="Edit-mode: recover stored API key when the request sends a masked placeholder"),
    ] = None,
):
    """Test a system Sandbox Service connection (OMNIADMIN). Falls back to the stored key when api_key is empty or masked."""
    from services.sandbox_service_service import SandboxServiceService
    from repositories.sandbox_service_repository import SandboxServiceRepository
    from utils.stored_api_key import StoredKeyTargetChangedError, resolve_test_api_key
    from tools.sandbox_service_utils import build_extra_config

    try:
        stored = SandboxServiceRepository.get_by_id(db, service_id) if service_id is not None else None
        # Only use stored key for system services (app_id IS NULL) — never leak an app-scoped key.
        if stored and stored.app_id is not None:
            stored = None
        try:
            api_key = resolve_test_api_key(config.api_key, stored, config.provider, config.base_url)
        except StoredKeyTargetChangedError as e:
            return {"status": "error", "message": e.message}

        service_config = {
            "provider": config.provider,
            "api_key": api_key,
            "endpoint": config.base_url,
            "extra_config": build_extra_config(
                config.provider,
                image=config.opensandbox_image,
                target=config.daytona_target,
                workspace=config.daytona_workspace or config.e2b_workspace,
                cpu=config.daytona_cpu,
                memory_gb=config.daytona_memory_gb,
                template=config.e2b_template,
            ),
        }
        result = await run_in_threadpool(SandboxServiceService.test_connection_with_config, service_config)
        if isinstance(result, dict) and len(str(result.get("response", ""))) > 500:
            result["response"] = str(result["response"])[:500] + "... (truncated)"
        return result
    except HTTPException:
        raise
    except Exception as e:
        logger.error(
            "Error testing system sandbox service connection (provider: %s): %s",
            config.provider,
            type(e).__name__,
            exc_info=True,
        )
        raise HTTPException(status_code=500, detail=TEST_CONNECTION_FAILED_MESSAGE)


from schemas.local_auth_schemas import AdminCreateUserRequest, AdminSetPasswordRequest
from services.auth.credential_service import (
    CredentialError as _CredentialError,
    CredentialService as _CredentialService,
    UserAlreadyExistsError as _UserAlreadyExistsError,
)
from services.auth.refresh_service import RefreshService as _RefreshService
from utils.config import Config as _Config


def _set_password_token_expires_at() -> str:
    """Compute the ISO-8601 expiry timestamp for a set-password token."""
    max_age_hours: int = _Config.get_int_env_var(
        "LOCAL_SET_PASSWORD_TOKEN_MAX_AGE_HOURS", default=48
    )
    return (datetime.now(timezone.utc) + timedelta(hours=max_age_hours)).isoformat()


class _LocalUserCreatedResponse(BaseModel):
    """Response returned to an admin after creating a LOCAL auth user account."""

    user_id: int
    email: str
    name: Optional[str] = None
    set_password_token: str
    expires_at: str


class _ResetLinkResponse(BaseModel):
    """Response returned to an admin when issuing a reset link."""

    set_password_token: str
    expires_at: str


class _PasswordUpdatedResponse(BaseModel):
    """Response for admin set-password."""

    message: str


class _SessionsRevokedResponse(BaseModel):
    """Response for admin revoke-sessions."""

    message: str


@router.post(
    "/users/local",
    status_code=status.HTTP_201_CREATED,
    responses={500: {"description": "Internal server error"}},
    summary="Create LOCAL auth user (admin)",
    description=(
        "Create a new LOCAL auth user account and return a one-time set-password "
        "token (FR-C4/FR-D1/AD-12). The token is returned in the response body for "
        "the admin to hand to the user. It is NOT logged."
    ),
)
async def create_local_user(
    body: AdminCreateUserRequest,
    auth_context: Annotated[AuthContext, Depends(require_admin)],
    db: Annotated[Session, Depends(get_db)],
) -> _LocalUserCreatedResponse:
    """Create a LOCAL auth user and issue a first-time set-password token. Returns 404 in OIDC mode."""
    from utils.auth_config import AuthConfig

    if AuthConfig.LOGIN_MODE != "LOCAL":
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail=NOT_FOUND_MESSAGE)

    try:
        user = await _CredentialService.admin_create_user(db, email=str(body.email), name=body.name)
    except _UserAlreadyExistsError as exc:
        raise HTTPException(status_code=status.HTTP_409_CONFLICT, detail=str(exc))

    try:
        token = _CredentialService.issue_set_password_token(db, user.user_id)
    except _CredentialError as exc:
        logger.error("admin:create_local_user token_issue_failed user_id=%s — %s", user.user_id, exc)
        raise HTTPException(status_code=status.HTTP_500_INTERNAL_SERVER_ERROR, detail="Unable to issue setup link.")
    except Exception as exc:
        logger.error("admin:create_local_user unexpected user_id=%s — %s", user.user_id, type(exc).__name__, exc_info=True)
        raise HTTPException(status_code=status.HTTP_500_INTERNAL_SERVER_ERROR, detail="Unable to issue setup link.")

    logger.info(
        "admin:create_local_user user_id=%s email=%s by=%s",
        user.user_id,
        user.email,
        auth_context.identity.email,
    )
    action_log.write_admin_action(
        db,
        action_log.USER_CREATE_LOCAL,
        actor=user_ref(db, int(auth_context.identity.id)),
        target=user_ref(db, user.user_id),
    )

    return _LocalUserCreatedResponse(
        user_id=user.user_id,
        email=user.email,
        name=user.name,
        set_password_token=token,
        expires_at=_set_password_token_expires_at(),
    )


@router.post(
    "/users/{user_id}/set-password",
    status_code=status.HTTP_200_OK,
    summary="Admin: forcibly set user password",
    description=(
        "Directly set a LOCAL auth user's password (emergency admin reset). "
        "Resets lockout state and revokes all existing sessions."
    ),
)
async def admin_set_user_password(
    user_id: int,
    body: AdminSetPasswordRequest,
    auth_context: Annotated[AuthContext, Depends(require_admin)],
    db: Annotated[Session, Depends(get_db)],
) -> _PasswordUpdatedResponse:
    """Forcibly set a LOCAL auth user's password (admin emergency reset). Returns 404 in OIDC mode."""
    from utils.auth_config import AuthConfig

    if AuthConfig.LOGIN_MODE != "LOCAL":
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail=NOT_FOUND_MESSAGE)

    user = UserService.get_user_by_id(db, user_id)
    if not user:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail=USER_NOT_FOUND)

    try:
        await _CredentialService.admin_set_password(
            db, user_id=user_id, new_password=body.new_password.get_secret_value()
        )
    except _CredentialError as exc:
        raise HTTPException(status_code=status.HTTP_400_BAD_REQUEST, detail=str(exc))

    logger.info(
        "admin:set_password user_id=%s by=%s",
        user_id,
        auth_context.identity.email,
    )
    action_log.write_admin_action(
        db,
        action_log.USER_SET_PASSWORD,
        actor=user_ref(db, int(auth_context.identity.id)),
        target=user_ref(db, user_id),
    )
    return _PasswordUpdatedResponse(message="Password updated.")


@router.post(
    "/users/{user_id}/reset-link",
    status_code=status.HTTP_200_OK,
    summary="Admin: issue set-password reset link",
    description=(
        "Generate a new one-time set-password token for an existing LOCAL auth user. "
        "Returns the token in the response body for the admin to forward to the user."
    ),
)
async def issue_reset_link(
    user_id: int,
    auth_context: Annotated[AuthContext, Depends(require_admin)],
    db: Annotated[Session, Depends(get_db)],
) -> _ResetLinkResponse:
    """Issue a new set-password token for a LOCAL auth user. Returns 404 in OIDC mode."""
    from utils.auth_config import AuthConfig

    if AuthConfig.LOGIN_MODE != "LOCAL":
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail=NOT_FOUND_MESSAGE)

    user = UserService.get_user_by_id(db, user_id)
    if not user:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail=USER_NOT_FOUND)

    try:
        token = _CredentialService.issue_set_password_token(db, user_id)
    except _CredentialError as exc:
        raise HTTPException(status_code=status.HTTP_400_BAD_REQUEST, detail=str(exc))

    logger.info(
        "admin:reset_link_issued user_id=%s by=%s",
        user_id,
        auth_context.identity.email,
    )
    action_log.write_admin_action(
        db,
        action_log.USER_RESET_LINK,
        actor=user_ref(db, int(auth_context.identity.id)),
        target=user_ref(db, user_id),
    )

    return _ResetLinkResponse(set_password_token=token, expires_at=_set_password_token_expires_at())


@router.post(
    "/users/{user_id}/revoke-sessions",
    status_code=status.HTTP_200_OK,
    summary="Admin: revoke all sessions for a user",
    description="Revoke all refresh tokens for a user, forcing re-authentication on all devices.",
)
async def admin_revoke_sessions(
    user_id: int,
    auth_context: Annotated[AuthContext, Depends(require_admin)],
    db: Annotated[Session, Depends(get_db)],
) -> _SessionsRevokedResponse:
    """Revoke all active refresh tokens for a LOCAL auth user. Returns 404 in OIDC mode."""
    from utils.auth_config import AuthConfig

    if AuthConfig.LOGIN_MODE != "LOCAL":
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail=NOT_FOUND_MESSAGE)

    user = UserService.get_user_by_id(db, user_id)
    if not user:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail=USER_NOT_FOUND)

    _RefreshService.revoke_all(db, user_id)

    logger.info(
        "admin:revoke_sessions user_id=%s by=%s",
        user_id,
        auth_context.identity.email,
    )
    action_log.write_admin_action(
        db,
        action_log.USER_REVOKE_SESSIONS,
        actor=user_ref(db, int(auth_context.identity.id)),
        target=user_ref(db, user_id),
    )
    return _SessionsRevokedResponse(message=f"All sessions revoked for user {user_id}.")


@router.post(
    "/system-embedding-services/test-connection",
    responses={500: {"description": "Internal server error"}},
)
async def test_system_embedding_service_connection_with_config(
    config: CreateUpdateEmbeddingServiceSchema,
    auth_context: Annotated[AuthContext, Depends(require_admin)],
    db: Annotated[Session, Depends(get_db)],
    service_id: Annotated[Optional[int], Query(description="Edit-mode: recover stored API key when the request sends a masked placeholder")] = None,
):
    """Test a system embedding service connection (OMNIADMIN). Falls back to the stored key when api_key is empty or masked."""
    from services.embedding_service_service import EmbeddingServiceService
    from repositories.embedding_service_repository import EmbeddingServiceRepository
    from utils.stored_api_key import StoredKeyTargetChangedError, resolve_test_api_key
    from tools.aws_bedrock_utils import build_extra_config

    try:
        stored = EmbeddingServiceRepository.get_by_id(db, service_id) if service_id is not None else None
        # Only use stored key for system services (app_id IS NULL) — never leak an app-scoped key.
        if stored and stored.app_id is not None:
            stored = None
        try:
            api_key = resolve_test_api_key(config.api_key, stored, config.provider, config.base_url)
        except StoredKeyTargetChangedError as e:
            return {"status": "error", "message": e.message}

        service_config = {
            "provider": config.provider,
            "description": config.model_name,
            "api_key": api_key,
            "endpoint": config.base_url,
            "api_version": config.api_version,
            "extra_config": build_extra_config(
                getattr(config, "aws_access_key_id", None),
                getattr(config, "aws_region", None),
            ),
        }
        return await run_in_threadpool(EmbeddingServiceService.test_connection_with_config, service_config)
    except HTTPException:
        raise
    except Exception as e:
        logger.error(
            "Error testing system embedding service connection (provider: %s): %s",
            config.provider,
            type(e).__name__,
            exc_info=True,
        )
        raise HTTPException(status_code=500, detail=TEST_CONNECTION_FAILED_MESSAGE)
