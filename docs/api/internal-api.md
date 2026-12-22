# Internal API

> Part of [Mattin AI Documentation](../README.md)

## Overview

The **Internal API** (`/internal/*`) provides endpoints for **frontend-to-backend communication** in the Mattin AI web application. All endpoints use **session-based authentication** (OIDC or LOCAL mode) and enforce **role-based access control** (RBAC).

**Base URL**: `http://localhost:8000/internal` (dev) or `https://your-domain.com/internal` (production)

**Authentication**: Session cookie (set after OIDC login or LOCAL email+password login)

**OpenAPI Docs**: `http://localhost:8000/docs/internal`

## Authentication

### Session-Based Auth

After a successful login, session cookies are set. All Internal API requests must include these cookies. Mutating requests (POST, PUT, PATCH, DELETE) to `/internal` that are cookie-authenticated require the `X-CSRF-Token` header — read the value from the `csrf_token` cookie. The paths `/auth/login` and `/auth/set-password` are exempt (no session cookie exists yet at those points). Bearer and `X-API-KEY` requests bypass CSRF enforcement entirely.

**OIDC Flow**:

```
1. User clicks "Login" → Redirect to /internal/auth/login
2. Backend redirects to Azure Entra ID
3. User authenticates with provider
4. Provider redirects to /internal/auth/callback with auth code
5. Backend exchanges code for tokens; user info read from id_token
6. Session cookie set → User redirected to app
```

**LOCAL Mode** (email+password):

```
1. POST /internal/auth/login  {"email": "...", "password": "..."}
2. Backend validates credentials; exponential lockout after repeated failures
3. access_token, refresh_token, csrf_token cookies set → Login complete
4. POST /internal/auth/refresh  (path-scoped refresh_token cookie sent automatically)
   → New access_token and refresh_token issued; old refresh_token is retired
```

### get_current_user Dependency

All internal endpoints use the `get_current_user_oauth` dependency:

```python
from routers.internal.auth_utils import get_current_user_oauth

@router.get("/")
async def list_agents(
    auth_context: AuthContext = Depends(get_current_user_oauth),
    db: Session = Depends(get_db)
):
    user_id = auth_context.user_id
    # ...
```

**Returns**: `AuthContext` with user info (`user_id`, `email`, `name`, `role`)

### Role-Based Access Control

Endpoints enforce minimum role requirements via `require_min_role`:

```python
from routers.controls.role_authorization import require_min_role, AppRole

@router.post("/")
async def create_agent(
    role: AppRole = Depends(require_min_role("editor")),
    db: Session = Depends(get_db)
):
    # Only users with 'editor' role or higher can access
    ...
```

**Role hierarchy**: `omniadmin > owner > administrator > editor > viewer > user > guest`

## Endpoints

### Apps & Workspaces

**Base**: `/internal/apps`

| Method | Endpoint | Purpose | Min Role |
|--------|----------|---------|----------|
| GET | `/` | List user's apps | user |
| POST | `/` | Create new app | user |
| GET | `/{app_id}` | Get app details | viewer |
| PUT | `/{app_id}` | Update app settings (the LangSmith key can only be changed by the owner: 403 otherwise; omitting it keeps the stored key; `default_embedding_service_id` omitted = unchanged, `null` = clear; `chat_code_interpreter_enabled` boolean, omitted = unchanged, `null` = 422) | administrator |
| DELETE | `/{app_id}` | Delete app | owner |
| GET | `/{app_id}/usage` | Get app usage stats | viewer |
| POST | `/{app_id}/export` | Export full app configuration | viewer |
| POST | `/preview-import` | Preview app import | user |
| POST | `/import` | Import full app configuration | user |

**Example: List Apps**

```http
GET /internal/apps
Cookie: session=...

Response:
[
  {
    "app_id": 1,
    "name": "My Workspace",
    "slug": "my-workspace",
    "owner_id": 123,
    "create_date": "2024-01-15T10:30:00Z"
  }
]
```

### App Export and Import

**Export**: `POST /internal/apps/{app_id}/export`

- Returns a JSON export with app configuration and component definitions.
- Secrets are sanitized; heavy data and conversations are excluded.

**Preview Import**: `POST /internal/apps/preview-import`

- Upload an export file to preview components, dependencies, and warnings.
- Read-only; no database changes.

**Import**: `POST /internal/apps/import`

- Upload an export file to create a new app from the configuration.
- Supports conflict handling and optional component selection.

See [App Export and Import](../guides/app-export-import.md) for details.

### Collaboration

**Base**: `/internal/collaboration`

| Method | Endpoint | Purpose | Min Role |
|--------|----------|---------|----------|
| GET | `/apps/{app_id}/collaborators` | List collaborators | viewer |
| POST | `/apps/{app_id}/invite` | Invite user to app | administrator |
| PUT | `/collaboration/{collab_id}/accept` | Accept invitation | (invited user) |
| DELETE | `/collaboration/{collab_id}` | Remove collaborator | administrator |

### Agents

**Base**: `/internal/agents`

