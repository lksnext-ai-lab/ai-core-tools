# CLAUDE.md

This file provides guidance to Claude Code (claude.ai/code) when working with code in this repository.

## Project Overview

**Mattin AI** is an extensible AI toolbox platform providing LLM integration, RAG systems, vector databases, and AI agent management. The project uses a **FastAPI backend** and a **React frontend**, both shipped as Docker images.

**Tech Stack**: Python 3.11+, FastAPI, SQLAlchemy, Alembic, LangChain/LangGraph, PostgreSQL + pgvector, React 18, TypeScript, Vite, Tailwind CSS.

## Claude Code Agent System (`.claude/`)

This repo ships a native **Claude Code** multi-agent system under [`.claude/`](.claude/README.md) — separate from and parallel to the `.github/` GitHub Copilot ecosystem (the two never modify each other). It provides spec-driven development, issue resolution, full-stack implementation experts, and a **self-correcting review board** that audits every change before it is committed.

Because Claude Code subagents cannot spawn other subagents, the **main conversation orchestrates**: a slash-command spawns specialist subagents, runs auditors in parallel on the diff, loops expert ⇄ auditors until the change converges, then commits behind confirmation gates.

**Entry commands:** `/spec` · `/plan` · `/implement` · `/solve-issue` · `/fix` · `/review` · `/production-audit` · `/ship` · `/new-agent`.
**21 agents** (research · discovery/spec/plan · 7 implementation experts · 8-auditor review board incl. a `reliability-auditor` for concurrency / fault tolerance / isolation · system maintenance), **4 shared skills** (incl. a `production-standards` best-practice rubric), and **PowerShell hooks** (secret guards + frontend eslint + session context).

Full roster, delegation graph, and conventions: **[`.claude/README.md`](.claude/README.md)**. Specs live (untracked) under `.claude/specs/`.

## Development Commands

### Backend

```bash
poetry install
uvicorn backend.main:app --reload --port 8000

# Migrations
alembic upgrade head
alembic revision --autogenerate -m "description"
alembic downgrade -1                            # Always test rollback
```

### Frontend

```bash
cd frontend
npm install
npm run dev                     # Dev server (port 5173)
npm run build                   # Production build (tsc + vite)
npm run lint
npm test                        # node --test + type check + Vitest render tests (frontend/tests/ui)
npm run test:ui                 # Vitest + Testing Library only
```

### Testing

```bash
# Start test DB (port 5433, separate from dev DB)
docker compose -f docker/docker-compose.yaml --profile test up -d db_test
# Or use the helper that auto-manages the test DB lifecycle:
./scripts/test.sh -m integration

# Unit tests — no DB needed
pytest tests/unit/ -v

# Integration tests — require test DB
pytest tests/integration/ -v

# Single test by name
pytest -k "test_name" -v

# Full suite with coverage
pytest -v --cov=backend --cov-report=term-missing
```

Test DB connection: `postgresql://test_user:test_pass@localhost:5433/test_db`. Config in `pyproject.toml` under `[tool.pytest.ini_options]` — `pytest-env` sets env vars before module load (critical for DB URL).

### Docker

Despliegue single-host con Caddy como reverse proxy. Mismo setup para dev local y servidores cliente — solo cambia el `.env`.

```bash
cd docker
cp .env.example .env             # Editar claves y AICT_OMNIADMINS
docker compose up -d --build
docker compose logs -f backend
docker compose down -v           # Parar y borrar volúmenes
```

