# Permissions Matrix

> Part of [Mattin AI Documentation](../index.md)

## Overview

This guide defines who can do what over users, apps, app ownership and app access in Mattin AI. It is the reference for backend enforcement and for the admin UI. It also explains how user deletion and ownership transfer relate to these rules.

> **Status**: this document describes the agreed target policy. Parts of it are not enforced yet by the backend or the UI. Each section notes where that applies.

---

## Concepts

There are two separate layers of roles. Do not mix them.

| Layer | Values | Where it is stored | Scope |
|-------|--------|--------------------|-------|
| **Platform role** | `admin`, `user` | `User.platform_role` | Whole installation |
| **Omniadmin** | yes / no | `AICT_OMNIADMINS` environment variable (`is_omniadmin(email)`), not a database role | Whole installation; top of the hierarchy |
| **App role** | `OWNER`, `ADMINISTRATOR`, `EDITOR`, `VIEWER` | `App.owner_id` (OWNER) and `AppCollaborator.role` | A single app |

Definitions used below:

- **Omniadmin**: a user whose email is listed in `AICT_OMNIADMINS`. Omniadmins are the highest rank.
- **Admin**: a user with `platform_role = admin` who is not an omniadmin.
- **User**: a user with `platform_role = user`.
- **Owner of an app**: the user in `App.owner_id`. Ownership is held only there, never as an `AppCollaborator` row.
- **App admin**: a user who is the owner, or who has an accepted `ADMINISTRATOR` role in that app.

Ranks, from highest to lowest: **omniadmin > admin > user**.

---

## Platform Permissions (users)

| Actor | Target | Grant / revoke admin | Promote to omniadmin | Block / delete user | Downgrade admin |
|-------|--------|----------------------|----------------------|---------------------|-----------------|
| Omniadmin | User | Yes | Never | Yes | n/a |
| Omniadmin | Admin | Yes | Never | Yes | Yes |
| Omniadmin | Omniadmin | No | Never | No | No |
| Admin | User | Yes | Never | Yes | n/a |
| Admin | Admin | Only within the 24 h window (see below) | Never | Only within the 24 h window | Only within the 24 h window |
| Admin | Omniadmin | No | Never | No | No |

Rules that apply to every row:

- Nobody can delete their own account.
- Nobody can make anyone an omniadmin. Omniadmin is set only through `AICT_OMNIADMINS`.
- An omniadmin can never be the target of any action by anyone else.

### 24-hour window for admin changes

An admin can **downgrade** another admin only for a short time after that admin was promoted. This limits the damage of an accidental promotion, while keeping a way to correct it. Once downgraded, the target is a normal user and the actor's usual user permissions apply. The window does not restrict any other action.

- The window is **24 hours** from the moment the target's `platform_role` was set to `admin`.
- The window needs a timestamp that is not yet stored. A migration must add it.
- Users promoted before the timestamp existed have no date. They stay as they are in the database, and they are treated as **outside** the window, so an admin cannot downgrade them.

---

## App Permissions

### Who can administer an app

| Actor | Owner of the app | ADMINISTRATOR of the app | Other |
|-------|------------------|--------------------------|-------|
| Omniadmin | Full control | Full control of the app | Not applicable: can act on apps of users and admins as described below |
| Admin | Full control | Access and block actions (see below) | Acts on users' apps as described below |
| User | Full control | Access and block actions for non-admins | No access unless granted |

The table above is a summary. The exact rules per actor follow.

### Actions by app owner

The owner of an app has full control over it, including delete. Only the owner can start an ownership transfer and cancel an offer.

### Actions by platform admin or omniadmin who is not an app ADMINISTRATOR