| Method | Endpoint | Purpose | Min Role |
|--------|----------|---------|----------|
| GET | `/` | List agents in app | viewer |
| POST | `/` | Create new agent | editor |
| GET | `/{agent_id}` | Get agent details | viewer |
| PUT | `/{agent_id}` | Update agent | editor |
| DELETE | `/{agent_id}` | Delete agent | editor |
| POST | `/{agent_id}/chat` | Execute agent chat (sync) | viewer |
| POST | `/{agent_id}/chat/stream` | Execute agent chat (SSE stream) | viewer |
| POST | `/{agent_id}/reset` | Reset conversation | viewer |
| GET | `/{agent_id}/conversation-history` | Get conversation history | viewer |
| POST | `/{agent_id}/upload-file` | Upload file for chat | viewer |
| GET | `/{agent_id}/files` | List attached files | viewer |
| DELETE | `/{agent_id}/files/{file_id}` | Remove attached file | viewer |
| GET | `/{agent_id}/files/{file_id}/download` | Download file | viewer |
| GET | `/{agent_id}/mcp-usage` | List MCP servers using agent | viewer |
| POST | `/{agent_id}/export` | Export agent configuration | viewer |
| POST | `/preview-import` | Preview agent import | administrator |
| POST | `/import` | Import agent from file | administrator |
| PATCH | `/{agent_id}/marketplace-visibility` | Update marketplace visibility | editor |
| GET | `/{agent_id}/marketplace-profile` | Get marketplace profile | viewer |
| POST | `/{agent_id}/marketplace-profile` | Create/update marketplace profile | editor |
| GET | `/{agent_id}/effective-tools` | Tools the agent is built with + tool-permissions status | viewer |

### Middlewares and tool permissions

**Base**: `/internal/apps/{app_id}/middlewares` (agents are under `/internal/apps/{app_id}/agents`)

| Method | Endpoint | Purpose | Min Role |
|--------|----------|---------|----------|
| GET | `/` | List middlewares of the app | viewer |
| GET | `/{middleware_id}` | Get one (full config, including a tool policy) | viewer |
| POST | `/{middleware_id}` | Create (`middleware_id` = `0`) or update | administrator |
| DELETE | `/{middleware_id}` | Delete (detaches it from its agents) | administrator |
| POST | `/{middleware_id}/export` | Export as JSON | viewer |
| POST | `/import` | Import a middleware file (max 1 MiB, else `413`) | administrator |

Tool-permissions read endpoints (both min role **viewer**, both read-only):

| Method | Endpoint | Purpose |
|--------|----------|---------|
| GET | `/internal/apps/{app_id}/tool-catalog` | Tool names a policy of this App can name |
| GET | `/internal/apps/{app_id}/agents/{agent_id}/effective-tools` | Effective tools of an agent and its policy status |

