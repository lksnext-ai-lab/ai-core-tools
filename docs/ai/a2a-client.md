# A2A Client: Consuming Remote A2A Agents

> Part of [Mattin AI Documentation](../README.md) · Server side: [A2A Integration](a2a-integration.md) · User guide: [Remote agents (A2A)](../guides/chat-bot/kb-a2a-connections.md)

## Overview

The A2A **client** lets a Mattin agent call an agent hosted elsewhere through the Agent2Agent protocol, the same way [MCP configs](mcp-integration.md) let it call external tool servers. An App administrator creates an **A2A connection** (a pointer to a remote agent card plus credentials) and links it to one or more agents; each linked connection becomes **one tool** the agent's model can call.

- Protocol: **v1.0**, with **v0.3** interfaces accepted for remote agents that only offer them. **JSON-RPC binding only** (no REST/gRPC, no push notifications).
- Calls are **synchronous from the model's view**: the tool blocks until the remote task reaches a terminal or input-required state, then returns text (and files).
- The tool is offered on every agent surface (playground, public API, MCP, A2A server, scheduled tasks, agent-as-tool sub-agents). It is **not** offered in the [App Chat](app-chat.md) (the Chat has no per-turn A2A selection).
- Global kill switch: `A2A_CLIENT_ENABLED=false` (see [Operations](#operations)).

Everything the remote agent sends back is **untrusted** and everything sent to it **leaves Mattin** (see [Security model](#security-model)).

## Architecture

```
Agent run ──► LangChain tool a2a_<name>  (backend/tools/a2a_remote_agent_tool.py, thin wrapper)
                 └─► RemoteAgentCall      (services/a2a_client/remote_call.py: use case)
                       ├─ kill switch, hop limit, outgoing files (outgoing_files.py)
                       ├─ continuity lock + call semaphore, continuity read (continuity.py)
                       ├─ A2ASdkAdapter.send  (sdk_adapter.py: the ONLY module importing the `a2a` SDK)
                       ├─ incoming files (incoming_files.py, file_type_policy.py)
                       └─ result rendering (result_mapping.py) + one `a2a.client.call` log line
```

| Piece | Location |
|-------|----------|
| Model / tables | `backend/models/a2a_connection.py`; migration `a2ac001` (`a2a_connection`, `agent_a2a_connection`, `a2a_connection_context`; adds the `A2A` value to `agent_tool_call_type`) |
| Config | `backend/utils/a2a_client_config.py` (all `A2A_CLIENT_*`), `backend/utils/a2a_hops.py` |
| Internal API | `backend/routers/internal/a2a_connections.py` |
| Services | `backend/services/a2a_client/` (connection, discovery, card policy, export/import, tool assembly) |
| SSRF | `backend/utils/ssrf_guard.py` is a guard shared with other features; only the allowlist-bearing `SsrfPolicy` built from `A2A_CLIENT_ALLOWED_PRIVATE_HOSTS` is specific to the A2A client |

The SDK dependency (`a2a-sdk`, exact pin shared with the server) is touched only by `sdk_adapter.py`. A bump is validated by `tests/integration/a2a_client/test_sdk_client_contract.py` and `tests/unit/services/a2a_client/test_sdk_client_contract_static.py`, in addition to the server contract suites described in [A2A Integration](a2a-integration.md#sdk-pin-and-upgrade-procedure). By convention no module under `backend/` is named `a2a`.

A fresh SDK client is built **per call** over an SSRF-pinned, byte-capped HTTP transport (no redirects followed, no connection reuse), and closed afterwards.

## Connections

### Internal API

Base path `/internal/apps/{app_id}/a2a-connections`.

| Method | Path | Min role | Notes |
|--------|------|----------|-------|
| `GET` | `/` , `/{id}` , `/{id}/usage` | VIEWER | Secrets always masked |
| `POST` | `/{id}/export` | VIEWER | Credential-free connections only; ADMINISTRATOR for any connection that authenticates |
| `POST` | `/` (201) | ADMINISTRATOR | Discovers the card, then saves; rate-limited |
| `PUT` | `/{id}` | ADMINISTRATOR | Partial update (omitted = unchanged, explicit `null` clears `description_override`); compare-and-set on `update_date` |
| `DELETE` | `/{id}` | ADMINISTRATOR | Links and continuity rows cascade |
| `POST` | `/discover` | ADMINISTRATOR | Preview only, nothing saved; rate-limited |
| `POST` | `/{id}/test` | ADMINISTRATOR | Rate-limited |
| `POST` | `/{id}/refresh` | ADMINISTRATOR | Rate-limited |
| `POST` | `/import` | ADMINISTRATOR | No network call |

Errors are `{"detail", "error_code"}` with fixed, URL-free messages ([codes](#error-codes)). Discover, create, network-touching edits, test and refresh share one budget per user and App (counted per backend process): `A2A_CLIENT_ADMIN_RATE_LIMIT_PER_MINUTE` (429, `A2A_RATE_LIMITED`).

**Linking to agents**: `a2a_connection_ids` on the agent create/update schemas (internal and public v1). Omitted = links unchanged; a list replaces them; an unknown or foreign-App id is rejected with 400 `A2A_CONNECTION_NOT_FOUND` and nothing is written. Agent detail returns `a2a_connection_ids`. Linking needs the same role as editing the agent (EDITOR), so EDITORs and App API keys can link any connection of the App, including a `send_files_enabled` one, to any agent (see [accepted risks](#accepted-risks)).

### Discovery, test and refresh

- **Card URL**: a URL ending in `.json` or containing `/.well-known/` is the card itself; otherwise `/.well-known/agent-card.json` is appended. Credentials and a query string in the card URL are rejected (use the API-key scheme for keys).
- **Discover/create** fetch the card (`A2A_CLIENT_CARD_TIMEOUT_S`, `A2A_CLIENT_CARD_MAX_KB`, at most 3 redirects, SSRF-checked on every hop), pick the JSON-RPC interface (prefer `1.0`, then the lowest version above it, then the highest `0.3.x`; no JSON-RPC interface = `A2A_NO_COMPATIBLE_BINDING`, only versions below 0.3 = `A2A_UNSUPPORTED_PROTOCOL_VERSION`) and **pin** `rpc_url`, binding, version and tenant in a stored snapshot. When the card declares an extended card and auth is configured, the extended card is used.
- Preview **warnings**: `AUTH_MISMATCH`, `AUTH_UNSUPPORTED_SCHEME` (OAuth2/OIDC/mTLS are not supported), `EXTENDED_CARD_UNAVAILABLE`, `EXTENDED_CARD_SKIPPED_CROSS_ORIGIN`, `CARD_REDIRECTED_CROSS_ORIGIN`, `INVALID_INPUT_MODES`.
- **Test** re-fetches the card, then probes the pinned endpoint with `GetTask` on an unknown id: a reachable, authorized server answers "task not found", which counts as success. The result lands in `last_verified_at` / `last_verification_status` (`ok` | `error`) / `last_verification_error`. Test never changes the snapshot.
- **Refresh** re-fetches and stores the new snapshot and returns a diff (`rpc_url_changed`, `rpc_origin_now_differs`, `removed_selected_skills`, `security_changed`, `input_modes_changed`). Selected skills that vanished are reported, never dropped. **Refresh never re-pins a different RPC origin**: it keeps the old snapshot and records `A2A_RPC_ORIGIN_NOT_CONFIRMED` until an administrator confirms the new origin through an update.
- A connection is **usable** only when it has a snapshot, a compatible binding, the credentials its scheme needs, and a verified card (`NOT_VERIFIED` rows, e.g. fresh imports, are skipped at tool assembly with one warning per turn). Health columns are written by create, re-discovering updates, test and refresh, never by tool calls.
- The card's **selected skills** narrow the description shown to the model and the accepted input modes.

### Authentication and secrets

| Scheme | Fields |
|--------|--------|
| `none` | - |
| `api_key` | `location` (`header` or `query`), `name`, `value` |
| `bearer` | `token` |
| `basic` | `username`, `password` |

Plus `apply_to_card_fetch` (default off): also send the credentials when fetching the card. Secrets are stored **in plaintext** in `auth_config` (same as MCP configs); the API only ever returns masked values (`****`, last 4 characters for long secrets). Sending a masked value or omitting a secret on update keeps the stored one; `""` clears it. Header names, query keys and values are validated (no forbidden headers, no CR/LF/NUL, latin-1 only). Secrets, URLs with query strings and exception texts are never logged or returned by Mattin's own code (see the library-logging risk below).

### Tool name, description and schema

- **Name**: `a2a_` + the connection name sanitized to `[A-Za-z0-9_-]` (accents stripped, other runs become `_`, at most 64 chars), stored as `tool_name`, unique per App (409 `A2A_NAME_CONFLICT`). **Renaming a connection changes the tool name.** If the name collides with another tool at assembly time, `_<connection_id>` is appended (stable across refreshes). A2A names are reserved before external MCP tools: a colliding MCP tool is dropped with a warning. Approval rules must use the **final** tool name: a rule for the unsuffixed name no longer gates a tool that was suffixed, so check the agent's tools after adding tools whose names start with `a2a_`.
- **Description**: the administrator's `description_override` if set; otherwise a fixed header plus the card name, description and selected skills (each field capped, total 2000 chars) inside a nonce-delimited frame marked as remote and untrusted, with URLs stripped. With files enabled (and no `description_override`) a sentence lists the accepted MIME types; an override replaces the whole description, files sentence included.
- **Input**: `{message: str}`, or `{message: str, files: list[str]}` when `send_files_enabled`. Unknown fields are rejected and the validation error is returned to the model.

### Using a remote agent directly

To "talk to" a remote agent without a local assistant in between, create a thin local agent whose system prompt says "forward the user's message to the remote agent and return its answer verbatim" and whose only tool is the connection.

## Continuity (multi-turn)

When the **root agent has memory** and the turn belongs to a conversation, the remote `contextId` (and a pending `taskId` after `input_required`/`auth_required`) is stored in `a2a_connection_context`, keyed by (conversation, connection), and replayed on the next call so the remote agent keeps its own memory.

- Keys come only from the server-side turn (root agent and conversation), never from model output. The same connection linked to the root agent and to a sub-agent shares one remote context per conversation.
- Terminal outcomes clear the pending task id; a direct reply stores the context id only. Timeouts and errors never store a pending task id.
- If the remote rejects the stored ids (JSON-RPC task/param errors, `A2A_CONTEXT_REJECTED`), the call is retried once with no ids and the row replaced. A remote that answers an unknown context with a **failed task** instead (Mattin's own server does) is reported as failed; the model or user retries after a reset.
- Rows are removed when the conversation, connection, agent or App is deleted (FK cascade); rows are kept while the kill switch is off. Writes are best effort: a failed write is logged (class name only) and the remote result is still returned.
- Agents without memory send no ids: every call is a fresh remote conversation.

## File exchange

Both directions are opt-in and capped. All values are environment variables, see [Environment Variables](../reference/environment-variables.md#a2a-client).

**Sending** (`send_files_enabled`, off by default, ADMINISTRATOR-controlled, forced off on import):

- The model passes `files`: base names or file ids of the conversation's attached files, plus regular files created this turn in the workspace `output/` folder. Path-like refs (`/`, `\`, `..`, absolute) are rejected; ambiguous names are rejected with the ids listed.
- The set is **all-or-nothing**: any problem returns `A2A_FILE_NOT_FOUND`, `A2A_FILE_REJECTED`, `A2A_FILES_TOO_LARGE` or `A2A_FILE_TYPE_NOT_ACCEPTED` and nothing is sent. The MIME type must match the remote card's accepted input modes (wildcards honoured).
- Callers without a user (public API key, MCP) cannot send attached conversation files, only files produced during the turn.
- Caps: `A2A_CLIENT_SEND_MAX_FILES` / `_FILE_BYTES` / `_TOTAL_BYTES`.

**Receiving**:

- Inline bytes, `data:` URLs and `http(s)` URLs are accepted. URLs are downloaded through the SSRF guard with the same allowlist, every redirect re-validated.
- Files are written to the turn's `output/` folder (never overwriting) and returned by the normal end-of-turn file sync. Skipped files are listed in the tool result with a reason: `too_large`, `too_many`, `total_limit`, `time_budget`, `blocked_destination`, `unsupported_scheme`, `unsupported_type`, `download_failed`, `no_workspace`, `write_failed`.
- **Type policy**: a **deny list** on the declared MIME type and the file extension (hygiene only: no content inspection, archives are not unpacked). A file is refused (`unsupported_type`) when either is listed: HTML/XHTML/SVG/XML, JavaScript, executables, installers and packages (Windows, Linux, macOS, Java, Android), shell and Windows scripts (`.bat .cmd .ps1 .vbs .sh ...`), disk images, shortcuts and macro-enabled Office files. Source code of other scripting languages (`.py .php .rb .pl .bash .zsh ...`) is accepted, except a file declared as `application/x-httpd-php`. The list lives in `utils/file_type_policy.py` and also applies to files [agents save to a repository](agent-system.md#saving-files-to-a-repository-save_file_to_repository).
- Caps per call/turn: `A2A_CLIENT_RECEIVE_MAX_FILES` / `_FILE_BYTES` / `_TOTAL_BYTES` / `_TIME_BUDGET_S`. The file count and byte totals are shared by the whole turn (root agent, sub-agents, parallel calls). The filesystem should support hard links (a fallback exists and logs the errno name once per turn).
- **Credentials on downloads**: sent only when the file URL has the same origin as the RPC URL (or the entered card URL, with `apply_to_card_fetch`). A redirect target is never a credential origin.

> **Data leaves Mattin.** The message the model writes, any files it attaches and the remote context id are sent to a third-party service. Only link connections to agents whose users may share that data, and enable file sending only for remote agents you trust with it.

## Security model

### SSRF policy

Card fetches, RPC calls, cancels and file downloads all use a dedicated `SsrfPolicy` built from `A2A_CLIENT_ALLOWED_PRIVATE_HOSTS` (**operator only**: no API or UI exposes or edits it, and it affects no other SSRF-guarded feature). Every resolved IP is checked at connect time, so DNS rebinding cannot reach a blocked address.

- By default private, loopback, link-local, CGNAT, reserved and metadata ranges are blocked (`A2A_BLOCKED_DESTINATION`) and **plain `http`** is rejected. `http` is accepted only for a listed host or an IP literal inside a listed network.
- The list is comma-separated: exact hostnames, IPs and CIDRs, no wildcards, schemes, ports or paths. A malformed entry **fails startup** (a preflight in the backend `CMD` makes the container exit instead of restart-looping workers).
- **A listed hostname trusts its own DNS** for private addresses, on every resolution (it may resolve or rebind to any private address that is not hard-blocked). To pin addresses, list IPs/CIDRs instead of names; a CIDR entry permits only addresses inside it.
- **Hard-blocked ranges** (loopback, link-local including `169.254.169.254`, multicast, unspecified, reserved, cloud metadata literals and IPv6 transition forms) stay blocked for every entry, even when listed or contained in a listed CIDR.
- List only the concrete hosts of your remote agents, never the Docker/Kubernetes internal network or service names (`backend`, `db`, `qdrant`, `opensandbox`): everything listed is reachable from every App's connections. Over-broad entries only log a WARNING at startup.

### Credentials and origins

- Credentials go **only to the RPC origin** (and to the entered card URL's origin, only with `apply_to_card_fetch`). Never to a card-declared different origin, a redirect target or a file URL on another origin.
- A card whose RPC interface is on a **different origin than the card URL** requires explicit confirmation (`confirmed_rpc_origin`, `A2A_RPC_ORIGIN_NOT_CONFIRMED`); the UI asks the administrator to tick a checkbox naming the origin.
- **Retargeting requires re-entering secrets** (`A2A_CREDENTIALS_REQUIRED`): changing the card or RPC origin, the API key name or location, the basic-auth username or the `apply_to_card_fetch` flag never carries a stored secret to the new target: the save is refused with `A2A_CREDENTIALS_REQUIRED` until the secret is re-entered. A scheme change starts clean: the connection is Unusable until a secret is entered.
- **Refresh never re-pins** a new RPC origin (see above).
- Query-string API keys are appended to the URL only for same-origin requests and stripped from every stored or logged URL.

### Export and import

- Export removes every secret by whitelist (only scheme, flag, header/query name, location and username remain) and includes the card snapshot and `send_files_enabled`. **VIEWER can export only connections without credentials**; connections that authenticate need ADMINISTRATOR.
- Agent export carries connection references by name plus the sanitized connection; agent import maps to a same-name connection or creates it; full App export/import includes connections. Below ADMINISTRATOR, agent and App exports leave out connections that use authentication.
- **Imported connections never carry secrets** (masked placeholders in the file are ignored) and never carry `description_override` (it would reach the model unframed). They are `NOT_VERIFIED` until refreshed or updated, with `send_files_enabled` forced **off**. Nothing from the file is trusted as a target: the interface is re-derived from the raw card and must match; a cross-origin RPC is imported unpinned and must be confirmed through an update. The import makes no network call; SSRF at DNS level is enforced at the first real use.

### Accepted risks

| Risk | Notes |
|------|-------|
| Prompt injection via the card and replies | Card fields and replies are attacker-controlled. They are sanitized, capped and framed as untrusted, but framing is **mitigation, not prevention**. |
| URL stripping | Stripping URLs from card text is hygiene, **not the exfiltration boundary** (the platform's tool egress policy and framing are). |
| Files and EDITORs | EDITORs and App API keys can link a `send_files_enabled` connection to **any** agent, including marketplace- or MCP-exposed ones; users' own conversation files can then reach the remote, possibly through prompt injection. Another user's files are never reachable. |
| Hop limit | `A2A_CLIENT_MAX_HOPS` (loop protection, not a security boundary) counts only A2A paths: the outgoing message carries `mattin.ai/hop`, our A2A server refuses incoming hops above the limit, and a caller that omits the key is hop 0. A loop through `/public/v1` or `/mcp/v1` restarts at hop 0; rate limits are the backstop. |
| Shared credentials | A connection has one credential set shared by every agent and user of the App, including published agents. |
| Received files are not content-scanned | The type policy is a deny list on MIME type and extension. Files are served through `/static`, which lacks `X-Content-Type-Options: nosniff` (pre-existing). |
| Library debug logging | The SDK logs full events (including file names) at DEBUG, and httpx/httpcore can log request URLs. Keep `a2a`, `httpx` and `httpcore` at INFO/WARNING, never DEBUG, and prefer header API keys over query keys. |
| `A2A_CONTEXT_REJECTED` | Detected only from JSON-RPC errors (see Continuity). |
| Plaintext secrets | Stored unencrypted, like other connection secrets. |

## Human approval

A2A tools are regular tools: a human-approval rule matches the tool name `a2a_<name>`, and approvals apply to sub-agent A2A tools as well. **Renaming a connection changes the tool name**, so rules that reference the old name stop matching. The connection list API returns `tool_name`. See [Human approval](../guides/human-approval.md).

## Operations

### Limits and timing

- Per call budget: `min(A2A_CLIENT_CALL_TIMEOUT_S, turn deadline)`. The turn deadline is the agent run timeout (`AICT_AGENT_RUN_TIMEOUT_SECONDS`, default **600 s**) minus a 30 s margin, so late calls end with `A2A_TIMEOUT` (plus a best-effort remote `CancelTask`) before the turn guard fires. A call that starts after the deadline is refused locally. Setting `A2A_CLIENT_CALL_TIMEOUT_S` to or above the run timeout logs a startup WARNING.
- **Real worst case** of one call: `A2A_CLIENT_CALL_TIMEOUT_S`, plus up to about 15 s overrun with the defaults when little time is left (1 s minimum send deadline + `A2A_CLIENT_CANCEL_TIMEOUT_S` + 4 s client cleanup), plus continuity DB I/O outside the budget (up to one read, one clear and one write, each bounded by lock + statement timeouts plus the pool timeout), plus up to 10 s waiting for an in-flight continuity write when the turn is cancelled.
- **Configuration is read once at startup** (cached): changing any `A2A_CLIENT_*` variable, including `A2A_CLIENT_ENABLED`, needs a backend restart. Out-of-range or malformed integers fall back to the default; seconds are clamped to their maximum; byte, KB, MB and character caps are at least 1 (`0` means the default). Only the file counts, concurrency and the rate limit treat `0` as unlimited.
- Concurrency: at most `A2A_CLIENT_MAX_CONCURRENT_CALLS` calls hold a permit; the semaphore also covers file materialization and bounds peak memory (a large inline response is parsed with roughly 3x transient memory).

### Known limits

- **Turn deadline from agent build**: it is measured from agent creation, so a streaming turn that spends more than ~30 s before that (long legacy attachment indexing) can still be cut by the stream guard during an A2A call.
- **Concurrency is per loop and per worker**: the effective bound is `workers x event loops x A2A_CLIENT_MAX_CONCURRENT_CALLS`.
- **Continuity is last-writer-wins across workers**: the per-(conversation, connection) lock is in-process; concurrent turns of one conversation on different workers can overwrite each other's remote context.
- **Call timeout vs run timeout**: a `A2A_CLIENT_CALL_TIMEOUT_S` above the run timeout (600 s by default) is effectively capped by the turn deadline.
- A2A tools are not offered in the App Chat; `A2A_CONTEXT_REJECTED` for failed-task answers is not detected.
- The hop limit counts only A2A paths (see accepted risks).

### Logging

Each call emits exactly one INFO record, `a2a.client.call`, also as structured `extra`:

`app_id`, `agent_id`, `connection_id`, `conversation_id`, `state`, `outcome` (`ok`, `input_required`, `auth_required`, `remote_failed`, `timeout`, `error`, `cancelled`, `internal_error`, or a local refusal: `disabled`, `hop_limit`, `file_rejected`), `error_code`, `latency_ms`, `files_sent`, `bytes_sent`, `files_received`, `files_skipped`, `bytes_received`, `hop`, and `error_class` on failures.

Mattin's own code never puts in it message text, file names, URLs, secrets or **remote ids** (`taskId`/`contextId` are remote-controlled). Skipped connections log `a2a.client.tools skipped connection_id=... reason=...` once per turn.

### Metrics

Calls through connections are recorded as tool calls with type **`A2A`** (alongside the MCP and agent-tool types; added to the `agent_tool_call_type` enum by `a2ac001`) and show in the [Agent Metrics](../guides/agent-metrics.md) tool views. The caller channel `A2A` is a different dimension: it marks **inbound** calls to Mattin's own A2A server.

### Kill switch

`A2A_CLIENT_ENABLED=false`: discover, create, test, refresh and any update that contacts the remote return 503 `A2A_CLIENT_DISABLED`; no A2A tools are built (one warning per turn and connection) (the switch is read at startup, so changing it needs a restart). Connections, links and continuity rows are kept. List, get, delete, export, import and updates that need no network keep working.

### Error codes

Stable codes returned by the internal API (`error_code`) and, with fixed texts, to the model.

| Code | HTTP | Meaning |
|------|------|---------|
| `A2A_CLIENT_DISABLED` | 503 | Kill switch is off |
| `A2A_BLOCKED_DESTINATION` | 400 | URL or resolved address not allowed by the SSRF policy |
| `A2A_INVALID_URL` | 400 | Malformed URL (scheme, query string, ...) |
| `A2A_INVALID_CARD` | 422 | Card unreadable or invalid |
| `A2A_CARD_TOO_LARGE` | 422 | Card above `A2A_CLIENT_CARD_MAX_KB` |
| `A2A_NO_COMPATIBLE_BINDING` | 422 | No JSON-RPC interface |
| `A2A_UNSUPPORTED_PROTOCOL_VERSION` | 422 | Only versions below 0.3 |
| `A2A_NAME_CONFLICT` | 409 | Name or sanitized tool name already used in the App |
| `A2A_CONNECTION_NOT_FOUND` | 400 | Unknown or foreign-App connection id when linking |
| `A2A_CONNECTION_CHANGED` | 409 | Edited concurrently; reload |
| `A2A_RPC_ORIGIN_NOT_CONFIRMED` | 422 | The card serves RPC from another origin; confirm it |
| `A2A_CREDENTIALS_REQUIRED` | 422 | Target changed; re-enter the secrets |
| `A2A_NOT_VERIFIED` | 422 | Never checked against the live card; refresh first |
| `A2A_FILE_NOT_FOUND` / `A2A_FILE_REJECTED` / `A2A_FILES_TOO_LARGE` / `A2A_FILE_TYPE_NOT_ACCEPTED` | 422 | Outgoing file problems |
| `A2A_HOP_LIMIT` | 422 | Delegation depth exceeded |
| `A2A_UNREACHABLE` | 502 | Connection error or non-auth HTTP error |
| `A2A_AUTH_FAILED` | 502 | Remote answered 401/403 |
| `A2A_PROTOCOL_ERROR` | 502 | Unexpected or malformed response |
| `A2A_TIMEOUT` | 502 | No answer within the budget |
| `A2A_RESPONSE_TOO_LARGE` | 502 | Above `A2A_CLIENT_MAX_RESPONSE_MB` |
| `A2A_CONTEXT_REJECTED` | 502 | Remote no longer knows the conversation |
| `A2A_REMOTE_FAILED` | 502 | Remote task failed |
| `A2A_RATE_LIMITED` | 429 | Admin budget exhausted |

### Environment variables

All `A2A_CLIENT_*` variables, with defaults and ranges, are in [Environment Variables](../reference/environment-variables.md#a2a-client) and `docker/.env.example`. Kubernetes users set the same variables on the backend pod; this repository ships no Helm chart.

## See Also

- [A2A Integration](a2a-integration.md) - the server side of the protocol
- [MCP Integration](mcp-integration.md) - the other external-tool protocol
- [Remote agents (A2A) user guide](../guides/chat-bot/kb-a2a-connections.md)
- [Human approval](../guides/human-approval.md)
- [Agent System](agent-system.md)
