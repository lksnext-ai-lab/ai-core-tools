# Input Channels (Teams Bot)

Input channels let people talk to an agent from a messaging platform. Today there is one provider, `teams_bot` (a Microsoft Teams bot behind an Azure Bot registration). A platform posts each message to a public webhook of Mattin AI; the message is authenticated, recorded, and answered by the agent asynchronously, in the same Teams conversation.

User setup guide: [Teams bot channel](../guides/teams-bot-channel.md). Variables: [Environment Variables](../reference/environment-variables.md#input-channels). Adding another platform: [Adding an input provider](#adding-an-input-provider).

## At a glance

| Item | Value |
|------|-------|
| Webhook | `POST /public/v1/channels/{public_id}/events` (no API key, hidden from OpenAPI) |
| Admin API | `/internal/apps/{app_id}/input-channels...` (VIEWER reads, ADMINISTRATOR writes) |
| Kill switch | `INPUT_CHANNELS_ENABLED=false`: webhook answers 404, writes answer 503 `INPUT_CHANNELS_DISABLED`, queued events are cancelled |
| Processing engine | DBOS (durable queues). **Without DBOS running, the webhook answers 503 and nothing is recorded** |
| Delivery semantics | **At-least-once**: after a crash, or any restart or deploy while a turn is running, the agent can run again (see [At-least-once](#at-least-once-semantics)) |
| Identity | Synthetic `input_channel_{id}`; no user, no role; usage billed to the channel creator (fallback: App owner) |
| Tables | `input_channel`, `input_channel_thread`, `input_channel_conversation_link`, `input_channel_event`; migration `inch001` (down_revision `a2ac001`) |
| DBOS names (stable) | queues `input-channel-turns`, `input-channel-notices`, `input-channel-maintenance`; workflow id `input-channel-event-{channel_id}-{event_key_hash}` |

## Architecture

```
Teams -> Azure Bot Service -> POST /public/v1/channels/{public_id}/events
                                   |
                  routers/public/v1/input_channel_events.py   (HTTP only)
                                   |
                  services/input_channels/ingest.py           (order of checks, deadlines)
                       |                 |
         connectors.core (contract)   event_registry (dedupe, limits, one transaction)
                       |                 |  COMMIT, then enqueue
       connectors.providers.teams_bot    v
                                   DBOS queue input-channel-turns  (partitioned by conversation)
                                   -> turn_flow: begin -> [guard] -> run agent -> send parts -> finish
                                   -> reply through the provider (serviceUrl-guarded)
```

| Layer | Path | Role |
|-------|------|------|
| Core contract | `backend/connectors/core/inbound.py`, `inbound_types.py`, `contracts.py`, `settings.py`, `jwks.py` | Provider-neutral inbound contract (see below) |
| Provider | `backend/connectors/providers/teams_bot/` | `auth.py` (JWT), `activity.py` (parsing, access), `service_url.py`, `token_client.py`, `connector_client.py`, `reply.py`, `config.py`, `constants.py`, `provider.py` |
| Registry | `backend/connectors/registry.py` | `get_input_provider`, `find_input_provider`, `list_input_providers`, `get_input_capabilities`, `parse_input_channel_settings` |
| Services | `backend/services/input_channels/` | Ingest, registry of events, state machine, attribution, replies, purge, maintenance, observability |
| DBOS wiring | `backend/scheduling/input_channel_turns.py` | Queues, workflows, steps (the only module that names them) |
| Config | `backend/utils/input_channels_config.py` | Environment, read once at startup |
| API | `backend/routers/public/v1/input_channel_events.py`, `backend/routers/internal/input_channels.py` | Webhook and admin API |
| Frontend | `frontend/src/components/inputChannels/`, `pages/settings/InputChannelsPage.tsx` | Settings page and provider-driven form |

The dependency direction and the "core never names a provider" rule are enforced by `tests/unit/connectors/test_architecture_guard.py` and `test_import_isolation.py`, the same guard as the output providers ([Connectors: Adding a Provider](connectors-adding-a-provider.md)).

## Inbound contract (v2)

Defined in `backend/connectors/core/inbound.py` and `inbound_types.py`. A provider subclasses `BaseInboundProvider`; the public flow is `@final` and cannot be overridden.

| Public method | Behaviour |
|---------------|-----------|
| `await verify(raw, settings, scope) -> VerifiedRequest` | Fail closed. Runs `_prepare_authentication` (async, the only place for I/O such as key downloads), then `_authenticate` (sync, offline, in a thread). Raises `InboundAuthError(code)` for every verdict and `InboundUnavailableError` only when keys cannot be fetched right now |
| `parse(verified, *, scope) -> InboundMessage` | Needs a `VerifiedRequest` of this provider and scope. Payload errors become `ValueError("Malformed inbound payload")` |
| `restore_reply_reference(scope, data) -> ReplyReference` | Re-mints a reference from stored data after provider validation |
| `await send_reply(settings, scope, ref, text) -> ReplyResult` | Rejects empty or over-long text (`REPLY_TOO_LONG`); any provider failure becomes `ReplyResult(UNKNOWN, INTERNAL_ERROR)` (never retried) |
| `await send_typing(settings, scope, ref) -> ReplyResult` | `UNSUPPORTED` unless the capability is declared |

Hooks a provider implements: `_prepare_authentication`, `_authenticate`, `_parse_verified`, `_validate_reply_data`, `_send_reply`, `_send_typing`, plus the public `parse_channel_settings`, `check_access`, `provider_identity`, `test_connection`, `example_channel`, `describe_config`. `_prepare_authentication`, `_send_reply`, `_send_typing` and `test_connection` must be `async`; `_authenticate` must not be.

Key types (`inbound_types.py` unless noted):

| Type | Notes |
|------|-------|
| `RawInboundRequest` (`inbound.py`) | `method`, `path`, `headers` (lower-cased, duplicates differing in case rejected), `query`, `body`; secrets hidden from `repr` |
| `InboundScope(app_id, channel_id)` | Positive ints; the pair a request is verified and processed for |
| `InboundMessage` (`inbound.py`) | `kind` (`message`/`ignorable`), `event_id`, `external_conversation_id`, `conversation_kind` (`personal`/`group`/`channel`), `addressed_to_bot`, `sender_id`, `sender_display_name`, `external_tenant_id`, `text`, `attachment_count`, `reply_ref` |
| `ReplyResult(status, error_code, retry_after, http_status)` | `ReplyStatus`: `accepted`, `retryable`, `failed`, `unknown` (may have been delivered: never retried) |
| `AccessDecision(allowed, error_code)` | Result of `check_access` |
| `InboundErrorCode` | `AUTH_REJECTED`, `TOKEN_EXPIRED`, `TOKEN_NOT_YET_VALID`, `ACCESS_DENIED`, `CREDENTIALS_REJECTED`, `TOKEN_UNAVAILABLE`, `REPLY_ENDPOINT_REJECTED`, `CONVERSATION_NOT_FOUND`, `PROVIDER_REJECTED`, `PROVIDER_THROTTLED`, `PROVIDER_UNAVAILABLE`, `TIMEOUT_AFTER_SEND`, `NETWORK_ERROR`, `REPLY_TOO_LONG`, `UNSUPPORTED`, `INTERNAL_ERROR` |
| `ConnectionTestStatus` | `OK`, `INVALID_CREDENTIALS`, `ACCOUNT_NOT_FOUND`, `NETWORK_ERROR`, `UNSUPPORTED` |

`VerifiedRequest` and `ReplyReference` are sealed proofs (immutable, not copyable or picklable, minted only by the base class). Claims are identity only, never message content.

### Capabilities and registry

`ProviderDescriptor.inbound` is an `InboundCapabilities` (`connectors/core/contracts.py`). `teams_bot` declares:

| Capability | Value |
|------------|-------|
| `max_reply_chars` | `7000` |
| `reply_format` | `markdown` |
| `typing_indicator` / `typing_refresh_seconds` | `true` / `8.0` |
| `mention_required_in_shared` | `true` (group chats and channels need an @mention of the bot) |
| `max_body_bytes` | `262144` |
| `credential_bound_fields` | `("bot_app_id",)`: changing it requires a new secret |
| `connection_test_fields` | `("app_type", "bot_tenant_id")`: changing them re-runs the connection test |

`connectors/registry.py` holds the single `_REGISTRY` map (`"teams_bot": TeamsBotProvider()`), shared with the output providers.

## Webhook flow

`POST /public/v1/channels/{public_id}/events`. Every answer is fixed and uniform so nothing about the channel, the request or the sender leaks: bodies are `{"detail": "<HTTP phrase>"}` and a successful or ignored delivery is `200` with no body.

| Step | Check | Answer on failure |
|------|-------|-------------------|
| 1 | Kill switch (`INPUT_CHANNELS_ENABLED`) | 404 |
| 2 | Pre-auth limits (per IP; per IP and channel id, only peeked), then capped body read (`INPUT_CHANNELS_MAX_BODY_BYTES`, 5 s read timeout) | 429 with `Retry-After`, 413, 408, 400 (disconnect, duplicate `Authorization`, duplicate headers differing in case) |
| 3 | Channel resolved: UUID `public_id`, exists, enabled, provider registered, agent and App exist, config readable | 404 (uniform; unreadable config also logs `CONFIG_INVALID`) |
| 4 | Provider body cap (`capabilities.max_body_bytes`) | 413 |
| 5 | `verify` (JWT) | 401; **503 + `Retry-After`** if signing keys are temporarily unreachable or the 12 s verify deadline passes |
| 6 | `parse` | 400 on a malformed payload; 200 for ignorable events (non-message, unsupported conversation) and for group/channel messages not addressed to the bot |
| 7 | `check_access` (tenant allow-list) | 403, nothing is answered in Teams; channel gets `last_error_code=ACCESS_DENIED` |
| 8 | Processing available (`workflow_port.is_available()`: DBOS running in this process and an enqueuer installed) | **503**, nothing is recorded |
| 9 | One transaction: lock the conversation thread, insert the event (dedupe first), charge channel and sender limits, capacity check. COMMIT, then enqueue in DBOS | 200. Enqueue failed or no time left: **503** (the row stays `queued`; Bot Framework's retry or the maintenance re-enqueues it) |

The whole request is held to 13 s (`REQUEST_DEADLINE_S`) because the platform's delivery window is about 15 s; the enqueue is bounded to 5 s on its own daemon thread. Writes caused by unauthenticated traffic (`AUTH_REJECTED`, `CONFIG_INVALID`) are limited to one per channel and code per minute.

Behaviour of a registered message:

- **Duplicate** (same conversation and activity id): `200`, nothing runs, bills or answers. If the stored row is not terminal it is enqueued again with the same workflow id (a no-op when the workflow exists).
- **Rate limited** (per channel or per sender): `200`; the event is stored as `discarded` and the sender gets at most one "too many messages" notice per minute and conversation.
- **Busy**: when a conversation already has `INPUT_CHANNELS_MAX_QUEUED_PER_CONVERSATION` `queued` turns (the running one does not count), the new message becomes a "busy" notice and ends `discarded`.
- **Attachments only**: an "only text is supported" notice; no text and no attachments: an "empty message" notice. The agent does not run. Text plus attachments runs the agent and appends a note that attachments were ignored.

## Processing with DBOS

The `input_channel_event` row is the source of truth (dedupe, state, pending text, pending reply). DBOS is the execution and recovery engine, reusing the instance of `initialize_dbos()`. There is no in-process dispatcher or reconciler for input channels: work lost on a crash is picked up by DBOS recovery and the scheduled maintenance below.

### Stable names

DBOS persists these names. **Renaming any of them breaks the recovery of in-flight events after a deploy.** They are pinned by `tests/unit/scheduling/test_input_channel_turns_dbos_contract.py`.

| Element | Name | Configuration |
|---------|------|---------------|
| Turn queue | `input-channel-turns` | partitioned: `partition_concurrency=1`, `worker_concurrency=INPUT_CHANNELS_MAX_CONCURRENT_TURNS`, polling 0.5 s |
| Notice queue | `input-channel-notices` | `worker_concurrency=INPUT_CHANNELS_MAX_CONCURRENT_TURNS`, polling 2 s |
| Maintenance queue | `input-channel-maintenance` | `worker_concurrency=1` (never `global_concurrency`, see [Known limitations](#known-limitations)), polling 5 s |
| Schedule | `input-channel-maintenance` | cron `* * * * *`, UTC, on the maintenance queue |
| Workflows | `input_channel_turn_workflow(event_id)`, `input_channel_notice_workflow(event_id)`, `input_channel_maintenance(scheduled_time, context)` | `max_recovery_attempts=3`, `3`, `1` |
| Steps | `ic_begin_event_step`, `ic_run_agent_step`, `ic_send_reply_part_step`, `ic_finish_event_step` | begin/finish retry 3x on database trouble; agent step **never** retries; send step retries up to `INPUT_CHANNELS_REPLY_MAX_ATTEMPTS` |
| Workflow id | `input-channel-event-{channel_id}-{event_key_hash}` | Deterministic: DBOS returns the existing workflow instead of creating a second one |

`event_key_hash` is the SHA-256 of the canonical JSON of `[external_conversation_id, activity_id]`. The partition key is `conversation_key_hash` (SHA-256 of `[channel_id, external_conversation_id]`), never the external id. Each enqueued workflow also gets a DBOS timeout of `2 x turn_holder_budget + 60 s` (about 85 minutes with defaults).

DBOS arguments and results carry only ids, ints, enums and codes. Message text, replies, names, `serviceUrl` and secrets are never written to `dbos.*` tables: the text lives in `input_channel_event.pending_text` and the converted reply in `pending_reply` until the event is terminal.

The workflow body is in `services/input_channels/turn_flow.py` (no DBOS import) and is registered by `scheduling/input_channel_turns.py`. The module is imported before `DBOS.launch()` so recovered workflows find their functions.

### Turn

1. `ic_begin_event_step`: event missing or terminal: stop. Channel missing or disabled, or kill switch off: finish `cancelled`. Otherwise `queued -> running` (idempotent on recovery).
2. Inside the conversation guard: re-read the event (a concurrent run may have finished it), then `ic_run_agent_step`. If `pending_reply` already exists (recovery after the agent finished) the agent is **not** run again. Otherwise it builds the agent input, shows "typing", binds the conversation, runs the agent, converts and splits the response, stores `pending_reply`, returns the number of parts.
3. `ic_send_reply_part_step(event_id, i)` for each part. Before every attempt the event, channel and kill switch are re-checked; a deleted or disabled channel is never answered.
4. `ic_finish_event_step`: CAS to the terminal state, clears `pending_text`, `pending_reply`, `reply_ref`, updates the channel's `last_*` fields, in one commit.

Notices (`action='notice'`) run `input_channel_notice_workflow`: begin, send part 0 (text from the fixed catalogue), finish.

### Ordering per conversation

The turn queue is partitioned by conversation with one running workflow per partition, in enqueue order. On top of that, `conversation_guard` takes a session-level `pg_try_advisory_lock` on a dedicated connection (pool `mattin-input-channel-guard`, `INPUT_CHANNELS_MAX_CONCURRENT_TURNS` + 2 overflow, per process). Why both: every uvicorn worker is the DBOS executor `local`; when a worker starts, DBOS recovers **all** `PENDING` workflows of `local`, including turns another live worker is running, and re-enqueues them, so the partition no longer sees them as running. The lock stops two executions of the same conversation from overlapping; the second waits, re-reads the event and exits if the first already finished it. PostgreSQL releases the lock if the process dies. A wait that outlasts the worst-case holder budget (about 42 minutes with defaults) ends the event `failed` / `CONVERSATION_BUSY_TIMEOUT` without answering. An exhausted guard pool is a retryable `GuardUnavailableError`, never a busy conversation.

Two messages of one conversation arriving at nearly the same time on different processes are ordered by their enqueue time (accepted).

### Event states

| State | Terminal | Meaning |
|-------|----------|---------|
| `queued` | no | Registered, waiting |
| `running` | no | Agent turn in progress |
| `replying` | no | Reply parts being sent |
| `replied` | yes | Reply delivered |
| `failed` | yes | Failed (see `error_code`) |
| `unknown` | yes | Reply may have been delivered (timeout after send); never retried |
| `discarded` | yes | Busy or rate limited notice (or the notice itself sent) |
| `cancelled` | yes | Channel disabled or deleted, kill switch off |

Every write is a compare-and-set on the expected state, and a database CHECK forbids a terminal event from holding `pending_text`, `pending_reply` or `reply_ref`. Transitions: `queued -> running | cancelled | failed`; `running -> running (recovery) | replying | failed | unknown | cancelled`; `replying -> replying (recovery) | replied | failed | unknown | cancelled`; notices go `queued -> replying -> replied | failed | unknown | discarded`.

Reply sending: `ACCEPTED` continues; `RETRYABLE` (429, 5xx, connect errors) raises so DBOS retries, waiting `min(Retry-After, INPUT_CHANNELS_REPLY_MAX_RETRY_DELAY_SECONDS)` first; `FAILED` and `UNKNOWN` are terminal and not retried. When attempts run out the event ends `failed` with `PROVIDER_THROTTLED` or `PROVIDER_UNAVAILABLE`. Retried sends never re-run the agent.

## At-least-once semantics

Processing is **at-least-once**, an accepted trade-off of reusing DBOS. This is not only about crashes: **any restart or deploy while a turn is running** has the same effect, because on shutdown the lifespan cancels the running turns and leaves their workflows `PENDING`, and DBOS recovers them after the restart (`backend/main.py`, `turn_flow.cancel_running_workflows`). If the agent step had started but `pending_reply` was not stored yet (a crash, or a restart in that window), recovery runs the agent again. Effects for a user and operator:

- The reply may arrive **twice** in Teams.
- The LLM usage is billed **twice** to the channel creator (or App owner).
- The conversation memory can hold the turn twice.
- **Tools with side effects run again.** If the agent has tools that act outside Mattin AI (an MCP tool that creates a ticket, sends an email or writes to another system), the re-run calls them again. Read-only agents (RAG, Q&A, search) are not affected. For channels whose agent has such tools, make those tools idempotent (for example, keyed on the message) or accept the duplicate.
- A reply part sent just before the interruption and not yet recorded is sent again.
- If the kill switch was turned off (or the channel disabled or deleted) during that restart, the re-run still happens (and is billed) but the send is suppressed: **no reply and double billing**.

It does **not** happen when the interruption is after the agent step finished and `pending_reply` was stored (recovery only resends), nor when the agent never started. Mitigations: `pending_reply`, idempotent conversation binding, and the guard (no overlapping runs). To measure it, count log lines `input_channel.event outcome=recovered_rerun` (emitted when the agent step finds `agent_started_at` set and no `pending_reply`).

## Teams provider (`teams_bot`)

### Authentication

`auth.py` (pure) and `provider.py` (async key fetch). In order, all fail closed:

1. `Authorization: Bearer <jwt>` present, token at most 16 KiB.
2. Unverified header: `alg == "RS256"` exactly, `kid` present.
3. Issuer chosen from the **unverified** `iss`, restricted to what the channel accepts; anything else is rejected **before any download**.
4. Signature with the key for that `kid` from that issuer's own key source; for Bot Framework keys the `msteams` endorsement is required.
5. `aud == bot_app_id`, `exp`/`iss`/`aud` required, 300 s clock leeway, `iss` re-checked exactly.
6. Token claim `serviceurl` equal (exact string) to the activity's `serviceUrl`; `channelId == "msteams"`; body must be a JSON object.

| Accepted `iss` | Channel types | Key source | Hosts allowed |
|----------------|---------------|------------|---------------|
| `https://api.botframework.com` | single and multi tenant | OpenID metadata `https://login.botframework.com/v1/.well-known/openidconfiguration` | `login.botframework.com` |
| `https://sts.windows.net/{bot_tenant_id}/` | single tenant | `https://login.microsoftonline.com/{bot_tenant_id}/discovery/v2.0/keys` | `login.microsoftonline.com` |
| `https://login.microsoftonline.com/{bot_tenant_id}/v2.0` | single tenant | same Entra keys URL | `login.microsoftonline.com` |

`{bot_tenant_id}` always comes from the channel configuration, never from the token. A token of one issuer signed with the other source's key is rejected. Entra key downloads share one global budget (30 per minute, 10 reserved for tenants that already hold keys) so unknown tenants cannot starve known ones. Expired tokens are `TOKEN_EXPIRED`, tokens from the future `TOKEN_NOT_YET_VALID` (a clock hint), everything else `AUTH_REJECTED`; the HTTP answer is always the same 401.

### Access, parsing and attribution

- Access: the activity's tenant (`channelData.tenant.id`, else `conversation.tenantId`; both present and different means denied) must be in `allowed_tenant_ids`.
- Conversations: personal, group chat or channel. `event_id = activity.id`; the conversation id of a channel includes the thread, so each thread is its own conversation. HTML becomes plain text; bot mentions are removed. The provider does not truncate; the service applies `INPUT_CHANNELS_MAX_INPUT_CHARS`.
- **Display name (FR-16, FR-17)**: in group chats and channels the agent input starts with `[sender: <name>]` on its own line. The name is sanitised (NFKC, control and format characters and markup characters removed, at most 64 characters; a pseudonym `participant-<6 hex>` is used when empty or when it looks like one), and any `[sender:` lookalike inside the user's text is neutralised. In personal chats the text is sent unchanged. **The prefix is only a hint to the model so it can tell participants apart; it is never authorization.** The name is chosen by the sender's own profile, so the model must not grant anything based on it, and every message runs with the permissions of the channel, not of the person writing.

### Replying

Before any token request the `serviceUrl` must be `https`, port absent or 443, no userinfo/query/fragment, host exactly `smba.trafficmanager.net`, and resolve only to public IPs (`utils.ssrf_guard`); otherwise `REPLY_ENDPOINT_REJECTED` and no request is made. The bot token comes from `POST https://login.microsoftonline.com/{bot_tenant_id | botframework.com}/oauth2/v2.0/token` (client credentials, scope `https://api.botframework.com/.default`), cached until 5 minutes before expiry. The reply is `POST {serviceUrl}v3/conversations/{id}/activities/{activity_id}` as markdown with `replyToId`; "typing" is refreshed every 8 s.

| Connector result | Classification |
|------------------|----------------|
| 2xx | `ACCEPTED` |
| 429 (honours `Retry-After`), 5xx, connect error/timeout | `RETRYABLE` (`PROVIDER_THROTTLED`, `PROVIDER_UNAVAILABLE`, `NETWORK_ERROR`) |
| 401, 403 | `FAILED` `CREDENTIALS_REJECTED` (token cache invalidated) |
| 404 | `FAILED` `CONVERSATION_NOT_FOUND` |
| other 4xx, redirects (not followed) | `FAILED` `PROVIDER_REJECTED` |
| read timeout after sending | `UNKNOWN` `TIMEOUT_AFTER_SEND` |
| token failure | `FAILED` `TOKEN_UNAVAILABLE` (or `CREDENTIALS_REJECTED` on `invalid_client`) |

Replies are split into at most `INPUT_CHANNELS_MAX_REPLY_MESSAGES` messages of at most 7000 characters (code blocks are closed and reopened across parts; excess is truncated with a note). Fixed system messages (agent error with a correlation id, service retired, step limit, approval required, quota, busy, rate limited, empty message, attachments) exist in `en`, `es` and `eu` and are chosen by the channel's `reply_language`. Chat-style failures log only class names and a correlation id.

The connection test only requests a token and returns `OK`, `INVALID_CREDENTIALS`, `ACCOUNT_NOT_FOUND` or `NETWORK_ERROR`, without echoing the secret.

## Admin API

Under `/internal/apps/{app_id}/` (`routers/internal/input_channels.py`):

| Method and path | Role | Notes |
|-----------------|------|-------|
| `GET input-channel-providers` | VIEWER | Provider key, name, capabilities, config schema, credential fields |
| `GET input-channels` | VIEWER | `{enabled, processing_available, items}`; `processing_available` is true when DBOS runs **in the process that answers** |
| `GET input-channels/agent-options` | VIEWER | Eligible agents (not the hidden App Chat agent, not OCR agents) with their tool kinds, for the exposure notice |
| `GET input-channels/{id}` | VIEWER | Never returns credentials (`has_credentials` only); includes `messaging_endpoint_url` |
| `POST input-channels` | ADMINISTRATOR | Runs a connection test first; failure: 400 `INPUT_CHANNEL_CONNECTION_TEST_FAILED`, nothing saved |
| `PATCH input-channels/{id}` | ADMINISTRATOR | Omitted `credentials` keeps them; changing a credential-bound field requires new credentials; disabling cancels `queued` events and clears their text |
| `DELETE input-channels/{id}` | ADMINISTRATOR | Purges conversations, checkpoints and files, then events, threads and links |
| `POST input-channels/{id}/test` | ADMINISTRATOR | Limited per user and App by `INPUT_CHANNELS_TEST_RATE_LIMIT_PER_MINUTE` |

`messaging_endpoint_url` = `{base}/public/v1/channels/{public_id}/events` with `base` = `INPUT_CHANNELS_PUBLIC_BASE_URL`, else `FRONTEND_URL`, else the request base URL. Set the public base URL in production so the displayed endpoint is the one Azure can reach.

Error codes (`services/input_channels/api_errors.py`): `INPUT_CHANNELS_DISABLED` (503), `INPUT_CHANNEL_NOT_FOUND` (404), `INPUT_CHANNEL_INVALID_CONFIG` (400), `INPUT_CHANNEL_INVALID_AGENT` (400), `INPUT_CHANNEL_CREDENTIALS_REQUIRED` (400), `INPUT_CHANNEL_UNKNOWN_PROVIDER` (400), `INPUT_CHANNEL_CONNECTION_TEST_FAILED` (400), `INPUT_CHANNEL_NAME_CONFLICT` (409), `INPUT_CHANNEL_IDENTITY_CONFLICT` (409, generic message), `INPUT_CHANNEL_LIMIT_REACHED` (409, `INPUT_CHANNELS_MAX_PER_APP`), `INPUT_CHANNEL_BUSY` (409), `INPUT_CHANNEL_CHANGED` (409), `INPUT_CHANNEL_RATE_LIMITED` (429), `INPUT_CHANNEL_INTERNAL_ERROR` (500). With the kill switch off, create, enabling PATCH and test answer 503; reads, delete and disabling still work.

A `(provider_key, provider_identity)` pair is globally unique (for Teams, the bot app id), so one bot cannot be attached to two channels or Apps.

## Identity, billing and isolation

- Each turn runs as `input_channel_{channel_id}` with `caller_type INPUT_CHANNEL` and trigger `input_channel`; no API key, no role. Metrics use the `INPUT_CHANNEL` caller type.
- Billing: the channel's `created_by` if still owner or accepted collaborator of the App; otherwise the App owner and the channel shows the warning `BILLING_FALLBACK_OWNER`.
- Conversations carry `source=INPUT_CHANNEL`, `user_id` NULL and `input_channel_id`. Only the channel's own context can read them: the Playground, marketplace, App Chat and public API return 404 by id. Changing a channel's agent keeps the old conversations until the channel is deleted.
- Human approvals are not available: a turn that needs one is answered with a fixed "requires human approval" message. The channel is non-interactive.
- Deleting a channel, agent or App purges conversations, checkpoints, files and events (`services/input_channels/purge.py`); DBOS workflows of a deleted channel find no event and end without running or answering.

## Privacy

- Message text is stored only in `input_channel_event.pending_text` and the converted reply in `pending_reply`, from registration until the event becomes terminal; both (and `reply_ref`) are cleared in the same statement as the transition, enforced by a CHECK. Stuck events are purged by maintenance (below).
- Terminal rows (no text) are kept for `INPUT_CHANNELS_EVENT_RETENTION_DAYS` (default 7) for dedupe and diagnostics.
- External conversation ids are stored only as hashes (`conversation_key_hash`, `event_key_hash`). Logs hold hashes, ids of the channel and fixed codes, never text, names, tenant ids, tokens, `serviceUrl` or headers. The sender's id enters rate-limit keys only as a keyed hash.
- The agent's conversation memory (LangGraph checkpoints) holds the exchange, shared by everyone in a Teams conversation; in group chats the display name reaches the LLM (and LangSmith traces if the App enables them).
- DBOS tables never hold text, names or external ids.

## Security notes

- The webhook is anonymous by design; the JWT is the authentication. Errors are uniform (404/401/403) and no state keyed by attacker-chosen ids is created.
- Pre-auth limiter (`rate_limits.py`): per-IP ceiling (`limit x 10`) and per-(IP, channel) budget are peeked before the body is read; unresolved ids are charged to one per-IP key. Per-channel and per-sender budgets are charged after verification and dedupe.
- Replies only go to `smba.trafficmanager.net` (public IPs, no redirects). Another host in the activity is refused without a request.
- Every message runs with all the tools of the bound agent (RAG, MCP, A2A, code interpreter, agent tools) and the permissions of the channel. The admin form shows an exposure notice; bind agents deliberately.

### Accepted risks and limits

| Risk | Detail |
|------|--------|
| Limits are per process | Rate limits (IP, channel, sender, test) and the Entra key download budget are in memory: effective limit = value x workers x replicas. `0` means unlimited for the four `*_RATE_LIMIT_PER_MINUTE` variables (not for `INPUT_CHANNELS_MAX_QUEUED_PER_CONVERSATION`, where `0` turns every message into a "busy" notice). The test endpoint's budget is per user and App, also per process |
| Limiter bounds rate, not concurrency | In-flight requests per IP are not bounded by the limiter. Put a connection or concurrency limit per IP at the reverse proxy (Caddy) if the endpoint is exposed to the internet |
| Overflow bucket peek | The pre-auth peek ignores the namespace overflow bucket after 100k tracked keys are filled with many IPv6 /64s (bypass of the pre-check only; charged limits still apply) |
| Shared Microsoft egress IPs | Unresolved-id traffic from a shared Microsoft IP can fill that IP's shared ceiling, e.g. an Azure Bot pointed at random UUIDs. Real channels on the same IP can then see 429 until the window passes. Monitor 429s |
| Client IP behind proxies | The limiter uses the client IP as seen by the backend. A proxy that collapses client IPs gives all senders one budget; configure `X-Forwarded-For` trust (`UVICORN_FORWARDED_ALLOW_IPS`, `CADDY_TRUSTED_PROXIES`, see `docker/.env.example`) so the real Microsoft source IP reaches the backend. See [HTTPS in front of Caddy](#https-and-client-ips) |
| 503 versus 401 hint | With a cold key cache, a request whose issuer is acceptable for the channel gets 503 (keys unreachable) instead of 401, which reveals the configured Entra tenant of a channel to someone who already knows its `public_id`. Low value |
| Duplicates after recovery | A duplicate in the `local` executor can end `WORKFLOW_LOST` even though a reply was sent |
| Key preload | Bot Framework keys are fetched on first use, not at startup; the first request after a restart pays the download |

## Operations & runbook

### Enabling and the DBOS requirement

- `INPUT_CHANNELS_ENABLED` defaults to `true`. On startup a malformed `INPUT_CHANNELS_*` value **fails the boot** (the message names the variable, not the value).
- Processing needs DBOS: `DBOS_ENABLED` not `false`, the `dbos` package, and a system database (`DBOS_DATABASE_URL`, else `SQLALCHEMY_DATABASE_URI`). Without it the webhook answers 503 (nothing is recorded, so the platform's retries are the only way a message gets through) and the backend logs a warning at startup. The channels page shows a "processing not available" banner when `processing_available` is false.
- `processing_available` describes **only the process that answers the request**. Behind several workers or replicas it can differ per request if DBOS failed in one of them.
- **With DBOS disabled or down, no maintenance runs**: `pending_text` is not purged at the stuck limit, terminal events are not deleted at the retention, and kill-switch cancellation (phase a) does not run (the begin step also cancels events once DBOS is back).
- All uvicorn workers share the DBOS executor id `local`; on every worker start DBOS recovers all `PENDING` workflows of `local`, including turns that another live worker is running (see [Ordering per conversation](#ordering-per-conversation)).

### DBOS application version (read this before releasing)

DBOS recovers and dequeues only workflows whose `application_version` equals its own. By default the version is `APP_VERSION`. If `APP_VERSION` changes per release (CI or chart), everything queued or pending under the old version is **stranded**: turns, scheduled tasks and output deliveries (every DBOS feature, not only input channels), and a stranded turn keeps its conversation partition busy.

- `DBOS_APPLICATION_VERSION` (optional, read in `backend/scheduling/periodic_agent_task.py`; empty means unset) overrides the version. **Recommended wherever `APP_VERSION` changes per release**: pin it once.
- Setting, changing or removing it is itself a DBOS version change and strands the queued and pending work of **every** DBOS feature. Drain first (below), or set it once to the version DBOS is **already using**, so nothing changes.
- **Which version is in use?** `docker/docker-compose.yaml` does not pass `APP_VERSION` to the backend, so a Docker deployment that does not set it by other means runs DBOS version `0.2.37`, the code default in `backend/scheduling/periodic_agent_task.py` (`os.getenv("APP_VERSION", "0.2.37")`). Do not assume it: ask the database.
  ```sql
  SELECT application_version, count(*) FROM dbos.workflow_status
  WHERE status IN ('PENDING','ENQUEUED') GROUP BY 1;
  SELECT application_version, count(*) FROM dbos.workflow_status GROUP BY 1 ORDER BY 2 DESC;  -- all rows, if nothing is live
  ```
  Pin that value (for Docker, normally `0.2.37`).
- **Developers:** changing the code default `"0.2.37"` (or the one in `main.py`, `card_service.py`) is itself a DBOS version change for every deployment that relies on it.
- With a pinned version, a new release recovers and replays workflows started by older code. DBOS replays by step order, so a release that adds, removes or reorders the steps of the turn, notice or maintenance workflows needs a drain or a version bump first.
- Phase (c2) of the maintenance cancels live workflows far past their deadline, which also frees partitions blocked by a stranded workflow.
- Check the infrastructure repository (`mattinai-infra`) or CI for how `APP_VERSION` is set before enabling the feature there; this repo does not contain it.

### Maintenance (every minute)

`input_channel_maintenance` runs `services/input_channels/maintenance.py::run_maintenance` on the maintenance queue (one run per process at a time; concurrent runs on several replicas are safe: `FOR UPDATE SKIP LOCKED`, compare-and-set writes, batches of 1000). Each phase has its own error handling: a failing phase is logged by class name and the others still run. It never answers in a conversation.

| Phase | What | Margin |
|-------|------|--------|
| (a) | Kill switch off: `queued` events become `cancelled`, text cleared | immediate |
| (b) | `queued` events with no `enqueued_at` (enqueue failed after commit) are enqueued again, idempotently by workflow id, and marked | older than 60 s; stops at the first enqueue failure or after 40 s |
| (c) | Open events whose DBOS workflow is final (`SUCCESS`, `ERROR`, `CANCELLED`, `MAX_RECOVERY_ATTEMPTS_EXCEEDED`) become `failed` / `WORKFLOW_LOST` | at once |
| (c2) | Open events whose workflow is `PENDING` or `ENQUEUED` past its deadline plus **10 min**: workflow cancelled in DBOS, event `failed` / `WORKFLOW_LOST`. `PENDING` judged by DBOS's deadline (else `started_at` + workflow timeout); `ENQUEUED` by `created + (max_queued + 1) x timeout`. Workflows of any application version are judged equally | deadline + 600 s |
| (d) | Open events older than `INPUT_CHANNELS_STUCK_EVENT_HOURS` (default 24 h): workflow cancelled, event `failed` / `STUCK_EVENT`, text, reply and reference set NULL. The limit is raised to the longest a healthy event can wait (about 9 h with defaults; one warning is logged) | 24 h |
| (e) | Terminal events older than `INPUT_CHANNELS_EVENT_RETENTION_DAYS` (7) are deleted; `discarded` notices of rate-limited senders after **2 h** (`RATE_LIMITED_RETENTION`: a delivery retried within the platform's token lifetime must still hit its dedupe row) | 7 d / 2 h |
| (f) | DBOS rows (`input-channel-event-%` and `sched-input-channel-maintenance-%`, any final status, including `CANCELLED` and `MAX_RECOVERY_ATTEMPTS_EXCEEDED`) finished before the retention are deleted with `DBOS.delete_workflows`; runs once per hour (minute 0). Selected by id prefix only, not by queue: DBOS clears `queue_name` when it cancels or dead-letters a workflow | 7 d |

`WORKFLOW_LOST` and `STUCK_EVENT` events are **never answered in Teams**: the user simply gets no reply. They show as the channel's `last_error_code` and in the metrics.

Every run logs one line, `input_channel.maintenance key=value ...` (INFO), with counters `cancelled_kill_switch`, `reenqueued`, `reenqueue_failed`, `workflow_lost`, `workflow_overdue_cancelled`, `workflow_cancel_failed`, `stuck_failed`, `events_deleted`, `rate_limited_deleted`, `dbos_workflows_deleted`, `duration_ms`, `failed_phases`, `truncated_phases`. It is logged at **WARNING** when `stuck_failed`, `workflow_lost`, `workflow_overdue_cancelled`, `reenqueue_failed`, `workflow_cancel_failed`, `failed_phases` or `truncated_phases` is non-zero. DBOS logs the ids of deleted workflows at INFO; the ids contain only the channel id and the event hash.

Alerts to configure:

1. Any WARNING line `input_channel.maintenance`.
2. **No** `input_channel.maintenance` line for 5 minutes or more while the feature is enabled: the maintenance is not running (DBOS down, queue stranded by a version change). This alert needs the INFO lines to be kept: the backend logs at INFO unless `LOG_LEVEL` says otherwise (`docker/docker-compose.yaml` does not pass `LOG_LEVEL`), and your log pipeline must not drop INFO.
3. `outcome=recovered_rerun` in `input_channel.event` lines: a turn was re-run after a restart or crash (possible duplicate reply and double billing).
4. `CREDENTIALS_REJECTED` as a channel's `last_error_code` (visible in the channels list) or in `error_code=`: the Azure client secret is expired or wrong, and the channel cannot answer.
5. Webhook outcomes: sustained `unavailable`, `enqueue_failed`, `rejected_auth` or `rate_limited`.

Docker example (run in the `docker/` directory):

```bash
docker compose logs --since 10m backend | grep input_channel.maintenance | tail -n 3
docker compose logs --since 24h backend | grep -c 'outcome=recovered_rerun'
```

Workflows stranded in DBOS whose event row no longer exists (for example after a channel was deleted) are not tracked by maintenance; they stay in DBOS until you cancel them. List them (the DBOS system database must be the application database, which is the default; the workflow id is `input-channel-event-{channel_id}-{event_key_hash}` and neither part contains a hyphen):

```sql
SELECT w.workflow_uuid, w.status, w.application_version
FROM dbos.workflow_status w
WHERE w.workflow_uuid LIKE 'input-channel-event-%'
  AND w.status IN ('PENDING', 'ENQUEUED')
  AND NOT EXISTS (
    SELECT 1 FROM input_channel_event e
    WHERE e.input_channel_id::text = split_part(w.workflow_uuid, '-', 4)
      AND e.event_key_hash = split_part(w.workflow_uuid, '-', 5));
```

With a separate `DBOS_DATABASE_URL` database the join is not possible; compare the ids by hand.

### Logs

`input_channel.event outcome=<outcome> channel_id=.. provider_key=.. event_hash=.. correlation_id=.. duration_ms=.. error_code=..`, one per webhook request or processing step. Outcomes: `accepted`, `duplicate`, `ignored`, `rejected_auth`, `rejected_access`, `rejected_config`, `rejected_body`, `rejected_payload`, `unavailable`, `error`, `enqueue_failed`, `rate_limited`, `busy`, `executed`, `agent_failed`, `recovered_rerun`, `replied`, `failed`, `unknown`, `discarded`, `cancelled`. Per-request 429s of the pre-auth limiter (no channel to attribute) are not logged.

### Inspecting DBOS

The DBOS CLI (`dbos`, a dependency of the backend, so it is in the backend image) does **not** read `DBOS_SYSTEM_DATABASE_URL` here (dbos 2.31 reads it only when `DBOS__CLOUD=true`, and the repo has no `dbos-config.yaml`). **Pass the system database URL with `-s` / `--sys-db-url` on every command.** The URL is the one the backend uses: `DBOS_DATABASE_URL`, else `SQLALCHEMY_DATABASE_URI`.

In Docker, Postgres is not published to the host and the host usually has no `dbos`; run the commands in the backend container (from the `docker/` directory). Inside the container `SQLALCHEMY_DATABASE_URI` holds the URL (`DBOS_DATABASE_URL` is empty unless you set it), so use `"${DBOS_DATABASE_URL:-$SQLALCHEMY_DATABASE_URI}"`:

```bash
docker compose exec backend sh -c 'dbos workflow list -s "${DBOS_DATABASE_URL:-$SQLALCHEMY_DATABASE_URI}" --status PENDING --limit 100'
docker compose exec backend sh -c 'dbos workflow list -s "${DBOS_DATABASE_URL:-$SQLALCHEMY_DATABASE_URI}" --status ENQUEUED --limit 100'
docker compose exec backend sh -c 'dbos workflow queue list -s "${DBOS_DATABASE_URL:-$SQLALCHEMY_DATABASE_URI}" -q input-channel-turns -S ENQUEUED'
docker compose exec backend sh -c 'dbos workflow get <workflow_id> -s "${DBOS_DATABASE_URL:-$SQLALCHEMY_DATABASE_URI}"'
docker compose exec backend sh -c 'dbos workflow cancel <workflow_id> -s "${DBOS_DATABASE_URL:-$SQLALCHEMY_DATABASE_URI}"'
docker compose exec backend sh -c 'dbos workflow resume <workflow_id> -s "${DBOS_DATABASE_URL:-$SQLALCHEMY_DATABASE_URI}"'   # only a cancelled workflow
```

Outside Docker, the same with `-s 'postgresql://<user>:<password>@<host>:5432/<db>'`. Useful filters: `workflow list` has `--status`, `--name`, `--application-version`, `--limit` (default 10); `queue list` has `-q/--queue-name`, `-S/--status`, `--name`, `--limit`. Both print JSON.

SQL, for aggregates and queue-level views (system tables live in the `dbos` schema; `created_at` is epoch milliseconds). In Docker, open psql in the Postgres service (service `postgres`; its own environment holds the user and database, taken from `DATABASE_USER` / `DATABASE_NAME` in `.env`):

```bash
docker compose exec postgres sh -c 'psql -U "$POSTGRES_USER" -d "$POSTGRES_DB"'
```

```sql
-- Workflows by queue, status and application version
SELECT queue_name, status, application_version, count(*)
FROM dbos.workflow_status
WHERE queue_name LIKE 'input-channel-%'
GROUP BY 1, 2, 3 ORDER BY 1, 2, 3;

-- Oldest live workflow per queue
SELECT queue_name, status, application_version,
       min(to_timestamp(created_at / 1000.0)) AS oldest
FROM dbos.workflow_status
WHERE queue_name LIKE 'input-channel-%' AND status IN ('PENDING', 'ENQUEUED')
GROUP BY 1, 2, 3 ORDER BY oldest;

-- Live workflows of another application version than the one running (stranded)
SELECT queue_name, application_version, status, count(*)
FROM dbos.workflow_status
WHERE status IN ('PENDING', 'ENQUEUED') AND application_version <> '<current version>'
GROUP BY 1, 2, 3;

-- Events by state and oldest open event (application database)
SELECT status, count(*), min(received_at) FROM input_channel_event GROUP BY status;
```

Column names follow the DBOS schema of the version in `pyproject.toml` (`dbos >= 2.31.1, < 3`); check `\d dbos.workflow_status` after a DBOS upgrade.

### Draining

Needed before changing `DBOS_APPLICATION_VERSION`, before a release that changes workflow steps while the version is pinned, and for rollback:

**What a restart does to running turns.** The kill switch is read once at startup, so applying it means recreating the container: edit `.env` and run `docker compose up -d backend` (a plain `docker compose restart backend` does **not** re-read `.env`). On that shutdown, turns that are running are **cancelled and left `PENDING`, not finished**; DBOS recovers them after the restart. A turn whose agent step had started and whose `pending_reply` was not stored runs the agent again (`recovered_rerun`, LLM billed twice), and with the switch now off the send is suppressed: no reply and double billing. Waiting for "running turns to finish" does not happen by itself.

To drain **without** re-running turns, stop new work and let the running turns finish before restarting:

1. Disable every channel (Settings > Input Channels > Disable, or `PATCH` with `enabled=false`). The webhook answers 404 for a disabled channel, queued events are cancelled and their text cleared, and a turn already running finishes its agent step but its reply is suppressed (the event ends `cancelled`).
2. Wait until no turn is running: `SELECT status, count(*) FROM input_channel_event WHERE status IN ('queued','running','replying') GROUP BY status;` returns no rows, and the turns and notices queues are empty:
   ```sql
   SELECT queue_name, status, count(*) FROM dbos.workflow_status
   WHERE queue_name IN ('input-channel-turns', 'input-channel-notices') AND status IN ('PENDING', 'ENQUEUED')
   GROUP BY 1, 2;
   ```
   The longest a turn can take is bounded by the workflow timeout (about 85 minutes with defaults). **Do not use `input-channel-maintenance` as the criterion**: it receives a new row every minute.
3. Only then set `INPUT_CHANNELS_ENABLED=false` (and, for a version change, the new DBOS settings) and apply it with `docker compose up -d backend`.
4. Cancel what is left with `dbos workflow cancel <id> -s ...` (see above).

**Other DBOS queues** (needed before a DBOS version change; they use the same `application_version`): scheduled tasks (`periodic-agents`), output deliveries (`output-deliveries`) and the reconciler (`output-delivery-reconciler`). There is no kill switch for scheduled tasks. Pick a window between runs, check with `SELECT queue_name, status, count(*) FROM dbos.workflow_status WHERE queue_name IN ('periodic-agents','output-deliveries','output-delivery-reconciler') AND status IN ('PENDING','ENQUEUED') GROUP BY 1, 2;`, and let them finish. **Cancelling a stranded row of an old version loses that scheduled run or delivery.** A stranded `PENDING` row of `output-delivery-reconciler` blocks that queue (it is registered with `global_concurrency=1`, a pre-existing trap): cancel it or output delivery recovery stays blocked.

### Rollback to an image without input channels

Run the commands from the `docker/` directory with the **new** (current) image still in place, until the last step.

1. Drain without re-running turns, as in [Draining](#draining): disable the channels, wait until no turn runs, set `INPUT_CHANNELS_ENABLED=false` in `.env` and apply it with `docker compose up -d backend` (not `restart`).
2. **Stop the backend**: `docker compose stop backend`. Nothing may be running while you edit DBOS state: **a backend restart re-applies and resumes the maintenance schedule**, undoing step 3.
3. Delete the maintenance schedule and cancel what remains, from the new image (Postgres stays up). This removes the schedule and cancels every live `input-channel-event-%` and `sched-input-channel-maintenance-%` workflow, **including `PENDING` maintenance rows** (they could never run again without their function):
   ```bash
   docker compose run --rm --no-deps backend python -c "
   import os
   from dbos import DBOSClient
   client = DBOSClient(system_database_url=os.environ.get('DBOS_DATABASE_URL') or os.environ['SQLALCHEMY_DATABASE_URI'])
   client.delete_schedule('input-channel-maintenance')
   ids = [w.workflow_id for w in client.list_workflows(
       workflow_id_prefix=['input-channel-event-', 'sched-input-channel-maintenance-'],
       status=['PENDING', 'ENQUEUED'], load_input=False, load_output=False)]
   print(len(ids), 'workflows cancelled')
   if ids:
       client.cancel_workflows(ids)
   client.destroy()
   "
   ```
   (Equivalent SQL to list them: `SELECT workflow_uuid FROM dbos.workflow_status WHERE (workflow_uuid LIKE 'input-channel-event-%' OR workflow_uuid LIKE 'sched-input-channel-maintenance-%') AND status IN ('PENDING','ENQUEUED');`.)
4. If the old image predates migration `inch001`, **downgrade the database before deploying it, using the new image** (the old image has no `inch001` revision, and the backend start command runs `alembic upgrade head` first, so it would crash-loop against a database already at `inch001`). The start command runs alembic from `/` (`alembic.ini` is at `/alembic.ini`, the migrations in `/alembic`):
   ```bash
   docker compose run --rm --no-deps backend sh -c "cd / && python -m alembic downgrade a2ac001"
   ```
   This deletes all input channel data and conversations (checkpoints of those conversations are purged, files on disk are not) and re-labels the enum values. Test it on a copy first; it takes `ACCESS EXCLUSIVE` locks, so use a maintenance window.
5. Deploy the old image (set `IMAGE_TAG` and `docker compose up -d`). Starting the new image again later recreates the schedule.

### Connection budget

Each backend process holds several Postgres pools. Per **worker** (defaults): sync API 20 + 10 overflow, async 5 + 5, checkpointer 10, DBOS system database 20 (`DBOS_SYS_DB_POOL_SIZE`, default 20), DBOS LISTEN 1, input channel guard `INPUT_CHANNELS_MAX_CONCURRENT_TURNS` (4) + 2 = about **77 per worker**. Total = per worker x `UVICORN_WORKERS` x (replicas + rollout surge) + admin and migrations. With the default 2 workers that is about 154, above Postgres's default `max_connections=100`. Raise `max_connections` or lower `DBOS_SYS_DB_POOL_SIZE` (minimum 5) and the other pools. `docker/docker-compose.yaml` sets no Postgres `max_connections`. To raise it without editing that file, add a `docker-compose.override.yaml` next to it and recreate Postgres (`docker compose up -d postgres`; the database restarts briefly, and each connection costs some memory):

```yaml
services:
  postgres:
    command: ["postgres", "-c", "max_connections=200"]
```

Check the effective value with `docker compose exec postgres sh -c 'psql -U "$POSTGRES_USER" -d "$POSTGRES_DB" -c "SHOW max_connections"'`. The pools appear in `pg_stat_activity.application_name` as `mattin-api`, `mattin-api-async`, `mattin-checkpointer`, `mattin-input-channel-guard` and `dbos_transact`. The formula is also in `backend/.env.example` and `docker/.env.example`.

### Configuration rules

- `INPUT_CHANNELS_MAX_CONCURRENT_TURNS` (1 to 16) is persisted by DBOS in the queue configuration: keep it **identical on all replicas** and restart after a change. `INPUT_CHANNELS_REPLY_MAX_ATTEMPTS` is persisted with the send step and also needs a restart.
- Limits `INPUT_CHANNELS_MAX_REPLY_MESSAGES` must be at most 10 and `INPUT_CHANNELS_REPLY_MAX_RETRY_DELAY_SECONDS` at most 300; larger values fail startup. Worst-case turn time (guard wait, workflow timeout, stuck floor) is derived from them.
- DBOS system database URL (`DBOS_DATABASE_URL`): you may add `connect_timeout` and `lock_timeout`. **Do not set `statement_timeout`**: DBOS retries a cancelled statement (SQLSTATE `57014`) forever.
- The conversation guard uses session-level advisory locks on a direct connection and DBOS uses `LISTEN`: do not route the application or DBOS database through a PgBouncer in transaction-pooling mode. A server-side `idle_session_timeout` shorter than a turn would close the guard connection and silently drop the lock (the queue partition still serialises turns, but the defence in depth is lost).
- Public URL: set `INPUT_CHANNELS_PUBLIC_BASE_URL` (or `FRONTEND_URL`) to the externally reachable https origin. Azure Bot requires https.
- Reverse proxy: forward `/public/v1/channels/` unchanged and keep the request timeout above 13 s. The route needs no Caddy rule of its own (it goes to the backend like the rest of `/public`); add a per-IP concurrency limit if internet-exposed.

### HTTPS and client IPs

Azure Bot Service only calls https endpoints, but the stock `docker/Caddyfile` listens on `:80` with `auto_https off`. **An https-terminating reverse proxy or load balancer must sit in front of the stack** (or you change the Caddy site to terminate TLS yourself). Once something sits in front of Caddy, set:

- `CADDY_TRUSTED_PROXIES` (space-separated CIDRs of that proxy; passed by compose and used by the Caddyfile as `trusted_proxies`), and
- `UVICORN_FORWARDED_ALLOW_IPS` (passed by compose; add the proxy's CIDR when it is a public address),

and make the front proxy **overwrite** `X-Forwarded-For`. Otherwise every request, including all Microsoft senders, appears to come from the proxy's one IP and shares a single pre-auth limiter bucket, so Azure traffic and noise throttle each other. Details and the trust model: `docker/.env.example` (sections `CADDY_TRUSTED_PROXIES` and `UVICORN_FORWARDED_ALLOW_IPS`).

### Troubleshooting

| Symptom | Check |
|---------|-------|
| Webhook answers 503 | DBOS not running in that process (startup warning), system database down, or signing keys unreachable (`outcome=unavailable`) |
| Webhook answers 404 | Kill switch off, channel disabled or deleted, wrong `public_id` |
| 401 in Azure's test | Server clock skew (`TOKEN_NOT_YET_VALID` / `TOKEN_EXPIRED` on the channel), wrong bot app id or tenant in the channel |
| Events pile up as `queued` | Turn queue not dequeuing: stranded workflows of another version, DBOS down; check the SQL above |
| `WORKFLOW_LOST` / `STUCK_EVENT` | A turn ended or timed out without finishing; the user got no reply. Look at the DBOS status of `input-channel-event-{channel_id}-...` |
| Users get no reply, channel shows `CREDENTIALS_REJECTED` | Client secret expired or rotated: update it in the channel and test the connection |

### Known limitations

- The output-delivery reconciler queue `output-delivery-reconciler` (in `backend/scheduling/periodic_agent_task.py`) is registered with `global_concurrency=1`. DBOS counts `PENDING` rows of all versions against it, so one run stranded by a crash or a version change blocks it. This is pre-existing, outside input channels, and not fixed here; the input channel maintenance queue avoids the trap with `worker_concurrency=1`.
- Attachments are not processed (only text); see [Teams attachments design](rfc-teams-channel-attachments.md) for the deferred work.
- `input_truncated` is stored but not surfaced.

## Adding an input provider

Checklist (an inbound provider must not need changes in `connectors/core/` or `services/input_channels/`):

1. Create `backend/connectors/providers/<key>/` with a `BaseInboundProvider` subclass: typed `InboundSettingsBase` settings (strict, secrets `SecretStr`, errors without echoing input), `_prepare_authentication` / `_authenticate`, `_parse_verified`, `_send_reply`, optional `_send_typing`, `test_connection`, `example_channel`, `describe_config`, and a `ProviderDescriptor` with `InboundCapabilities`. Raise `InboundUnavailableError` only when keys cannot be fetched, never for bad credentials.
2. Register it in `backend/connectors/registry.py` (`_REGISTRY` and the input settings union).
3. Add a kit to `KITS` in `tests/unit/connectors/conformance/inbound_kits.py` (`install`, `valid_request`, `aux_handler`, `is_reply_request`). A check fails for any registered input provider without a kit, so it cannot skip the suite. New checks need a negative control in `test_negative_controls.py`.
4. Make `tests/unit/connectors/test_architecture_guard.py` and `test_import_isolation.py` pass (no provider key outside its folder and the registry).
5. Frontend: a folder `frontend/src/components/inputChannels/providers/<key>/` exporting an `InputChannelProviderUi` (`ConfigFields`, `SetupSteps`, `docsPath`, `exposureAccessKey`, `initialConfig`, `buildPublicConfig`, `validate`; one `SecretControl` per credential field, so a provider may have several secrets), an entry in `providers/registry.ts` (the only generic file that names a provider), i18n keys under `inputChannels.<key>.*` in `en`, `es` and `eu`, and a user guide under `docs/guides/`. `frontend/tests/InputChannelsProviderGuard.test.cjs` forbids provider keys elsewhere.
6. If it needs new DBOS behaviour, add it in `scheduling/input_channel_turns.py` without renaming existing names.

### How Slack would plug in

A `slack` provider folder implementing the same hooks: `_authenticate` verifies Slack's request signature (HMAC over timestamp and body with the signing secret, constant-time compare, timestamp window) with no key download, `_parse_verified` maps `event_callback` messages to `InboundMessage` (and answers the URL verification challenge as ignorable), `_send_reply` posts with a bot token and converts markdown to `mrkdwn` (`reply_format=ReplyFormat.PLAIN` or conversion inside the provider), and the descriptor declares Slack's limits. Everything else, the webhook, dedupe, rate limits, DBOS turns, ordering, privacy, purge and maintenance, is reused untouched. Unlike Teams, Slack expects an acknowledgement within 3 seconds and retries, which the commit-then-enqueue design already supports.

## Related

- [Teams bot channel guide](../guides/teams-bot-channel.md)
- [Connectors: Adding a Provider](connectors-adding-a-provider.md) (the contract shared with output providers)
- [Environment Variables](../reference/environment-variables.md#input-channels)
- [A2A Integration](a2a-integration.md) (same style of public, per-agent exposure)
- [Teams Channel Attachments - Future Design](rfc-teams-channel-attachments.md)