A middleware of type `tool_authorization` ("Tool permissions") holds a **`ToolAuthorizationConfig`**; behaviour, limits and risks: [Agent System](../ai/agent-system.md#tool-permissions-tool_authorization).

```json
{
  "middleware_type": "tool_authorization",
  "name": "Docs only",
  "config": {
    "default": "deny",
    "mode": "observe",
    "tools": {
      "search_docs_12": {},
      "read_file": {"allow_unknown_args": false,
                    "args": {"path": {"type": "subpath", "root": "/workspace"},
                             "limit": {"type": "range", "min": 1, "max": 100}}},
      "server:web_search": {}
    }
  }
}
```

`default`: `deny` | `allow` (default `deny`). `mode`: `enforce` | `observe` (default `observe`). `tools`: map of exact tool name to `{args: {<arg>: <rule>}, allow_unknown_args}`. Rule `type` is one of `any`, `exact` (`value`), `one_of` / `not_one_of` (`values`), `pattern` / `regex` (`pattern`), `range` (`min`/`max`, at least one), `subpath` (`root`), `url_safe` (`allow_domains`), `url_pattern` (`pattern`), `cidr` (`cidr`), `shlex` (`allow`). Unknown fields are rejected.

**Validation errors.** An invalid policy returns `422` with a message of the form `invalid config for tool_authorization (<path>): <fixed reason>`, where `<path>` is `tools.<tool>.args.<arg>[.<field>]` (or `tools`, `config`). The text never echoes the submitted values (422 bodies of this router are scrubbed). Tool names that contain `.` make the path ambiguous. If the policy engine cannot load, the write returns `503 TOOL_POLICY_UNAVAILABLE`.

**Import.** `POST /import` rejects files over **1 MiB** with `413`. A policy that does not validate (including colliding tool-agent renames) returns `422` with a plain-text `detail` (`<path>: <reason>`, no `error_code`); the import of a whole App or an agent with an invalid policy also answers `422`/`503` instead of a `success=false` summary. See the non-atomic import note in [Agent System](../ai/agent-system.md#limits-and-accepted-risks).

#### `GET /internal/apps/{app_id}/tool-catalog`

Platform and provider tools a policy can name (retrievers of the App's silos, workspace, skill and sandbox tools, `server:<name>` tools). Not per agent, no network access. Cache it per App on the client.

```json
{"tools": [
  {"name": "read_file", "group": "platform",
   "args_schema": {"properties": {"path": {"type": "string"}}, "required": ["path"]}},
  {"name": "server:web_search", "group": "server", "args_schema": null}
]}
```

`group`: `platform` | `server`. `args_schema` is null for tools without a static input model. Argument names come from the tool's call schema (no aliases).

#### `GET /internal/apps/{app_id}/agents/{agent_id}/effective-tools`

The tools the agent is built with and what its policy does with each. Call it on demand (agent detail, policy editor), not per card in a list. MCP tools are **not** enumerated (no connection is made): only their configs. Never contains URLs, headers or credentials.

```json
{
  "agent_id": 7,
  "policy_status": "valid",
  "policy": {"middleware_id": 3, "name": "Docs only", "mode": "observe", "default": "deny"},
  "tools": [
    {"name": "search_docs_12", "group": "platform", "status": "allowed", "hitl": false, "contexts": ["root"]},
    {"name": "a2a_Invoice_Bot", "group": "a2a", "status": "denied", "hitl": true, "contexts": ["root", "sub_agent"]}
  ],
  "mcp_configs": [{"config_id": 2, "name": "Jira"}],
  "orphan_rules": [],
  "unverified_rules": ["jira_search"],
  "reserved_rule_names": []
}
```

| Field | Values / meaning |
|---|---|
| `policy_status` | `none` (no tool-permissions middleware), `valid`, `invalid` (stored config fails validation), `unavailable` (policy engine cannot load, so it could not be validated). `policy` is null when there is no middleware; otherwise it names the middleware and `mode`/`default` are null when the policy is `invalid` or `unavailable`. The endpoint never fails because of a broken policy (404 only for an agent that is not in the App, including the hidden App Chat agent) |
| `tools[].group` | `agent` (sub-agent), `a2a`, `platform`, `server` |
| `tools[].status` | Result **of the policy**, not of enforcement: `allowed`, `restricted` (has argument rules), `denied`; null without a valid policy. With `policy.mode == "observe"`, `denied` means "would be denied". Server tools are only `allowed`/`denied` |
| `tools[].hitl` | A human-approval rule gates this tool |
| `tools[].contexts` | `root` (agent runs directly) and/or `sub_agent` (it is `is_tool`, built differently) |
| `orphan_rules` | Rules that match no tool of the agent and cannot be an MCP tool |
| `unverified_rules` | Rules that name no known tool but may match a tool of an MCP server (not enumerated) |
| `reserved_rule_names` | Rules with no matching tool whose name is reserved (platform / sub-agent / A2A / retriever names or shapes): an MCP tool with that name is dropped for agents with a policy, so the rule is never used |

Notes: code-interpreter entries (`<language>_repl`, sandbox built-ins) are the **possible** set (the provider is not resolved); only `playground_content_retriever_0` is listed. A VIEWER sees the `a2a_<name>` names of connections whose credentials they cannot see (name only).

#### Errors and events

| Where | Code | Meaning |
|---|---|---|
| HTTP (chat, marketplace, public API, ...) | `409` `error_code: "TOOL_POLICY_INVALID"` | Stored policy no longer validates, or a tool-name collision. Fixed message, no reason |
| HTTP | `503` `error_code: "TOOL_POLICY_UNAVAILABLE"` + `Retry-After: 30` | Policy engine could not load or a warrant could not be minted |
| SSE `error` | `data.code`: `tool_policy_invalid` / `tool_policy_unavailable` (lower case) | Same two causes; also `extra.error_kind` |

SSE events added to the agent stream:

- `tool_denied`: a policy blocked (or, in `observe`, would block) a call. Playground and App Chat channels: `{tool_call_id, tool, ref, code, field?, mode, enforced, subagent_id?, subagent_name?, parent_tool_name?, raw_tool_call_id?}` (`code`: `tool_not_allowed`, `constraint_violation`, `missing_argument`, `expired`, `invalid_arguments`, `evaluation_error`, `policy_denied`; `field` is an argument name, never a value). Any other channel (public API, marketplace, platform chatbot): `{tool_call_id, tool, ref}` only, and no event for `observe`.
- `tool_end` carries `outcome: "denied"` for a call the policy blocked (alongside the existing `"rejected"` for human approval).

**Metrics responses** (`/internal/admin/metrics`, `/internal/apps/{app_id}/metrics`, `/internal/apps/{app_id}/agents/{agent_id}/metrics`; scopes are platform admin / app administrator / agent editor, so `observe` counts are never shown to non-members): summary adds `tool_denied` and `tool_would_deny`; each row of the tools table adds `denied`, `would_deny`, `denied_by_reason` and `would_deny_by_reason` (maps from reason to count). A denied call is stored with status `DENIED`; an observe-mode would-deny is a normal row with `policy_would_deny = true`. An `invalid_arguments` call is an `ERROR` row: it counts as an error and stays in the error-rate denominator (`errors / (calls - denied)`), but is excluded from average/p95 latency like `DENIED` rows. In `observe`, an `evaluation_error` is counted as would-deny with reason `evaluation_error`; a would-deny without a reason is reported under `unknown` in the `*_by_reason` maps.

### Marketplace

**Base**: `/internal/marketplace`

| Method | Endpoint | Purpose | Auth |
|--------|----------|---------|------|
| GET | `/agents` | Browse catalog | authenticated |
| GET | `/agents/{agent_id}` | Agent detail | authenticated |
| GET | `/categories` | List categories | authenticated |
| POST | `/agents/{agent_id}/conversations` | Start conversation | authenticated |
| GET | `/conversations` | List user conversations | authenticated |
| GET | `/conversations/{id}` | Get conversation + history | authenticated |
| POST | `/conversations/{id}/chat` | Send message | authenticated |
| POST | `/agents/{agent_id}/rate` | Rate agent (1–5 stars) | authenticated |
| GET | `/agents/{agent_id}/my-rating` | Get own rating | authenticated |
| GET | `/quota-usage` | Monthly call quota status | authenticated |
| POST | `/conversations/{id}/upload-file` | Upload file to conversation | authenticated |
| GET | `/conversations/{id}/files` | List conversation files | authenticated |
| DELETE | `/conversations/{id}/files/{file_id}` | Remove file from conversation | authenticated |
| GET | `/conversations/{id}/files/{file_id}/download` | Get signed download URL for a conversation file | authenticated |

See [Agent Marketplace](../guides/marketplace.md) for the full workflow.

**Example: Create Agent**

```http
POST /internal/agents?app_id=1
Cookie: session=...
Content-Type: application/json

{
  "name": "Customer Support Bot",
  "description": "Answers customer questions",
  "system_prompt": "You are a helpful assistant.",
  "service_id": 1,
  "silo_id": 2,
  "temperature": 0.7
}

Response:
{
  "agent_id": 10,
  "name": "Customer Support Bot",
  "app_id": 1,
  ...
}
```

**Example: Chat with Agent**

```http
POST /internal/agents/10/chat?app_id=1
Cookie: session=...
Content-Type: multipart/form-data

message=How do I reset my password?
files=@screenshot.png

Response: (Server-Sent Events stream)
data: {"type":"token","content":"To"}
data: {"type":"token","content":" reset"}
data: {"type":"token","content":" your"}
...
data: {"type":"done"}
```

### Silos & Vector Stores

**Base**: `/internal/silos`

#### CRUD

| Method | Endpoint | Purpose | Min Role |
|--------|----------|---------|----------|
| GET | `/` | List silos in app | viewer |
| POST | `/` | Create new silo | editor |
| GET | `/{silo_id}` | Get silo details | viewer |
| PUT | `/{silo_id}` | Update silo | editor |
| DELETE | `/{silo_id}` | Delete silo | editor |
| POST | `/{silo_id}/export` | Export silo configuration (structure only, no vectors) | viewer |

> **Immutability**: `vector_db_type` and `embedding_service_id` cannot be changed after silo creation.

#### Playground & Search

| Method | Endpoint | Purpose | Min Role |
|--------|----------|---------|----------|
| POST | `/{silo_id}/search` | Semantic search with full retriever controls | viewer |
| GET | `/{silo_id}/documents/neighbors` | Neighboring chunks from same source document | viewer |
| GET | `/{silo_id}/metadata/{field}/values` | Distinct values for a metadata field (autocomplete) | viewer |
| POST | `/{silo_id}/documents/count` | Count documents matching a filter (dry-run) | editor |
| DELETE | `/{silo_id}/documents` | Bulk delete by document IDs | editor |
| POST | `/{silo_id}/resources/{resource_id}/reindex` | Reindex a repository resource | editor |

**Example: Semantic Search**

```http
POST /internal/silos/1/search?app_id=1
Cookie: session=...
Content-Type: application/json

{
  "query": "password reset procedure",
  "limit": 10,
  "search_type": "similarity",
  "filter_metadata": { "source_type": { "$eq": "pdf" } }
}
```

Supported `search_type` values: `similarity` (default), `similarity_score_threshold`, `mmr`.

Additional fields for each type:
- `score_threshold` (float 0–1) — only with `similarity_score_threshold`
- `fetch_k` (int), `lambda_mult` (float 0–1) — only with `mmr`
- `min_content_length`, `max_content_length` (int) — filter by chunk character count

The response includes an `X-Server-Time-Ms` header indicating server-side processing time.

**Response**:
```json
{
  "query": "password reset procedure",
  "results": [
    { "page_content": "...", "metadata": { "resource_id": 42, ... }, "score": 0.87 }
  ],
  "total_results": 1,
  "filter_metadata": { "source_type": { "$eq": "pdf" } }
}
```

**Example: Get Neighboring Chunks**

```http
GET /internal/silos/1/documents/neighbors?app_id=1&source_type=resource&source_id=42
Cookie: session=...
```

`source_type` must be `media` or `resource`. Returns all chunks from the same source ordered by `chunk_index` (media) or `page` (resource).

**Example: Get Metadata Field Values**

```http
GET /internal/silos/1/metadata/source_type/values?app_id=1&prefix=p&limit=20
Cookie: session=...
```

Powers autocomplete in the filter builder. `limit` is clamped to 1–500 (default 100).

**Example: Count Documents (Dry-run)**

```http
POST /internal/silos/1/documents/count?app_id=1
Cookie: session=...
Content-Type: application/json

{
  "filter_metadata": { "language": { "$eq": "en" } },
  "min_content_length": 100
}
```

Used as dry-run before delete-by-filter. Returns `{ "count": N, "filter_applied": true }`.

**Example: Create Silo**

```http
POST /internal/silos?app_id=1
Cookie: session=...
Content-Type: application/json

{
  "name": "Knowledge Base",
  "description": "Company documentation",
  "vector_db_type": "PGVECTOR",
  "embedding_service_id": 1
}
```

### Repositories

**Base**: `/internal/repositories`

| Method | Endpoint | Purpose | Min Role |
|--------|----------|---------|----------|
| GET | `/` | List repositories in app | viewer |
| POST | `/` | Create new repository | editor |
| GET | `/{repo_id}` | Get repository details | viewer |
| PUT | `/{repo_id}` | Update repository | editor |
| DELETE | `/{repo_id}` | Delete repository | editor |
| POST | `/{repo_id}/files` | Upload file to repository | editor |
| DELETE | `/{repo_id}/files/{file_id}` | Delete file | editor |

**Example: Upload File**

```http
POST /internal/repositories/5/files?app_id=1
Cookie: session=...
Content-Type: multipart/form-data

file=@document.pdf
folder_id=null

Response:
{
  "resource_id": 42,
  "filename": "document.pdf",
  "file_size": 1024000,
  "status": "processing"
}
```

### Domains

**Base**: `/internal/domains`

| Method | Endpoint | Purpose | Min Role |
|--------|----------|---------|----------|
| GET | `/` | List domains in app | viewer |
| POST | `/` | Create new domain | editor |
| GET | `/{domain_id}` | Get domain details | viewer |
| PUT | `/{domain_id}` | Update domain | editor |
| DELETE | `/{domain_id}` | Delete domain | editor |
| POST | `/{domain_id}/crawl` | Start crawling domain | editor |

### AI Services

**Base**: `/internal/ai_services`

| Method | Endpoint | Purpose | Min Role |
|--------|----------|---------|----------|
| GET | `/` | List AI services in app | viewer |
| POST | `/` | Create new AI service | editor |
| GET | `/{service_id}` | Get AI service details | viewer |
| PUT | `/{service_id}` | Update AI service | editor |
| DELETE | `/{service_id}` | Delete AI service | editor |

**Example: Create AI Service**

```http
POST /internal/ai_services?app_id=1
Cookie: session=...
Content-Type: application/json

{
  "name": "GPT-4 Service",
  "provider": "openai",
  "model": "gpt-4-turbo",
  "api_key": "sk-...",
  "temperature": 0.7,
  "max_tokens": 4096
}
```

### Embedding Services

**Base**: `/internal/embedding_services`

| Method | Endpoint | Purpose | Min Role |
|--------|----------|---------|----------|
| GET | `/` | List embedding services | viewer |
| POST | `/` | Create new embedding service | editor |
| GET | `/{service_id}` | Get embedding service details | viewer |
| PUT | `/{service_id}` | Update embedding service | editor |
| DELETE | `/{service_id}` | Delete embedding service | editor |

### Service End of Service

AI, embedding and sandbox services carry an optional planned end of service (see [Service End of Service](../guides/chat-bot/kb-ai-services.md#service-end-of-service)).

**Fields** (returned by list/detail endpoints, accepted by create/update):

| Field | Type | Notes |
|-------|------|-------|
| `end_of_service_at` | ISO-8601 datetime \| null | Stored as UTC. A date-only value from the UI means 00:00 UTC of that day |
| `deprecation_notice` | string \| null | Max 1000 chars. Control, format and line-separator characters are replaced with spaces |
| `lifecycle_status` | `active` \| `deprecated` \| `retired` | Read-only, computed at read time |

On create/update, an omitted lifecycle field keeps its stored value; an explicit `null` clears it. Assigning a retired service to a field that did not already reference it is rejected with a 4xx error whose `detail` explains why; an unchanged reference is kept.

**Endpoints**:

| Method | Endpoint | Purpose | Min Role |
|--------|----------|---------|----------|
| GET | `/internal/apps/{app_id}/ai-services/{id}/used-by` | What uses the AI service | viewer |
| GET | `/internal/apps/{app_id}/embedding-services/{id}/used-by` | What uses the embedding service | viewer |
| GET | `/internal/apps/{app_id}/sandbox-services/{id}/used-by` | What uses the sandbox service | viewer |
| POST | `/internal/apps/{app_id}/ai-services/{id}/move-agents` | Bulk move agents to another AI service | administrator |
| GET | `/internal/admin/system-ai-services/{id}/used-by` | Same, system AI service | platform admin |
| GET | `/internal/admin/system-embedding-services/{id}/used-by` | Same, system embedding service | platform admin |
| GET | `/internal/admin/system-sandbox-services/{id}/used-by` | Same, system sandbox service | platform admin |

`used-by` returns `{service_id, service_name, kind, is_system, lifecycle_status, end_of_service_at, deprecation_notice, agents[], silos[], repositories[], middlewares[], scheduled_tasks[], apps_using_as_default[]}`. `agents[].roles` lists how the service is used (`llm`, `ocr_vision`, `transcription`, `video`, `media_embedding`, `silo_embedding`, `sandbox`, `sandbox_app_default`); `apps_using_as_default` is filled for sandbox services (Apps whose default sandbox it is) and for embedding services (Apps whose `default_embedding_service_id`, used by the App Chat to index attachments, it is).

`move-agents` body: `{"target_service_id": 7, "expected_count": 12}`. It moves only the agents' main LLM. If `expected_count` is given and differs from the number of agents actually moved, the response is `409` and nothing changes (checked atomically, rolled back). Response: `{"moved_agent_ids": [...], "count": 12}`.

**Warnings**: agent, silo, repository and scheduled task responses include `lifecycle_warnings[]` (`service_id`, `service_name`, `kind`, `role`, `via`, `lifecycle_status`, `end_of_service_at`, `deprecation_notice`) for deprecated or retired services they depend on, directly or through a silo or middleware. For sandbox services `kind` is `sandbox` and `via` is `app default` when inherited from the App.

**Retired service error** (`409`, also on the [public API](public-api.md)):

```json
{ "detail": "Service GPT-4 was retired on 2026-09-30. <notice>", "error_code": "SERVICE_RETIRED" }
```

Streaming chat sends an SSE `error` event with `code: "service_retired"`. Test connection is never blocked.

### Conversations

**Base**: `/internal/conversations`

| Method | Endpoint | Purpose | Min Role |
|--------|----------|---------|----------|
| GET | `/` | List user's conversations | viewer |
| GET | `/{conversation_id}` | Get conversation history | viewer |
| DELETE | `/{conversation_id}` | Delete conversation | viewer |

### App Chat

**Base**: `/internal/apps/{app_id}/chat` — every route requires `viewer`. Full reference (selection, SSE events, errors, isolation): [App Chat](../ai/app-chat.md).

| Method | Endpoint | Purpose |
|--------|----------|---------|
| GET | `/options` | Models, sources, skills and MCP configs the caller can pick, the caller's default, `attachment_indexing {enabled, reason}` and `code_interpreter {enabled, reason}` |
| GET / PUT | `/defaults` | The caller's default selection |
| GET / POST | `/conversations` | List / create the caller's conversations |
| GET / PATCH / DELETE | `/conversations/{id}` | History with per-message turn snapshot / rename / delete |
| POST | `/conversations/{id}/reset` | Forget history, keep selection |
| POST | `/stream` | Send a message (SSE; multipart: `message`, `selection`, `conversation_id?`, `files?`) |
| POST | `/messages` | Send a message (single JSON answer) |
| POST / GET | `/conversations/{id}/files` | Upload / list conversation files |
| DELETE | `/conversations/{id}/files/{file_id}` | Remove a file |
| GET | `/conversations/{id}/files/{file_id}/download` | Signed link, expires in 5 minutes |

Errors use `{detail, error_code}`: 404 `NOT_FOUND` for anything not owned by the caller, 409 `SERVICE_RETIRED`, 409 `CONVERSATION_BUSY` (another turn of the conversation is in flight; `Retry-After: 5`), 403 on a frozen App, 413 over the App's file size limit, 422 for malformed JSON form fields. One turn at a time per conversation. Chat conversations are not served by `/internal/conversations`.

### MCP Configs

**Base**: `/internal/mcp_configs`

| Method | Endpoint | Purpose | Min Role |
|--------|----------|---------|----------|
| GET | `/` | List MCP configs in app | viewer |
| POST | `/` | Create new MCP config | editor |
| GET | `/{config_id}` | Get MCP config details | viewer |
| PUT | `/{config_id}` | Update MCP config | editor |
| DELETE | `/{config_id}` | Delete MCP config | editor |

### MCP Servers

**Base**: `/internal/mcp_servers`

| Method | Endpoint | Purpose | Min Role |
|--------|----------|---------|----------|
| GET | `/` | List MCP servers in app | viewer |
| POST | `/` | Create new MCP server | editor |
| GET | `/{server_id}` | Get MCP server details | viewer |
| PUT | `/{server_id}` | Update MCP server | editor |
| DELETE | `/{server_id}` | Delete MCP server | editor |
| POST | `/{server_id}/start` | Start MCP server | editor |
| POST | `/{server_id}/stop` | Stop MCP server | editor |

### Skills

**Base**: `/internal/skills`

| Method | Endpoint | Purpose | Min Role |
|--------|----------|---------|----------|
| GET | `/` | List skills in app | viewer |
| POST | `/` | Create new skill | editor |
| GET | `/{skill_id}` | Get skill details | viewer |
| PUT | `/{skill_id}` | Update skill | editor |
| DELETE | `/{skill_id}` | Delete skill | editor |

**Note**: Skills are legacy and being phased out.

### Output Parsers

**Base**: `/internal/output_parsers`

| Method | Endpoint | Purpose | Min Role |
|--------|----------|---------|----------|
| GET | `/` | List output parsers in app | viewer |
| POST | `/` | Create new output parser | editor |
| GET | `/{parser_id}` | Get output parser details | viewer |
| PUT | `/{parser_id}` | Update output parser | editor |
| DELETE | `/{parser_id}` | Delete output parser | editor |

### Admin

**Base**: `/internal/admin`

All admin endpoints require `OMNIADMIN` (configured via `AICT_OMNIADMINS` env var) or the `admin` platform role. The app-scoped collaborator role (`ADMINISTRATOR`) does not grant access.

#### User Management

| Method | Endpoint | Purpose |
|--------|----------|---------|
| GET | `/users` | List all users (paginated, optional `search` query param) |
| GET | `/users/{user_id}` | Get user details including owned apps count and `is_active` status |
| DELETE | `/users/{user_id}` | Delete user and all associated data |
| POST | `/users/{user_id}/activate` | Activate a deactivated user account |
| POST | `/users/{user_id}/deactivate` | Deactivate an active user account |
| POST | `/users/{user_id}/reset-marketplace-quota` | Reset user's current-month marketplace call count to 0 |
| POST | `/users/local` | **(LOCAL mode)** Create a LOCAL auth user; response includes `user_id` and one-time `set_password_token` |
| POST | `/users/{user_id}/reset-link` | **(LOCAL mode)** Re-issue a set-password token for an existing user |
| POST | `/users/{user_id}/set-password` | **(LOCAL mode)** Force-set a user's password directly (resets lockout, revokes sessions) |
| POST | `/users/{user_id}/revoke-sessions` | **(LOCAL mode)** Revoke all active refresh tokens for a user |

**Example: Activate / Deactivate User**

```http
POST /internal/admin/users/7/activate
Cookie: session=...

Response:
{
  "message": "User user@example.com has been activated successfully",
  "user_id": 7,
  "is_active": true
}
```

**Example: Reset Marketplace Quota**

```http
POST /internal/admin/users/7/reset-marketplace-quota
Cookie: session=...

Response:
{
  "message": "Marketplace quota reset successfully",
  "user_id": 7,
  "user_email": "user@example.com",
  "previous_count": 14,
  "new_count": 0,
  "reset_by": "admin@example.com",
  "timestamp": "2026-03-30T10:00:00Z"
}
```

#### System Statistics

| Method | Endpoint | Purpose |
|--------|----------|---------|
| GET | `/stats` | Platform-wide statistics (users, apps, agents, API keys) |

**Example: Get Stats**

```http
GET /internal/admin/stats
Cookie: session=...

Response:
{
  "total_users": 42,
  "active_users": 38,
  "inactive_users": 4,
  "total_apps": 17,
  "total_agents": 89,
  "total_api_keys": 31,
  "active_api_keys": 28,
  "inactive_api_keys": 3,
  "recent_users": [...],
  "users_with_apps": 12
}
```

#### System Settings

Settings are resolved in priority order: **env var → database override → default** (from `system_defaults.yaml`).

| Method | Endpoint | Purpose |
|--------|----------|---------|
| GET | `/settings` | List all settings with resolved values, types, and sources |
| PUT | `/settings/{key}` | Override a setting value in the database |
| DELETE | `/settings/{key}` | Reset a setting to its default (removes DB override) |

**Example: List Settings**

```http
GET /internal/admin/settings
Cookie: session=...

Response:
[
  {
    "key": "marketplace_call_quota",
    "value": "100",
    "type": "integer",
    "category": "marketplace",
    "description": "Maximum API calls per user per month to marketplace agents. 0 = unlimited.",
    "resolved_value": 100,
    "source": "db"
  }
]
```

**Example: Update a Setting**

```http
PUT /internal/admin/settings/marketplace_call_quota
Cookie: session=...
Content-Type: application/json

{ "value": "200" }
```

See [Database Schema — SystemSetting](../architecture/database.md) for the full list of built-in settings.

### OCR

**Base**: `/internal/ocr`

| Method | Endpoint | Purpose | Min Role |
|--------|----------|---------|----------|
| POST | `/extract` | Extract text from image | viewer |

### Folders

**Base**: `/internal/folders`

| Method | Endpoint | Purpose | Min Role |
|--------|----------|---------|----------|
| GET | `/` | List folders in repository | viewer |
| POST | `/` | Create new folder | editor |
| DELETE | `/{folder_id}` | Delete folder | editor |

### API Keys

**Base**: `/internal/api_keys`

| Method | Endpoint | Purpose | Min Role |
|--------|----------|---------|----------|
| GET | `/` | List API keys for app | viewer |
| POST | `/` | Create new API key | owner |
| DELETE | `/{key_id}` | Revoke API key | owner |

**Example: Create API Key**

```http
POST /internal/api_keys?app_id=1
Cookie: session=...
Content-Type: application/json

{
  "name": "Production API Key",
  "rate_limit": 100
}

Response:
{
  "key_id": 5,
  "key": "mattin_...",  // Only shown once!
  "name": "Production API Key",
  "rate_limit": 100
}
```

### Marketplace

**Base**: `/internal/marketplace`

Endpoints for browsing and consuming published agents.

#### Catalog

| Method | Endpoint | Purpose | Min Role |
|--------|----------|---------|----------|
| GET | `/agents` | List published agents | user |
| GET | `/agents/{id}` | Get agent detail | user |
| GET | `/categories` | List predefined categories | user |
| GET | `/quota-usage` | Get current user's monthly quota status | user |

**Example: Get Quota Usage**

```http
GET /internal/marketplace/quota-usage
Cookie: session=...

Response:
{
  "call_count": 12,
  "quota": 50,
  "is_exempt": false
}
```

- `call_count`: number of marketplace calls made in the current calendar month
- `quota`: configured monthly limit (`0` = unlimited)
- `is_exempt`: `true` for OMNIADMIN users (quota is never enforced)

**Example: Browse Marketplace**

```http
GET /internal/marketplace/agents?search=support&category=customer_support&page=1&per_page=12
Cookie: session=...

Response:
{
  "items": [
    {
      "agent_id": 42,
      "display_name": "Customer Support Assistant",
      "short_description": "24/7 AI support for common customer inquiries",
      "category": "customer_support",
      "tags": ["support", "customer-service"],
      "icon_url": "https://...",
      "cover_image_url": "https://...",
      "visibility": "public"
    }
  ],
  "total": 15,
  "page": 1,
  "per_page": 12
}
```

**Example: Get Agent Detail**

```http
GET /internal/marketplace/agents/42
Cookie: session=...

Response:
{
  "agent_id": 42,
  "display_name": "Customer Support Assistant",
  "short_description": "24/7 AI support for common customer inquiries",
  "long_description": "# About\n\nThis agent helps with...\n\n## Features\n\n- FAQ responses\n- Order tracking\n- Return processing",
  "category": "customer_support",
  "tags": ["support", "customer-service", "FAQ"],
  "icon_url": "https://...",
  "cover_image_url": "https://...",
  "visibility": "public"
}
```

**Example: List Categories**

```http
GET /internal/marketplace/categories
Cookie: session=...

Response:
[
  {"key": "customer_support", "label": "Customer Support"},
  {"key": "education", "label": "Education"},
  {"key": "research_analysis", "label": "Research & Analysis"},
  {"key": "content_creation", "label": "Content Creation"},
  {"key": "development_tools", "label": "Development Tools"},
  {"key": "business_finance", "label": "Business & Finance"},
  {"key": "health_wellness", "label": "Health & Wellness"},
  {"key": "other", "label": "Other"}
]
```

#### Conversations

| Method | Endpoint | Purpose | Min Role |
|--------|----------|---------|----------|
| POST | `/agents/{id}/conversations` | Start new conversation | user |
| GET | `/conversations` | List user's conversations | user |
| GET | `/conversations/{id}` | Get conversation history | user |
| POST | `/conversations/{id}/chat` | Send message | user |
| POST | `/conversations/{id}/upload-file` | Upload file for use in conversation | user |
| GET | `/conversations/{id}/files` | List files attached to conversation | user |
| DELETE | `/conversations/{id}/files/{file_id}` | Remove a file from conversation | user |
| GET | `/conversations/{id}/files/{file_id}/download` | Get signed download URL for a file | user |

**Example: Start Conversation**

```http
POST /internal/marketplace/agents/42/conversations
Cookie: session=...

{
  "title": "Help with product returns"  // optional
}

Response:
{
  "conversation_id": 101,
  "agent_id": 42,
  "title": "Help with product returns",
  "source": "marketplace",
  "create_date": "2026-02-23T10:00:00Z"
}
```

**Example: Send Message**

```http
POST /internal/marketplace/conversations/101/chat
Cookie: session=...

{
  "message": "How do I return a product?"
}

Response:
{
  "response": "To return a product, please follow these steps...",
  "conversation_id": 101,
  "message_count": 2
}
```

**Example: List My Conversations**

```http
GET /internal/marketplace/conversations?page=1&per_page=20
Cookie: session=...

Response:
{
  "items": [
    {
      "conversation_id": 101,
      "agent_id": 42,
      "agent_display_name": "Customer Support Assistant",
      "title": "Help with product returns",
      "message_count": 4,
      "last_message_date": "2026-02-23T10:15:00Z",
      "create_date": "2026-02-23T10:00:00Z"
    }
  ],
  "total": 5,
  "page": 1,
  "per_page": 20
}
```

#### Agent Management

**Base**: `/internal/apps/{app_slug}/agents/{agent_id}`

Endpoints for managing marketplace visibility and profiles (requires agent ownership).

| Method | Endpoint | Purpose | Min Role |
|--------|----------|---------|----------|
| PUT | `/marketplace-visibility` | Update visibility | editor |
| GET | `/marketplace-profile` | Get marketplace profile | viewer |
| PUT | `/marketplace-profile` | Update marketplace profile | editor |

**Example: Set Visibility**

```http
PUT /internal/apps/my-workspace/agents/42/marketplace-visibility
Cookie: session=...

{
  "visibility": "public"  // unpublished | private | public
}

Response:
{
  "agent_id": 42,
  "visibility": "public"
}
```

**Example: Update Marketplace Profile**

```http
PUT /internal/apps/my-workspace/agents/42/marketplace-profile
Cookie: session=...

{
  "display_name": "Customer Support Assistant",
  "short_description": "24/7 AI support for common customer inquiries",
  "long_description": "# About\n\nThis agent helps...",
  "category": "customer_support",
  "tags": ["support", "customer-service", "FAQ"],
  "icon_url": "https://storage.example.com/icons/support.png",
  "cover_image_url": "https://storage.example.com/covers/support-banner.jpg"
}

Response:
{
  "agent_id": 42,
  "display_name": "Customer Support Assistant",
  "short_description": "24/7 AI support for common customer inquiries",
  "long_description": "# About\n\nThis agent helps...",
  "category": "customer_support",
  "tags": ["support", "customer-service", "FAQ"],
  "icon_url": "https://storage.example.com/icons/support.png",
  "cover_image_url": "https://storage.example.com/covers/support-banner.jpg",
  "visibility": "public"
}
```

### User Profile

**Base**: `/internal/user`

| Method | Endpoint | Purpose | Min Role |
|--------|----------|---------|----------|
| GET | `/profile` | Get current user profile | user |
| PUT | `/profile` | Update user profile | user |

### Version

**Base**: `/internal/version`

| Method | Endpoint | Purpose | Min Role |
|--------|----------|---------|----------|
| GET | `/` | Get backend version info | (no auth) |

**Example Response**:

```json
{
  "version": "0.2.37",
  "environment": "development",
  "python_version": "3.11.5"
}
```

## Error Responses

**Standard error format**:

```json
{
  "detail": "Error message"
}
```

**HTTP Status Codes**:

| Code | Meaning |
|------|---------|
| 200 | Success |
| 201 | Created |
| 400 | Bad Request (validation error) |
| 401 | Unauthorized (not authenticated) |
| 403 | Forbidden (insufficient permissions) |
| 404 | Not Found |
| 409 | Conflict (duplicate resource; also `TOOL_POLICY_INVALID`, see [Middlewares and tool permissions](#middlewares-and-tool-permissions)) |
| 413 | Payload too large (middleware import over 1 MiB) |
| 422 | Validation error (also an invalid tool policy, with the field path) |
| 500 | Internal Server Error |
| 503 | Service unavailable (`TOOL_POLICY_UNAVAILABLE`, with `Retry-After: 30`) |

## Pagination

Some list endpoints support pagination:

**Query parameters**:
- `page`: Page number (default: 1)
- `per_page`: Items per page (default: 30, max: 100)

**Response includes**:
```json
{
  "items": [...],
  "total": 150,
  "page": 1,
  "per_page": 30,
  "pages": 5
}
```

## See Also

- [Public API](public-api.md) — External API for programmatic access
- [Backend Architecture](../architecture/backend.md) — Router implementation details
- [Authentication Guide](../guides/authentication.md) — OIDC setup
- [Role Authorization](../reference/role-authorization.md) — RBAC details