- Único puerto publicado al host: 80 (Caddy). Back/front/Postgres/Qdrant solo en red interna.
- Acceso: `http://localhost/` en local, `http://<ip-servidor>/` en cliente.
- Swagger: `/docs/internal` y `/docs/public` desde el mismo origen.
- Utilities aisladas (p. ej. Qdrant + web UI): `docker/utilities/`.
- **Sandbox / Code Interpreter**: el servicio `opensandbox` (monta el socket de Docker,
  así que está deshabilitado por defecto) NO arranca con el `docker compose up -d` de
  arriba — está detrás de un profile, igual que `db_test`. Para habilitar el code
  interpreter de los agentes:
  ```bash
  docker compose --profile opensandbox up -d --build
  ```
  `SANDBOX_DEFAULT_PROVIDER=opensandbox` viene activo por defecto en `.env.example`
  aunque no se use este profile; sin el profile, cualquier agente con
  `enable_code_interpreter=true` degrada el code interpreter para ese turno en vez de
  fallar (no hace falta desactivar el provider por defecto si no vas a usar el
  sandbox). Igual con un `SandboxService` retirado (fin de servicio alcanzado, el del
  agente o el default de la app): el code interpreter se desactiva ese turno, sin
  fallback a otro provider y con WARNING en el log (hasta 3 idénticos por turno);
  test connection y cleanup siguen funcionando. `SANDBOX_DEFAULT_PROVIDER` no tiene
  ciclo de vida. En el App Chat con el provider por defecto del
  sistema y sin el profile, las tools de código se ofrecen igualmente: la primera
  llamada devuelve un error y la respuesta sigue sin código (`turn_config.code_interpreter`
  = false en `/messages`; true en el evento `metadata` temprano de `/stream`).
  - `OPENSANDBOX_API_KEY` es **obligatoria** con el profile (>= 32 caracteres; un
    preflight hace fallar `up` sin ella). `OPENSANDBOX_INSECURE_SERVER=YES` solo ya
    no basta: el escape de desarrollo exige además `OPENSANDBOX_ALLOW_INSECURE_DEV=1`.
    La API solo escucha en la red de control. Ruptura para despliegues existentes:
    definir la key, quitar `OPENSANDBOX_INSECURE_SERVER`, `docker compose --profile
    opensandbox down` + `up -d` (red recreada, sandboxes vivos perdidos).
  - Override opcional `docker-compose.sandbox-hardened.yaml` (sin egress, Docker
    Engine >= 28, rompe `pip install`): `COMPOSE_FILE=docker-compose.yaml:docker-compose.sandbox-hardened.yaml`.
    Por defecto hay egress y los sandboxes de un mismo servidor OpenSandbox no están
    aislados entre sí. Detalle: `docker/README.md` y `docs/ai/app-chat.md#code-interpreter`.

## Domain Model

**App (Workspace)**: Central tenant unit. Every resource (agents, silos, repos, services, API keys) is scoped to an App.

**Role hierarchy** (lowest → highest): `VIEWER` → `EDITOR` → `ADMINISTRATOR` → `OWNER` → `OMNIADMIN` (set via `AICT_OMNIADMINS` env var). Enforced with `@require_min_role(AppRole.EDITOR)` decorators.

### Core Entities

| Entity | Purpose |
|--------|---------|
| **Agent** | Core AI agent. Configured with system prompt, LLM (AIService), optional RAG (Silo), memory settings, output parser, skills, and MCP tool configs. Agents with `is_tool=True` can be used as tools by other agents. |
| **OCRAgent** | Agent subclass (STI via `type` column). Dual-LLM: vision model for scanned pages + text model for structuring output. |
| **AIService** | LLM provider config (OpenAI, Anthropic, MistralAI, Azure, Google, Custom). |
| **EmbeddingService** | Embedding model config for vector stores. Providers: OpenAI, MistralAI, Ollama, Custom/HuggingFace, Azure OpenAI, Google AI Studio, Google Cloud Vertex AI. |
| **Skill** | Reusable markdown prompt block attached to agents (M:N). Injected into system prompt at execution time. App-scoped or system-wide (`app_id IS NULL`). |
| **SkillFile** | One bundled package file (script, reference, template) for a Skill, text/bytes split with checksum. |
| **OutputParser** | JSON-schema definition for structured LLM output. Dynamically generates a Pydantic model at runtime. |
| **Conversation** | Chat session. Memory state in LangGraph's PostgreSQL checkpointer; metadata in Conversation table. |
| **Silo** | Vector store container. Maps to a collection (`silo_{id}`) in PGVector or Qdrant (configurable per silo). |
| **Repository** | File-based document store linked to a Silo. Uploaded files are vectorized into the silo's collection. |
| **Domain** | Web scraping source. Crawled URLs vectorized into linked Silo. |
| **MCPServer** | Exposes agents as MCP tools to external clients (Claude Desktop, Cursor). |
| **MCPConfig** | Connection config for external MCP servers consumed as tool sources by agents. |
| **APIKey** | 64-character key for public API + MCP access. Scoped to an App. Shown once on creation. |

### Key Entity Relationships

```
User ──owns──► App (1:N)
User ◄──collaborates──► App  (M:N via AppCollaborator with role + status: PENDING→ACCEPTED/DECLINED)

App ──has──► Agent, Silo, Repository, Domain, AIService, EmbeddingService,
             OutputParser, Skill, MCPServer, MCPConfig, APIKey (all 1:N)

Agent ──uses──► AIService (N:1)
Agent ──links──► Silo (N:1, optional)
Agent ──uses──► OutputParser (N:1, optional)
Agent ◄──► Skill, MCPConfig, Agent (M:N — agent-as-tool composition)

Silo ◄── Repository, Domain (1:N)
MCPServer ◄──► Agent (M:N via mcp_server_agents)
```