| App belongs to | Block / unblock | Grant / revoke access | Delete app | Transfer ownership |
|----------------|-----------------|-----------------------|------------|--------------------|
| A normal user | Yes | Yes | Yes | Automatic change, see [Ownership transfer](#ownership-transfer) |
| An admin, actor is a platform admin | No | No | No | No |
| An admin, actor is an omniadmin | Yes | Yes | Yes | Yes |
| An omniadmin | No | No | No | No |

### Actions by ADMINISTRATOR of another person's app

When a platform admin or omniadmin is an accepted `ADMINISTRATOR` of an app they do not own, they can act on that app as follows.

| App belongs to | Block / unblock | Grant / revoke access to non-admins | Revoke another ADMINISTRATOR | Delete app |
|----------------|-----------------|-------------------------------------|------------------------------|------------|
| A normal user | Yes | Yes | Yes | Omniadmin only |
| An admin | Yes | Yes | Only within the 24 h window of that ADMINISTRATOR's grant | Omniadmin only |
| An omniadmin | Yes | Only for non-admins; no action on admins | No | No |

Notes:

- Deleting an app is reserved for its owner. It is never available to someone who is only an ADMINISTRATOR of it.
- An omniadmin is never removed from, or changed in, another omniadmin's app. This includes removing ownership.
- The 24-hour window for an app ADMINISTRATOR uses the time that role was granted to the target. It works the same way as the platform window: an admin can revoke or downgrade another ADMINISTRATOR of that app only within 24 hours of the grant. Grants without a date are outside the window.

### Downgrading an app ADMINISTRATOR

Anyone who can manage access to that app can downgrade one of its ADMINISTRATORs to EDITOR or VIEWER, or remove its access. Downgrading and removing access are the same kind of change: both give the actor control over the app.

When the app belongs to an admin and the actor is a platform admin, the 24-hour window applies to the ADMINISTRATOR being changed (see the table above). Outside that window, the platform admin cannot change that ADMINISTRATOR.

---

## Ownership Transfer

Ownership is held only by `App.owner_id`. Two paths exist.

### Offer to another user (owner only)

1. Only the **owner** creates an offer. Omniadmins and administrators do not make offers.
2. The recipient must accept it. The owner can cancel a pending offer at any time.
3. Only the owner can cancel an offer. Omniadmins do not cancel offers; they change ownership directly.

| Step | Endpoint | Who |
|------|----------|-----|
| Create offer | `POST /internal/apps/{app_id}/ownership/offer` | Owner |
| Accept | `POST /internal/apps/{app_id}/ownership/accept/{collaboration_id}` | Recipient |
| Decline | `POST /internal/apps/{app_id}/ownership/decline/{collaboration_id}` | Recipient |
| Cancel offer | `DELETE /internal/apps/{app_id}/ownership/offer` | Owner |

### Automatic change by rank (no offer)

A user who outranks the current owner can change the owner directly through `POST /internal/admin/apps/{app_id}/transfer`.

| Rank of the actor | Current owner may be changed when the owner is |
|-------------------|-----------------------------------------------|
| Omniadmin | A normal user or an admin. Never another omniadmin. |
| Admin | A normal user or a platform editor or viewer in that app. Never an admin or an omniadmin. |

Notes:

- Automatic change is never allowed between omniadmins, and an omniadmin cannot remove another omniadmin's ownership.
- Admins can transfer apps only where the rule above allows it. The current code does not enforce this yet.

---

## Deleting a User

### Who can delete

Deleting a user is a platform-level decision. Only the **Block / delete user** column of [Platform Permissions](#platform-permissions-users) applies, including the 24 h window between admins.

- App permissions do not limit it. Deleting the user removes all of their app memberships, even in apps where the actor could not revoke that user's access, and `cascade_apps` / `transfer_apps` act on all of the user's owned apps.
- Self-deletion is never allowed.

### Endpoint

```
DELETE /internal/admin/users/{user_id}
```

**Authorization**: the rules above. The current code restricts this endpoint to omniadmins; that restriction is being changed.

**Parameters**: `mode` and `transfer_to_user_id` can be sent as a JSON body or as query parameters. The body takes precedence.

| Parameter | Type | Default | Description |
|-----------|------|---------|-------------|
| `mode` | `"block" \| "cascade_apps" \| "transfer_apps"` | `"block"` | What to do with apps owned by the target user |
| `transfer_to_user_id` | integer | — | Required when `mode="transfer_apps"`; the user who will receive the apps |

> **Planned**: the `transfer_to_user_id` field is being removed from this API. Ownership is reassigned through the transfer rules above.

#### Mode `block` (default)

Returns HTTP **409** if the user owns one or more apps. No data is changed.

```json
HTTP 409
{
  "detail": "User owns apps. Choose mode=cascade_apps or mode=transfer_apps.",
  "owned_apps": [
    {"app_id": 12, "name": "Billing Assistant"},
    {"app_id": 17, "name": "HR Portal"}
  ]
}
```

#### Mode `cascade_apps`

Deletes every app owned by the target through `AppService.delete_app()`, then deletes the user. This is destructive and irreversible: vector-store collections are dropped. Each app is committed separately. If a failure happens mid-loop, re-running the request continues from where it stopped.

#### Mode `transfer_apps`

Reassigns every owned app to `transfer_to_user_id`, then deletes the user in one transaction.

```http
DELETE /internal/admin/users/42
Content-Type: application/json

{
  "mode": "transfer_apps",
  "transfer_to_user_id": 7
}
```

### Deletion taxonomy

Every table with a foreign key to `User.user_id` belongs to exactly one class.

| Class | Description | Mechanism | Entities |
|-------|-------------|-----------|----------|
| **A — Owned internal data** | Lifecycle tied to the user; no external side effects | DB `ON DELETE CASCADE` + ORM `passive_deletes=True` | `user_credentials`, `refresh_tokens`, `subscriptions`, `usage_records`, `MarketplaceUsage`, `AgentMarketplaceRating` |
| **B — Aggregate roots with external side effects** | Apps that own agents, silos and vector-store collections | `AppService.delete_app()` or ownership transfer; never a DB cascade | `App` (via `App.owner_id`) |
| **C — Access grants** | Memberships and API keys held in apps the user does not own | Explicit `db.delete()` before `db.delete(user)` | `AppCollaborator` rows where `user_id == target`; `APIKey` rows owned by target in non-owned apps |
| **D — Audit / attribution** | Rows recording who acted; the row survives with the actor anonymised | DB `ON DELETE SET NULL` (migrations `userdel001`, `admlog001`) | `admin_action_log.actor_user_id` / `target_user_id` / `related_user_id` (emails kept), `App.blocked_by_user_id`, `AppCollaborator.invited_by`, `Conversation.user_id`, `crawl_job.triggered_by_user_id` |

### Guardrails

| Condition | HTTP status | Detail |
|-----------|-------------|--------|
| Unknown `user_id` | 404 | User not found |
| Actor deletes themselves | 400 | Self-deletion is not permitted |
| Target is an omniadmin | 403 | Cannot delete an administrator account |
| User owns apps and `mode=block` | 409 | `{detail, owned_apps}` |
| `transfer_to_user_id` does not exist or is inactive | 400 | Invalid recipient |
| Transfer would exceed the recipient's SaaS app limit | 409 | Tier limit message |

The actor is always resolved from the session cookie, never from the request body.

---

## Platform Admin App Actions in the UI

From the user detail page, a platform admin can manage a user's apps. The same rules as above apply. The UI must hide or disable actions the actor is not allowed to perform, but the backend remains the source of truth.

### Block or unblock an app

```http
PATCH /internal/admin/apps/{app_id}/block
Content-Type: application/json

{
  "is_admin_blocked": true,
  "block_reason": "Abuse report #12"
}
```

Blocking removes app access for its members and disables the API keys active at block time. Unblocking restores only the keys disabled by that block.

- `block_reason` is **required** when blocking (1-500 characters after trimming; 422 otherwise) and ignored when unblocking.
- The app stores who blocked it, when and why (`App.blocked_by_user_id`, `blocked_at`, `block_reason`, migration `admlog001`). Unblocking clears them; the [history](#admin-action-history) keeps them. Apps blocked before the migration have no details.
- The owner and members see the reason and the date, but not who blocked it: in the `APP_ADMIN_BLOCKED` 403 (`detail.block_reason`, `detail.blocked_at`) and on the blocked card in My apps. Admins see the actor in the history.
- Anyone allowed to block the app can unblock it, whoever blocked it. Blocking an app that is already blocked changes nothing.

### API key management

An API key follows the same rule as blocking its app. `can_manage_api_keys` on a key is the `can_block` flag of the key's app, so the UI shows the key's enable/disable control only when the actor could block that app. The backend must apply the same check on the key-status endpoint.

### Delete an app

```http
DELETE /internal/admin/apps/{app_id}
```

Performs the cascade removal of the app and its resources. If deletion fails, the app stays blocked; retry the request.

---

## Admin Action History

Administrative actions are recorded in `admin_action_log` (migration `admlog001`) and shown in the **History** tab of the admin user detail page (`/admin/users/{id}?tab=history`), loaded when the tab is opened.

```http
GET /internal/admin/users/{user_id}/history?limit=20&offset=0
```

Platform admins and omniadmins only. Returns `{items, total}`, newest first: the actions the user did, the actions done to them, and the actions on their apps (for example, a block of an app they own).

| Action | Recorded when |
|--------|---------------|
| `app.block`, `app.unblock` | An admin blocks or unblocks an app (the reason is in `details.reason`) |
| `app.delete` | An admin deletes an app |
| `app.transfer` | An admin transfers an app directly (`target` = new owner, `related` = previous owner) |
| `app.ownership_offer`, `app.ownership_offer_cancel`, `app.ownership_accept`, `app.ownership_decline` | The owner offers or cancels, the recipient accepts or declines |
| `app_access.grant`, `app_access.change`, `app_access.remove` | An admin grants, changes or removes app access (`details.from` / `details.to` roles) |
| `api_key.enable`, `api_key.disable` | An admin enables or disables a user's API key |
| `user.activate`, `user.deactivate`, `user.delete`, `user.platform_role` | An admin acts on a user account (`user.delete` keeps the mode and the owned apps) |
| `user.marketplace_quota_reset`, `user.create_local`, `user.set_password`, `user.reset_link`, `user.revoke_sessions` | The matching admin endpoint succeeds (LOCAL mode for the last four) |

Rules:

- A record is saved in the same commit as its action, so it never describes a change that did not happen. An action that fails or changes nothing (same role, already blocked) records nothing. Deleting a user or an app commits several times, so those two are recorded after they succeed.
- Emails and the app name are copied into the record. When the people or the app are deleted, their ids become NULL (`ON DELETE SET NULL`) and the saved values stay. The record of a deletion keeps the deleted id in `details`.
- Passwords, tokens and reset links are never stored, only the fact that the action happened.
- Records are not deleted automatically.

---

## Open Points

These questions are not settled. Confirm them before implementation.

Resolved:

- **Scope of the 24-hour window for admins**: it limits only the downgrade of another admin. Nothing else.
- **Legacy data**: existing rows stay as they are, with no backfill. Users and ADMINISTRATOR grants without a date are outside the window.
- **24-hour window for app ADMINISTRATORs**: applies the same way as the platform window. Downgrade is to EDITOR or VIEWER, or removal of access, by whoever can manage that app.

Still open:

1. **Frontend and documentation**: whether the frontend changes and this guide ship in the same release.

---

## Migration: `userdel001`

**Revision**: `userdel001`  **Base revision**: `localauth001`

Converts three foreign keys from `NO ACTION` to `ON DELETE SET NULL`, so that deleting a user anonymises attribution rows:

| Foreign key | Table | Column | Before | After |
|-------------|-------|--------|--------|-------|
| `fk_appcollaborator_invited_by_user` | `AppCollaborator` | `invited_by` | NO ACTION, NOT NULL | SET NULL, nullable |
| `fk_conversation_user_id_user` | `Conversation` | `user_id` | NO ACTION | SET NULL |
| `fk_crawl_job_triggered_by_user_id_user` | `crawl_job` | `triggered_by_user_id` | NO ACTION | SET NULL |

Apply with `alembic upgrade head`. To verify on the test database (port 5433), run `alembic upgrade head`, then `alembic downgrade -1`, then `alembic upgrade head`.

### Downgrade caveat

The downgrade restores `invited_by` to `NOT NULL`. It **fails** if any `AppCollaborator` row has `invited_by = NULL`. Before downgrading a database that has had user deletions, backfill those rows:

```sql
-- Replace 1 with the ID of an active user to use as a placeholder.
UPDATE "AppCollaborator"
SET    invited_by = 1
WHERE  invited_by IS NULL;
```

Then run `alembic downgrade -1`.

---

## Operator Runbook

### Delete a user who owns apps

**Option A — transfer the apps, then delete the user**

1. In Admin > Users, open the target user and click Delete.
2. Choose "Transfer apps to" and pick the recipient.

```bash
curl -X DELETE "https://<host>/internal/admin/users/42" \
  -H "Content-Type: application/json" \
  -b "session=<cookie>" \
  -d '{"mode": "transfer_apps", "transfer_to_user_id": 7}'
```

**Option B — delete the apps too (destructive)**

```bash
curl -X DELETE "https://<host>/internal/admin/users/42" \
  -H "Content-Type: application/json" \
  -b "session=<cookie>" \
  -d '{"mode": "cascade_apps"}'
```

**Option C — handle apps one by one, then delete the user**

```bash
curl -X POST "https://<host>/internal/admin/apps/12/transfer" \
  -H "Content-Type: application/json" \
  -b "session=<cookie>" \
  -d '{"new_owner_id": 7}'

curl -X DELETE "https://<host>/internal/admin/users/42" \
  -b "session=<cookie>"
```

### Check owned apps before deleting

```bash
curl "https://<host>/internal/admin/users/42" \
  -b "session=<cookie>"
```

The `owned_apps_count` field shows the count.

---

## Known Limitations

- **In-flight requests**: deleting an app serving an inference request is a hard delete. In-flight requests are not drained.
- **Tokens**: a deleted user's access token stays valid until it expires (typically 30 minutes). Refresh tokens are revoked by the DB cascade. In LOCAL auth mode, `POST /internal/admin/users/{user_id}/revoke-sessions` can end sessions before deletion.
- **SaaS Stripe**: deleting a SaaS user removes the `subscriptions` row but does not cancel the Stripe subscription. Cancel it manually first.
- **Checkpointer threads**: standalone `Conversation` rows are anonymised. LangGraph checkpointer threads are cleaned only when their agent or app is deleted.

---

## See Also

- [Authentication Guide](authentication.md) — Session auth, LOCAL mode, and omniadmin configuration
- [Role Authorization](../reference/role-authorization.md) — RBAC roles and the `require_min_role` decorator
- [Internal API](../api/internal-api.md) — Admin endpoint reference
- [Database Schema](../architecture/database.md) — ORM models and Alembic migrations