## Architecture

### Backend (`backend/`)

```
backend/
├── main.py              # FastAPI app entry point (lifespan: CheckpointerCacheService, OIDC)
├── models/              # SQLAlchemy ORM models (import ALL via models/__init__.py)
├── schemas/             # Pydantic request/response schemas
├── repositories/        # Data access layer
├── services/            # Business logic layer
├── routers/
│   ├── internal/        # Frontend-backend API (session/OIDC auth)
│   ├── public/v1/       # External API (X-API-KEY auth, rate limiting)
│   ├── mcp/             # JSON-RPC 2.0 MCP endpoints (X-API-KEY auth)
│   └── a2a_server/      # /a2a/v1/... Agent2Agent JSON-RPC endpoints (X-API-KEY auth, opt-in per agent)
├── connectors/          # Output-channel providers: core/ (contracts, SSRF/HTTP helpers), providers/{teams_workflow,webhook}/, registry.py
├── tools/               # AI/LLM integration utilities
│   ├── ai/              # LLM provider implementations
│   └── vector_store_factory.py  # Factory for PGVector/Qdrant backends
└── auth/                # Authentication handlers
```

**Patterns:**
- Business logic in **services**, data access in **repositories**, routing in **routers**
- DB sessions via dependency injection: `db: Session = Depends(get_db)`
- Role-based access: `@require_min_role(AppRole.OWNER)`
- Async/await for LangChain and I/O operations

**Agent Execution** (`backend/services/agent_execution_service.py`):
```
User message + optional files
  → Process file attachments (PDF extraction, image encoding)
  → Get/create conversation (thread_{agent_id}_{session_id})
  → Build LangGraph chain: LLM + tools (agent-as-tool + MCP + silo retriever) + memory
  → agent_chain.ainvoke() → apply OutputParser → persist conversation → return response
```

**Memory**: `AsyncPostgresSaver` in PostgreSQL, on when `has_memory`. History is summarized by `SummarizationMiddleware` (`backend/tools/middleware/factory.py`): an attached summarization middleware, or the defaults — trigger at 85% of the model's input window capped at 150k tokens (32k if the model has no profile), keep the last 20 messages, summarize the whole older history. The legacy `memory_max_messages` / `memory_max_tokens` / `memory_summarize_threshold` columns are kept for export/import but no longer used.

### Frontend (`frontend/src/`)

```
frontend/src/
├── core/                # AppRoot.tsx — app shell (routing, providers, layout)
├── components/          # Reusable UI (ui/, forms/, playground/)
├── pages/               # Page-level components
├── services/            # api.ts — centralized HTTP client
├── contexts/            # React contexts (user, theme, settings)
└── auth/                # OIDC authentication
```

**Patterns:**
- All HTTP calls via `api.ts` — never direct `fetch()`
- Global state via React Context (`useUser()`, `useTheme()`)
- Route protection via `ProtectedRoute` and `AdminRoute` components


### Frontend UI Design Rules

The Mattin AI frontend redesign is complete.

The current frontend implementation is the visual reference
for all future UI development.

These rules apply whenever creating or modifying React
components, pages, forms, or other visual elements,
including new features and maintenance tasks.

Before implementing UI changes:

1. Read and follow: `.github/instructions/frontend-design.instructions.md`
2. Check `frontend/src/components/ui` for existing reusable components before creating new ones.
3. Reuse existing components, props, and variants whenever possible.
4. Respect the current design tokens, CSS variables, Tailwind CSS 3 conventions, responsive behavior, and light/dark themes.
5. Preserve existing functionality and visual consistency.
6. Do not redesign unrelated components or pages.
7. Follow the project's Storybook conventions for reusable UI components.

These instructions are mandatory for frontend UI tasks,
not only for explicit redesign requests.


### Frontend Internationalization (i18n)

All user-facing text in React components must follow
the existing project internationalization conventions.

Before creating or modifying UI components, read and follow
the internationalization rules defined in:

`.github/instructions/react-conventions.instructions.md`

In particular:
- Reuse existing translation keys whenever possible.
- Do not create duplicate translation keys.
- Add new keys to all supported locale files.
- Never hardcode user-facing text in JSX or TypeScript.
- Follow the existing i18n naming conventions and namespaces.
- Verify internationalization before completing UI changes.

Supported languages: `en` (source of truth), `es` and `eu` (Basque), one
`frontend/src/i18n/locales/<lang>/common.json` each, registered in
`frontend/src/i18n/index.ts`. Every new key goes into all three with the same
key path and the same `{{placeholders}}`; `frontend/tests/I18nLocales.test.cjs`
(run by `npm test`) fails on any difference. Basque (`eu`) conventions: "zu"
register, technical product terms kept as in `en` (MCP, RAG, embedding, sandbox,
middleware, API, SharePoint, Teams), plural keys `_one`/`_other`. Never leave
English or Spanish text in `eu`. Adding a new language = new locale folder +
`supportedLanguages`/`languageNames`/`resources` in `index.ts` + extend the
parity test.

These rules apply to all frontend UI development tasks,
not only explicit translation requests.

## Environment Configuration

### Backend `.env`

```env
SQLALCHEMY_DATABASE_URI=postgresql://user:pass@localhost:5432/dbname
AICT_LOGIN=OIDC                 # OIDC (Microsoft Entra, default) | LOCAL (admin-provisioned email+password)
                                # FAKE mode is retired — the dev-login endpoint no longer exists.
SECRET_KEY=                     # REQUIRED. No default. App fails fast if missing, too short (<32 chars),
                                # or a known-insecure placeholder. Rotating this key invalidates ALL sessions.
                                # Generate: python -c "import secrets; print(secrets.token_hex(32))"
AICT_OMNIADMINS=admin@example.com

OPENAI_API_KEY=sk-...
ANTHROPIC_API_KEY=sk-ant-...
MISTRAL_API_KEY=...

VECTOR_DB_TYPE=PGVECTOR         # or QDRANT
QDRANT_URL=http://localhost:6333

# OIDC (if AICT_LOGIN=OIDC)
ENTRA_TENANT_ID=...
ENTRA_CLIENT_ID=...
ENTRA_CLIENT_SECRET=...

# LOCAL mode tuning (all optional — defaults shown)
# AUTH_COOKIE_SECURE=true       # Set false ONLY for plain-HTTP local dev
# LOCAL_ACCESS_TTL_MINUTES=15
# LOCAL_REFRESH_TTL_DAYS=14
# LOCAL_LOCKOUT_THRESHOLD=5
# LOCAL_LOCKOUT_BASE_SECONDS=60
# LOCAL_TOKEN_LEEWAY_SECONDS=30
# LOCAL_SET_PASSWORD_TOKEN_MAX_AGE_HOURS=48

# SMTP for LOCAL mode set-password emails (both vars required to enable; omitting uses NoopSender)
# SMTP_HOST=smtp.example.com
# SMTP_PORT=587
# SMTP_USER=...
# SMTP_PASSWORD=...             # Never logged
# SMTP_TLS=true
# SMTP_FROM=no-reply@example.com
# SMTP_TIMEOUT_SECONDS=10

# Optional
LANGSMITH_TRACING=false
LANGSMITH_API_KEY=...

# A2A (Agent2Agent protocol) server — all optional, defaults shown.
# Full reference (every variable, deployment runbook): docs/ai/a2a-integration.md
A2A_ENABLED=true                # Kill switch: false -> every /a2a/* route 404s
A2A_PUBLIC_BASE_URL=             # Base for absolute card/RPC URLs; falls back to FRONTEND_URL, then Host header
A2A_MAX_REQUEST_MB=32            # SendMessage/SendStreamingMessage body cap
A2A_TASK_RETENTION_DAYS=30       # How long terminal tasks/events/links are kept

# A2A client (outbound calls to remote A2A agents) — all optional, defaults shown.
# Full reference: docs/ai/a2a-client.md, docs/reference/environment-variables.md#a2a-client
# Read once at startup (restart to change). Other A2A_CLIENT_* caps (timeouts, card/response/result sizes,
# MAX_CONCURRENT_CALLS=16, ADMIN_RATE_LIMIT_PER_MINUTE=10, SEND_*/RECEIVE_* file caps): see the reference above.
# A2A_CLIENT_ENABLED=true                     # Kill switch: false -> discover/create/test/refresh 503, no A2A tools built
# A2A_CLIENT_ALLOWED_PRIVATE_HOSTS=           # OPERATOR ONLY: hostnames/IPs/CIDRs allowed to resolve private; malformed entry fails startup
# A2A_CLIENT_MAX_HOPS=5                       # Delegation depth (0-100; 0 = no outbound delegation)
# A2A_CLIENT_CALL_TIMEOUT_S=120               # (max 900; also bounded by AICT_AGENT_RUN_TIMEOUT_SECONDS=600 minus 30 s)

# Input channels (Teams bot) — all optional, defaults shown; a malformed INPUT_CHANNELS_* value fails startup.
# Full reference (limits, retention, concurrency, runbook): docs/reference/environment-variables.md#input-channels, docs/ai/input-channels.md
# INPUT_CHANNELS_ENABLED=true            # Kill switch: false -> webhook 404, create/enable/test 503, queued events cancelled
# INPUT_CHANNELS_PUBLIC_BASE_URL=        # Base of the messaging endpoint URL; falls back to FRONTEND_URL, then the request host
# DBOS_APPLICATION_VERSION=              # Optional DBOS version pin (default APP_VERSION); changing it strands queued work of ALL DBOS features: drain first

# Sandbox / code interpreter (all optional, defaults shown). Session caps are per backend process (0 = unlimited);
# the execution budget is per turn (0 refuses every execution); pull caps are per turn (0 = no cap)
# Full reference: docs/reference/environment-variables.md#sandbox-providers
# OPENSANDBOX_API_KEY=            # MANDATORY with the docker `opensandbox` profile (>= 32 chars)
# SANDBOX_MAX_SESSIONS_PER_USER=3     # App Chat only
# SANDBOX_MAX_SESSIONS_PER_APP=10     # App Chat only
# SANDBOX_EVICT_MIN_IDLE_S=60
# SANDBOX_CHAT_BASH_MAX_TIMEOUT_S=60
# SANDBOX_MAX_EXECUTIONS_PER_TURN=5
# SANDBOX_PULL_MAX_FILES=20           # output files, all agents + Chat
# SANDBOX_PULL_MAX_FILE_BYTES=52428800
# SANDBOX_PULL_MAX_TOTAL_BYTES=104857600
# SANDBOX_PULL_TIME_BUDGET_S=20
# SANDBOX_PULL_MAX_CONCURRENT=2

# Embedding clients — optional, default shown
# AICT_EMBEDDING_REQUEST_TIMEOUT_SECONDS=120   # Client-side timeout (OpenAI, MistralAI, HuggingFace, Ollama, Bedrock; not Azure AI/Google)
```

### Frontend `.env`

```env
VITE_API_BASE_URL=http://localhost:8000
VITE_OIDC_ENABLED=false
VITE_OIDC_AUTHORITY=https://...
VITE_OIDC_CLIENT_ID=...
VITE_OIDC_REDIRECT_URI=http://localhost:5173/auth/success
VITE_OIDC_SCOPE=openid profile email
```

Local dev: port 5173 (Vite). Docker: port 3000.

## Notable Behaviors

- **Per-silo vector DB type**: Each silo independently uses PGVector or Qdrant
- **Dynamic Pydantic models**: OutputParser JSON schemas become Pydantic models at runtime
- **Multimodal chat**: Agents accept images (base64 or signed static URLs)
- **Secure static files**: `/static/{path}` requires cryptographic signature
- **Cascade deletion**: `AppService.delete_app()` performs ordered deletion across all entity types
- **LangSmith tracing**: Per-App key in `App.langsmith_api_key` (project = app name) with optional global env-var fallback (`LANGSMITH_TRACING=true` + `LANGSMITH_API_KEY` + `LANGSMITH_PROJECT`). Validated via `POST /internal/apps/{id}/langsmith/test`. Central module: `backend/tools/langsmith_config.py`
- **MCP dual-role**: Mattin AI acts as both MCP server (exposing agents) and MCP client (consuming external tool servers)
- **A2A server**: per-agent opt-in (`Agent.a2a_enabled`) Agent2Agent protocol v1.0 JSON-RPC server at `/a2a/v1/apps/{app_slug}/agents/{agent_id}` (`backend/services/a2a_server/`, `backend/routers/a2a_server/`). The SDK's task/event tables are Alembic-managed under `a2a_*` names and bound through `backend/services/a2a_server/sdk_models.py` + `storage.py` (narrow injection of three private SDK attributes); the `a2a-sdk` dependency is an **exact pin**, re-validated by `tests/integration/a2a_server/test_sdk_contract.py` on every bump. By convention no module under `backend/` is ever named `a2a` (it would shadow the SDK package on `sys.path`). Full reference: `docs/ai/a2a-integration.md`
- **A2A client**: per-App `A2AConnection` (`services/a2a_client/`, `/internal/apps/{id}/a2a-connections`, ADMINISTRATOR writes, VIEWER reads/exports only connections without credentials); tables `a2a_connection`, `agent_a2a_connection`, `a2a_connection_context` (migration `a2ac001`). Each usable connection is a tool `a2a_<name>` (renaming changes it, so HITL rules stop matching), not offered in App Chat. `A2A_CLIENT_ALLOWED_PRIVATE_HOSTS` is operator-only (a hostname trusts its DNS; list IPs/CIDRs to pin; malformed entry fails startup). Credentials go only to the pinned origin, with re-entry on retarget. File sending is opt-in. Continuity per (conversation, connection), removed with the conversation/connection/agent/App. Risks and limits: `docs/ai/a2a-client.md`
- **No plugin system**: SharePoint sync (`services/sharepoint/`) and agent metrics (`services/agent_metrics_collector.py` + `agent_metrics_recorder.py`, `routers/internal/metrics.py`, dashboards at platform/app/agent level) are regular core features — the former open-core `mattin.plugins` entry-point loader and `/internal/capabilities` endpoint were removed
- **Scheduled tasks** (DBOS, `backend/scheduling/`): runs execute as the task, not a user (`task_user_context`) — conversations carry `Conversation.scheduled_task_id` with `user_id` NULL, system-LLM usage bills the creator, metrics use the `SCHEDULED_TASK` channel. Each run stores its answer + produced files (`scheduled_task_run.output_text/output_files`); only the newest `max_runs_retained` (default 10) are kept. Deleting a task (or its agent/app) removes its schedule, conversations, history, files and temp silos. Published tasks (`marketplace_visibility`) show read-only results in the marketplace's "Scheduled tasks" tab
- **Video/audio indexing lives on the silo**: `Silo.transcription_service_id` (required for media) and `Silo.video_ai_service_id` (optional, `supports_video`) drive `tasks/media_tasks.py`. Repositories still configure them in their form, but the values are stored on the repository's silo (`Repository.transcription_service_id` is a read-through property). `Media.silo_id` is always set; `Media.repository_id` is NULL for media sent straight to a silo: the public `POST /silos/{id}/docs/index-file` queues video/audio (202 + `media_id`; status at `GET /silos/{id}/media/{media_id}` while processing — once indexed its file and row are deleted, only the vectors remain, like documents), plus `POST /silos/{id}/media/youtube`; caller `metadata` is attached to every chunk (`Media.custom_metadata`)
- **Human approvals** (`services/hitl_approval_service.py`): every human-in-the-loop pause gets a `hitl_approval` row (owner, actions by `action_id` = tool call id, `expires_at`). Only the requester (same user / same API key) can answer, once (row compare-and-set); answers go through `/internal/approvals/{id}/…` and `/public/v1/app/{app}/approvals/{id}/decisions`. Unanswered approvals are rejected — never approved — by `services/hitl_expiry_worker.py`; non-interactive channels (MCP, scheduled, OpenAI-compatible, platform chatbot) reject the pause on the spot. Changing an agent's approval rules cancels its pending approvals
- **Service end-of-service**: AI, embedding and sandbox services have optional `end_of_service_at` (00:00 UTC) + `deprecation_notice` (<=1000 chars; migration `svceos001`). Status active/deprecated/retired is computed at read time (`utils/service_lifecycle.py`; window = setting `service_end_of_service_warning_days`, default 30, env `AICT_SYSTEM_SERVICE_END_OF_SERVICE_WARNING_DAYS`, 0 = no deprecated phase). Retired services are blocked where LLM/transcription/video/embedding clients are built (`ensure_service_active`): HTTP 409 `SERVICE_RETIRED`, SSE `service_retired`, MCP `isError`, A2A failed task, scheduled runs failed without retry. Test connection, delete and cleanup are never blocked; retired services can't be newly selected. Omitted lifecycle field on update keeps its value, explicit null clears it. "Used by" endpoints + `POST /internal/apps/{id}/ai-services/{id}/move-agents` (`expected_count` mismatch -> 409, nothing changes). Internal API only exposes `lifecycle_warnings`. Known limits: silo chunk-neighbour view blocked on retired silos; sandbox export/import is 501. Docs: `docs/guides/chat-bot/kb-ai-services.md`
- **Output channels / connectors**: scheduled-task results are delivered to Teams Workflow and generic HTTPS webhook (HMAC / bearer / none) destinations. `backend/connectors/core/` holds the provider-neutral contracts (`OutboundProvider`/`InboundProvider`, `ProviderDescriptor`, `OutboundCapabilities`, `UpdatePolicy`) plus SSRF/pinned-HTTP helpers; each provider is a folder under `connectors/providers/{teams_workflow,webhook}/`; `connectors/registry.py` is the single explicit map (`_REGISTRY`) and `DestinationSettings` union. Orchestration lives in `services/output_channels/`, DBOS workers in `scheduling/output_delivery.py` (stable names: queue `output-deliveries`, `process_output_delivery_step`, `output_delivery_workflow`, `output_delivery_reconciler`, workflow id `output-delivery-{id}-g{gen}`). Dependency direction and import rules are enforced by `tests/unit/connectors/test_architecture_guard.py` and `test_import_isolation.py`; a new provider must pass `tests/unit/connectors/conformance`. Adding one touches: its folder + `registry.py` entry/union + the create-schema `provider_key` Literal + the OpenAPI golden fixture + the frontend (`components/output/`, `OutputDestinationsPage`, `ScheduledTaskFormPage`, `api.ts`). The old `backend/output/` package no longer exists. One stale-"sending" rule (`classify_stale_sending` in `delivery_policy.py`) serves both the processor and the reconciler. Guide: `docs/ai/connectors-adding-a-provider.md`
- **System skills**: platform-wide skills (`Skill.app_id IS NULL`) are seeded create-if-missing from `backend/system_defaults.yaml`'s `skills:` block on every backend startup, in all deployment modes (self-managed and SaaS alike)
- **App Chat**: a "Chat" menu entry per App (min role VIEWER) where the user picks AI service, silo, skills and MCP configs per message (`/internal/apps/{app_id}/chat`, `backend/services/internal_chat/`, `routers/internal/internal_chat.py`). It runs on a hidden internal agent per App (`Agent.kind='internal_chat'`, created on first use, never exposed in lists, export, marketplace, MCP, A2A or the public API, 404 on every other surface) that is never modified: each turn builds a frozen `ResolvedChatConfig`. Everything is per user (conversations, files, defaults, threads; no one else can read them). No per-agent approval/PII rules; chat failures log/record only class names + a correlation id. One turn at a time per conversation (a second one gets 409 `CONVERSATION_BUSY`). Attachments are indexed into a hidden per-conversation temp silo with `App.default_embedding_service_id`, else sent whole; temp silos are hidden from every silo/repository/output-parser list and 404 by id. Administrators can now update App settings, except the LangSmith key (owner only). Tables `conversation_turn`/`chat_user_default`/`chat_conversation_state`, migrations `ichat001`..`ichat004` (`ichat004` = `Conversation` indexes; the `ichat001` downgrade deletes Chat data and purges temp repos/silos/vectors/checkpoints (by exact thread id; threads without a Conversation row stay), refuses if a temp silo is in Qdrant, leaves files under `data/tmp` - roll back = downgrade first, then old image). Step limit: `AICT_CHAT_RECURSION_LIMIT` (100; Chat only, ~33 tool-using model calls at ~3 steps each) / `AICT_AGENT_RECURSION_LIMIT` (50, ~16); exhausted -> 422 `STEP_LIMIT_REACHED` / SSE `step_limit_reached`, conversation kept. Per-turn `CHAT_MAX_FILES_PER_TURN` (10; 422 `TOO_MANY_FILES` on both routes), `ATTACHMENT_INDEXING_TURN_BUDGET_S` (120). Removing/leaving an App deletes that member's Chat data of that App. Privacy is DB/API-level only (admins/operators control endpoints, MCP URLs, skills, LangSmith); accepted: the Chat always has `download_url_to_workspace` (prompt-injection exfiltration); image links are signed `/static` URLs without expiry. Hide the entry with `navigation: { remove: ['/apps/:appId/chat'] }` in `clientConfig.ts` (menu only). Playground/public file and chat endpoints now 404 on a `conversation_id` that is not the caller's. **Code interpreter** (opt-in, `App.chat_code_interpreter_enabled`, default false, `ichat003`, changed by ADMINISTRATOR+; hidden agent keeps `enable_code_interpreter=false`, enablement only from the turn config): switch on uses the App default sandbox service (retired -> none, no fallback), else the system default (`SANDBOX_DEFAULT_PROVIDER`); `GET /options` has `code_interpreter {enabled, reason}`, the turn's truth is `turn_config.code_interpreter`. One sandbox per conversation (`conv_{agent}_{conversation}`, destroyed on reset/delete/user deletion), open to every member incl. VIEWER, no approval. Chat-only limits: 3/user and 10/App live sandboxes (per backend process; own idle >= `SANDBOX_EVICT_MIN_IDLE_S` evicted, never another user's), Bash cap 60 s, no background shells; 5 executions per turn (agents' REPL too; shared REPL+Bash in the Chat). Output files (all agents, `services/sandbox_output_pull.py`, `SANDBOX_PULL_*`) are capped; skipped ones become the Chat warning `{kind: "sandbox_output", id: <count>}` / `metadata.outputs_skipped` for agents. Accepted risks (OpenSandbox sandboxes not isolated from each other, default egress, system-default provider charged to the platform, no approval, memory/disk exhaustion by a member): see `docs/ai/app-chat.md#code-interpreter`. Docs: `docs/ai/app-chat.md`, `docs/guides/chat-bot/app-chat.md`
- **Input channels / Teams bot**: per-App `InputChannel` binds an agent to a messaging platform (today `teams_bot`, an Azure Bot) behind the public webhook `POST /public/v1/channels/{public_id}/events` (no API key, hidden from OpenAPI; uniform 404/401/403, 200 without body). Admin API `/internal/apps/{id}/input-channels` (VIEWER reads, ADMINISTRATOR writes; create/PATCH run a connection test first), UI at Settings > Input Channels. Kill switch `INPUT_CHANNELS_ENABLED=false` (webhook 404, queued events cancelled, writes 503). **DBOS is required to process**: no DBOS in the process -> webhook 503 and nothing recorded (`processing_available` in the list describes only the answering process); with DBOS down no maintenance runs either. Processing is **at-least-once**: a crash mid-turn can re-run the agent (duplicate reply, LLM usage billed twice; `outcome=recovered_rerun` counts it). Stable DBOS names (renaming breaks recovery): queues `input-channel-turns` (partitioned by conversation, `partition_concurrency=1`), `input-channel-notices`, `input-channel-maintenance` (`worker_concurrency=1`, never `global_concurrency`), workflows `input_channel_turn_workflow`/`input_channel_notice_workflow`/`input_channel_maintenance`, steps `ic_begin_event_step`/`ic_run_agent_step`/`ic_send_reply_part_step`/`ic_finish_event_step`, workflow id `input-channel-event-{channel_id}-{event_key_hash}`; args/results are ids and codes only; a session advisory lock (`services/input_channels/conversation_guard.py`) backs the partition. `input_channel_event` is the source of truth (migration `inch001`, down `a2ac001`); `pending_text`/`pending_reply` live in the DB only until the event is terminal (CHECK-enforced), stuck events fail as `STUCK_EVENT` after 24 h, terminal rows go after 7 d; no text in DBOS tables. Identity `input_channel_{id}` (no user/role, caller type `INPUT_CHANNEL`), billed to `created_by` else the App owner (`BILLING_FALLBACK_OWNER`); conversations (`source=INPUT_CHANNEL`, `user_id` NULL) are 404 on every other surface; no human approvals. Groups/channels prefix input with `[sender: <name>]`, a hint to the model, never authorization. Teams auth: RS256 JWT from Bot Framework or (single tenant) Entra keys, tenant allow-list, replies only to `smba.trafficmanager.net`. Rate limits are per process. **DBOS only recovers/dequeues workflows of its own `application_version`** (`APP_VERSION`, or `DBOS_APPLICATION_VERSION`): pin it where `APP_VERSION` changes per release; setting/changing/removing it strands the queued work of every DBOS feature, so drain first. Rollback: kill switch, drain, `delete_schedule("input-channel-maintenance")`, cancel `input-channel-event-%` and `sched-input-channel-maintenance-%`, then the old image (`alembic downgrade a2ac001` before an image older than `inch001`). New provider = folder under `connectors/providers/<key>/` + `registry.py` + conformance kit + frontend `providers/<key>/`. The compose file passes every `INPUT_CHANNELS_*` variable. Docs: `docs/ai/input-channels.md` (operations & runbook), `docs/guides/teams-bot-channel.md`

## Anti-Patterns

- Direct `fetch()` in frontend — use `api.ts`
- Business logic in routers — belongs in services
- Raw SQL queries — use SQLAlchemy ORM
- Skipping migration downgrade tests — always verify rollback works
- Manual version bumping — use semantic versioning tooling

## Additional Documentation

- `docs/AUTHENTICATION_MIGRATION_GUIDE.md` — Auth system details
- `docs/EXTERNAL_MCP_SETUP.md` — MCP integration
- `docs/testing/` — Full testing guide
- `.github/copilot-instructions.md` — Comprehensive domain reference and agent conventions
- API Docs: http://localhost:8000/docs/internal and http://localhost:8000/docs/public
