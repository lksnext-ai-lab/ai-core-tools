# Agent System

> Part of [Mattin AI Documentation](../README.md)

## Overview

The **Agent System** is the core execution engine of Mattin AI, powered by **LangGraph** — a framework for building stateful, multi-turn conversational agents with tool support. Agents are LLM-powered assistants that can:

- Execute multi-turn conversations with memory
- Use tools (functions) to perform actions
- Retrieve context from vector stores (RAG)
- Integrate with MCP servers for extended capabilities
- Stream responses via Server-Sent Events (SSE)

**Key features**:
- **Unified execution interface**: Both internal and public APIs use the same agent execution service
- **Tool support**: Built-in tools (date/time, file access, scraping, PDF, transcription) + custom tools
- **Memory management**: Conversation history persisted via checkpointer with configurable limits
- **File attachments**: Process uploaded files during agent execution
- **Skills system**: Reusable, package-based skills — app-scoped or platform-wide system skills, with optional sandbox activation and an opt-in LLM router (see [Skills guide](../guides/skills.md))
- **MCP integration**: Connect to Model Context Protocol servers — tools are loaded for both top-level agents and agents used as sub-tools by other agents

## Agent Configuration

### Agent Model

```python
class Agent(Base):
    __tablename__ = 'Agent'
    
    agent_id = Column(Integer, primary_key=True)
    app_id = Column(Integer, ForeignKey('App.app_id'))
    name = Column(String(255))
    description = Column(String(1000))
    system_prompt = Column(Text)                   # Agent instructions
    prompt_template = Column(Text)                 # User message template
    type = Column(String(45), default='agent')     # 'agent' or 'tool'
    is_tool = Column(Boolean, default=False)       # Can this agent be used as a tool?
    service_id = Column(Integer, ForeignKey('AIService.service_id'))
    silo_id = Column(Integer, ForeignKey('Silo.silo_id'))  # Linked vector store
    output_parser_id = Column(Integer, ForeignKey('OutputParser.parser_id'))
    temperature = Column(Float, default=0.7)
    request_count = Column(Integer, default=0)
```

**Key configuration fields**:

| Field | Purpose |
|-------|---------|
| `system_prompt` | Instructions and personality for the agent |
| `service_id` | LLM to use (OpenAI, Anthropic, etc.) |
| `silo_id` | Vector store for RAG (optional) |
| `output_parser_id` | Structured output schema (optional) |
| `temperature` | LLM sampling temperature (0.0-1.0) |
| `marketplace_visibility` | `UNPUBLISHED` / `PRIVATE` / `PUBLIC` (default `UNPUBLISHED`) |
| `enable_code_interpreter` | Enable code interpreter tool (default `false`). The App Chat does not use this flag: its code interpreter is an App-level switch, see [App Chat](app-chat.md#code-interpreter) |
| `server_tools` | JSON list of server-side built-in tool configs (default `[]`) |

**Linked resources**:
- `ai_service`: LLM configuration (OpenAI, Anthropic, etc.)
- `silo`: Default vector store for RAG
- `output_parser`: Structured output schema
- `skill_associations`: AgentSkill (many-to-many)
- `mcp_associations`: AgentMCP (many-to-many)
- `tool_associations`: AgentTool (self-referential, agents as tools)
- `marketplace_profile`: `AgentMarketplaceProfile` (1:1, optional) — marketplace catalog metadata

### Creating an Agent

Via Internal API:

```bash
POST /internal/agents
Content-Type: application/json

{
  "name": "Customer Support Bot",
  "description": "Answers customer questions about products",
  "system_prompt": "You are a helpful customer support agent. Be polite and concise.",
  "service_id": 1,
  "silo_id": 2,
  "temperature": 0.7
}
```

## Execution Engine

### AgentExecutionService

The `AgentExecutionService` is the unified service for agent execution, used by both internal and public APIs.

**Key methods**:

```python
class AgentExecutionService:
    async def execute_agent_chat_with_file_refs(
        agent_id: int,
        message: str,
        file_references: List = None,
        search_params: Dict = None,
        user_context: Dict = None,
        conversation_id: int = None,
        db: Session = None
    ) -> Dict[str, Any]:
        """
        Execute agent chat with persistent file references.
        
        Args:
            agent_id: ID of the agent to execute
            message: User message
            file_references: List of FileReference objects from FileManagementService
            search_params: Optional search parameters for silo-based agents
            user_context: User context (api_key, user_id, etc.)
            conversation_id: Optional conversation ID to continue existing conversation
            
        Returns:
            Dict containing agent response and metadata
        """
```

**What it does**:
1. **Load agent** from database
2. **Validate access** (user has permission to use this agent)
3. **Process file attachments** (extract content from uploaded files)
4. **Perform RAG retrieval** (if agent has a silo and search_params provided)
5. **Augment prompt** with file content and RAG context
6. **Create LangGraph agent** via `create_agent()`
7. **Execute agent** and stream response
8. **Persist conversation** history

### Message Processing

**Message flow**:

```
User Message + File Attachments
    ↓
Extract file content (PDF, images, etc.)
    ↓
Perform RAG search (if silo linked)
    ↓
Construct augmented prompt:
  - System prompt
  - File content
  - RAG context
  - User message
    ↓
Send to LangGraph agent
    ↓
Stream response via SSE
```

### RAG Context

If agent has a linked silo, RAG context is automatically retrieved:

```python
if agent.silo_id and search_params:
    retriever = get_vector_store_retriever(agent.silo)
    docs = retriever.get_relevant_documents(message)
    # Add docs to context
```

### Whole repository files (`get_repository_file`)

When the agent's silo belongs to a **repository**, the agent also gets `get_repository_file`
(`backend/tools/repository_file_tools.py`). Search returns only chunks; this tool fetches one entire file, for
example a meeting-minutes template the agent must fill in, so users don't have to upload it every time.

- **Lookup**: the file is identified by the `ref` or `name` in the search results' metadata, its path in the
  repository, or its bare name. An ambiguous or unknown name returns an error listing the candidates or the
  available files. Only the repository behind the agent's own silo is reachable (fixed when the tool is
  built), and paths are resolved inside that repository's folder.
- **Result**: the file's text, extracted the same way as chat uploads (`extract_text_from_path`: PDF, `.docx`,
  txt/md/json/csv). Other types are still copied, without text.
- **`destination="input"`** (default): copied to the turn's `input/<name>`, like an upload but **not** listed
  in the conversation's files. With a code interpreter it is also available at `input/<name>` in the sandbox:
  staged on the lazy handle (`_LazySandboxHandle.stage_input_file`) and pushed when the sandbox is first
  prepared, or right away if it already is. It never creates a sandbox by itself.
- **`destination="output"`**: copied to `output/<name>`, so it is registered at the end of the turn and the
  user can download it from the files panel.
- **Not available** in the App Chat, or for silos that are not backed by a repository (custom, domain,
  SharePoint). No size limit yet.

Prompt example: *"Before writing the minutes, call `get_repository_file` with `plantilla_acta.docx` and follow
that template exactly."*

## Memory Management

### Conversation memory

Agents with `has_memory` keep their history in the LangGraph PostgreSQL checkpointer and summarize it
with LangChain's `SummarizationMiddleware` (`backend/tools/middleware/factory.py`). An attached
`summarization` middleware sets the values; otherwise these defaults apply:

| Setting | Default | Source |
|---|---|---|
| Trigger | 85% of the model's `max_input_tokens`, at most 150,000 tokens; 32,000 when the model has no profile (custom endpoints, Ollama) | Deep Agents summarization defaults; Anthropic compaction default trigger |
| Keep | Last 20 messages | LangChain `SummarizationMiddleware` default |
| Tokens to summarize | No limit (the whole older history, already bounded by the trigger) | Deep Agents `create_summarization_middleware` default |

The legacy `memory_max_messages`, `memory_max_tokens` and `memory_summarize_threshold` agent columns are
kept for export/import compatibility but are no longer read.

## Retired Services

When a service an agent needs (main LLM, OCR vision/text model, transcription, video, embedding of a linked silo, middleware LLM, or an agent-as-tool's LLM) is past its end of service, the turn fails with `ServiceRetiredError` (HTTP `409 SERVICE_RETIRED`, SSE `error` with `code: "service_retired"`, scheduled runs failed without retry). The exception is the sandbox service: a retired one disables the code interpreter for the turn instead of failing it ([details](rfc-sandbox-providers.md#sandbox-service-end-of-service)). See [Service End of Service](../guides/chat-bot/kb-ai-services.md#service-end-of-service) for the user-facing behavior.

Known limitations:
- A tool that turns out to be retired mid-turn may leave an unanswered tool call in the agent's memory; the next turn recovers through the existing checkpoint rollback.
- Users of a published marketplace agent see the retirement message (service name and notice) of the owning App's service. This is accepted.

## Tool permissions (`tool_authorization`)

An agent can carry a **Tool permissions** middleware (`MiddlewareType.TOOL_AUTHORIZATION`, shown as "Tool permissions" / "Permisos de tools" in the UI) that decides which tools the model is offered and which calls may run, with optional rules on each argument. Create it under **App -> Middlewares**, attach it from the agent's **Advanced** tab (one per agent, like any middleware type). User-facing steps: [Middleware behaviour and test checklist](../testing/middleware.md).

### Policy

```json
{
  "default": "deny",
  "mode": "observe",
  "tools": {
    "search_docs_12": {},
    "read_file": {"args": {"path": {"type": "subpath", "root": "/workspace"}}},
    "server:web_search": {}
  }
}
```

| Field | Meaning |
|---|---|
| `default` | `deny` (default): only listed tools are allowed. `allow`: listed tools get their argument rules, the rest is allowed |
| `mode` | `observe` (default): nothing is blocked, would-be denials are logged, streamed to members and counted. `enforce`: denials block the call |
| `tools` | Rules by exact tool name. A tool without `args` accepts any arguments; with `args`, only arguments that have a rule (`allow_unknown_args: true` also lets unlisted ones through); a missing argument that has a rule is denied |

Rule types per argument: `any`, `exact`, `one_of`, `not_one_of`, `pattern` (glob), `regex`, `range`, `subpath`, `url_safe`, `url_pattern`, `cidr`, `shlex`. `default=deny` with `enforce` and no tools is rejected (it would block everything). Limits: 500 tools, 50 argument rules per tool, 2000 in total, 32 `regex`/`pattern`/`url_pattern` rules, 10,000 `one_of`/`not_one_of` values, 256 KiB. Server (provider) tools are named `server:<name>` (`server:[a-z0-9_]+`) and only take allow/deny, no argument rules. MCP tools are named as the MCP server publishes them (no prefix). Names are compared exactly (no case or Unicode normalization). Roles: anyone with VIEWER can read a policy (and `effective-tools`); creating, editing, importing and deleting middlewares needs ADMINISTRATOR.

### How it works

| Aspect | Behaviour |
|---|---|
| Engine | The policy engine is `tenuo` (**exact pin** `==0.3.11`, contract tests in `tests/unit/tools/tool_authorization/test_tenuo_contract.py`). `backend/tools/middleware/tool_policy.py` is the **only** module that imports it, lazily (first use costs about 0.5 s; the router and factory warm it off the event loop). No Tenuo framework adapters, no global config, no cloud client: `TENUO_*` environment variables are scrubbed before the first import and the `tenuo` logger is pinned to WARNING |
| Single translator | The stored JSON is validated by `ToolAuthorizationConfig` and compiled by the translator on every write; the compiled policy is cached by content (bounded by weight: 128 entries, budget 64,000; see Footprint below). Regular expressions/globs are checked and evaluated only by the engine's Rust core (never Python `re`), with a size/cost budget per pattern (1600) and per policy (16000) |
| Warrant per turn | When the agent is built, an ephemeral warrant is minted for the **final** tool list and held only by the middleware instance (never in LangGraph state, the checkpoint or the DB). The issuer key is generated per process and never persisted; there is no per-tenant state and no network access. TTL = 4 x `AICT_AGENT_RUN_TIMEOUT_SECONDS` + 300 s |
| Placement | Always the **last** middleware (innermost), whatever its `order`, so it sees the final tools and arguments. It both hides non-allowed tools from the model and checks each call |
| What is checked = what runs | In `enforce`, arguments are coerced through the tool's own call schema (`"5"` -> `5`) and the coerced values are evaluated **and** executed; only the keys the model sent are evaluated. Tools with argument rules whose schema has `@field_validator`/`@model_validator`, `model_post_init` or normalizing config are denied (`evaluation_error`), because those would change the value after the decision; `Annotated` validators must be idempotent. In `observe` the original request always runs. Very large arguments briefly block the loop (about 8 ms/MB) |
| Unknown tool | A call to a tool that was not built is answered "Tool not available" in `enforce` (no handler call, no `DENIED` row); in `observe` it passes through unevaluated |
| Denial | The model receives a tool error `Tool call not authorized by policy (ref: <id>)`. `ref` is random and also appears in logs and the `tool_denied` event. Nothing derived from argument values is logged, streamed or stored. Each decision logs one line `tool_policy.decision outcome=... agent_id=... app_id=... tool=... error_type=... field=... warrant_id=... mode=<m> ref=<r> exc_class=<ClassName\|None>`; `exc_class` is the exception class name only, never its message or values |
| App Chat | Does not apply (the hidden internal agent never has a policy) |

### Fail-closed

A stored policy that no longer validates, an engine that cannot load, a failed mint or a tool-name collision aborts the turn **before** the model runs, **even in `observe`** (deliberately stricter than other middleware types, which are skipped with a warning). The client-facing message is fixed (no reason, agent id, tool names or policy content).

| Cause | HTTP | SSE `error` | Other channels |
|---|---|---|---|
| Invalid config, duplicate tool name | `409` `error_code: "TOOL_POLICY_INVALID"` | `data.code: "tool_policy_invalid"` | MCP `isError`; A2A failed task with a fixed text; scheduled run failed, **not retried** |
| Engine unavailable, mint failed | `503` `error_code: "TOOL_POLICY_UNAVAILABLE"` + `Retry-After: 30` | `data.code: "tool_policy_unavailable"` | same as above (scheduled: not retried, the next run is the retry) |

HTTP JSON codes are upper case, SSE codes lower case (also `extra.error_kind`). One metrics `ERROR` row is written per failed turn. Handlers: `backend/utils/tool_policy_errors.py`, `backend/main.py`. A failed engine import is not retried for 30 s.

**Name collisions.** With a policy, MCP tools that use a reserved platform/sub-agent/A2A name (present that turn or not) and every copy of a name published by more than one MCP server are dropped (also in `observe`). Any other duplicate tool name aborts the turn as `duplicate_tool_name`. In `enforce`, any tool named `server:*` that is not a provider tool is denied. Agent names with a reserved shape are rejected on create, rename and import.

### Sub-agents and OCR

Each agent evaluates its **own** policy. For an agent used as a tool, the parent's policy decides whether the sub-agent tool is offered (by tool name), and the sub-agent's own policy governs its tools. A sub-agent whose policy is invalid or unavailable does not break the parent unless it is invoked: the call returns the fixed tool error "Tool unavailable: its tool permissions cannot be applied." and the turn continues (`ServiceRetiredError` still propagates). OCR agents accept only `tool_authorization` (when used as a sub-agent); their other middlewares do not apply. Decisions of a sub-agent are recorded on its own execution, not the parent's.

### Events and the UI

- **SSE `tool_denied`** (one per blocked call, also in `observe`). Member channels (Playground, App Chat channel) get `{tool_call_id, tool, ref, code, field?, mode, enforced, subagent_id?, subagent_name?, parent_tool_name?, raw_tool_call_id?}`; `code` is the reason vocabulary below and `field` an argument **name**, never a value. Every other channel (public API, marketplace, platform chatbot, any new channel) gets only `{tool_call_id, tool, ref}` and **never** `observe` events (redacted once, in `AgentStreamingService.stream_agent_events`).
- **`tool_end.outcome`** is `"denied"` for a call the policy blocked (it wins over HITL's `"rejected"`).
- **Reason vocabulary** (`ERROR_TYPES` in `tool_policy.py`): `tool_not_allowed`, `constraint_violation`, `missing_argument`, `expired`, `invalid_arguments`, `evaluation_error`, `policy_denied`. Metrics store it in `agent_tool_call.policy_reason`.
- **Metrics**: a blocked call is a tool-call row with status `DENIED` (duration 0). In `observe`, the row of the tool that actually ran gets `policy_would_deny = true`. Responses add `tool_denied`/`tool_would_deny` (summary) and `denied`/`would_deny`/`denied_by_reason`/`would_deny_by_reason` (tools table). Invalid arguments are an `ERROR` row with reason `invalid_arguments`: it counts as an error and stays in the error-rate denominator (`errors / (calls - denied)`), but, like `DENIED` rows, it is excluded from average/p95 duration. An observe-mode would-deny with no reason is reported under `unknown`; an observe `evaluation_error` counts as would-deny with reason `evaluation_error`. The event contract (`mattin.tool_policy` custom event and its metadata keys) lives only in `backend/services/agent_metrics_collector.py`.
- **Catalog endpoints** `tool-catalog` and `effective-tools`: see [Internal API](../api/internal-api.md#tool-permissions-endpoints). The agent form shows notices from `effective-tools` (rules that match no tool, reserved names, HITL tools the policy denies, "would be blocked" in `observe`).

### Import, export and renames

The policy travels with the agent (selecting components always includes it, with a warning). On import it is validated before anything is written: an invalid policy aborts with `422`, an engine fault with `503`; tool-agent renames done by the import are applied to the rule keys, and a collision after renaming is `422` (fail closed; swaps and chains are allowed). Renaming an agent in the App rewrites the rules of its parents' policies; the rename fails with `400` if a parent's policy already has a rule for the new name, if the policy rewritten with the new name would be invalid, or if the policy that contains the old name is shared with a non-parent agent (a policy without the old name never blocks it). A silo or A2A connection rename (slug change) is **not** followed: its rule becomes orphaned (shown in the notices) and, with `default=deny`, the tool is blocked.

### Limits and accepted risks

- **Limits, not isolation.** The check runs in the backend process, in front of the tool; it limits what the model may ask for, it does not sandbox the tool. It only sees **top-level** arguments.
- **Rule semantics.** `range` is evaluated as float64 (integers above 2^53 are rejected). `subpath` does not resolve symlinks. `url_safe` does not resolve DNS and accepts public-suffix wildcards (`*.co.uk`, `*.github.io`). `shlex` checks only the command word. `not_one_of` is a denylist (`RM` and ` rm` are different values). `pattern` (glob) crosses `/` and is not normalized (`docs/*` matches `docs/a/../../etc`): use `subpath` for paths. A tool listed with no argument rules accepts any argument. Inline regex flags only at the start of the pattern; verbose mode `(?x)` and Rust-only syntax (`(?<n>)`, `\Q..\E`, `\x{..}`) are rejected.
- **Names, not identities.** Authorization is by tool name. An EDITOR who creates a new sub-agent named like an allowed key of the parent's policy and attaches it inherits that rule (renaming onto an existing key is rejected).
- **Any EDITOR can remove the policy** (detach the middleware) from an agent they can edit. Accepted risk; the policy is a guardrail for the model, not an access control against editors.
- **External surfaces reveal that a policy exists.** The fixed `409/503` codes (public API, marketplace, MCP, A2A, OpenAI-compatible) show that the agent has a tool-permissions middleware and whether it is misconfigured or the engine is down. No reason, tool names or policy content.
- **VIEWER visibility.** A VIEWER reads the full policy and, in `effective-tools`, the `a2a_<name>` tool names of connections whose credentials they cannot see (names only, no URL or credentials). Sub-agent ids/names already appear in `tool_start`/`tool_end` of public channels (pre-existing).
- **Observe is approximate.** `observe` does not change execution (no coercion). An `evaluation_error` in `observe` is counted as `would_deny`. Server tool `server:code_interpreter` does not work with Anthropic models (pre-existing). The HITL wrapper text "Executed instead..." can appear next to a denial (LangChain text).
- **Import is not atomic.** Policies are validated before writing, but collisions that depend on the real renames of imported sub-agents are known only after those are created: the import fails with `422` and may leave those sub-agents behind.
- **Streaming.** The per-stream queue of `stream_guard` is unbounded against slow SSE clients (pre-existing).
- **Rollback.** Migration `tauth001` adds status `DENIED` to `agent_tool_call_status` and `policy_reason` / `policy_would_deny` to `agent_tool_call`. Its **downgrade deletes the `DENIED` rows** (history of denials is lost; the enum value stays, PostgreSQL cannot drop it). Roll back = downgrade first, then the old image: the old image does not know revision `tauth001` and fails to start ("Can't locate revision tauth001"). With Docker, before switching images:

  ```bash
  cd docker
  docker compose run --rm backend sh -c "cd / && python -m alembic downgrade a2ac001"
  ```

  The image keeps `alembic/` and `alembic.ini` at `/` (the app runs from `/aict_backend`), hence the `cd /`. The downgrade `DELETE` scans `agent_tool_call`: run it in a low-traffic window. If it times out waiting for a lock, raise `ALEMBIC_LOCK_TIMEOUT` (default `5s`, read in `alembic/env.py`).
- **Footprint.** About 13.5 MB per in-flight turn for a policy at the size cap (an estimate). The compiled-policy cache holds at most 128 entries and a weight budget of 64,000, where an entry weighs `1 + regex cost + list values // 10`. Worst case per worker (multiply by `UVICORN_WORKERS`): about 47 MB for value-list-heavy policies (about 64 policies of 10,000 values, roughly 0.74 MB each) and about 64 MB for regex-heavy ones.

## Conversation Persistence

### ConversationService

Manages conversation history storage and retrieval:

```python
class ConversationService:
    def create_conversation(agent_id: int, user_id: int, title: str, db: Session):
        """Create a new conversation session"""
        
    def get_conversation(conversation_id: int, db: Session):
        """Retrieve conversation by ID"""
        
    def get_user_conversations(user_id: int, db: Session):
        """Get all conversations for a user"""
        
    def add_message(conversation_id: int, role: str, content: str, db: Session):
        """Add a message to conversation history"""
```

**Conversation model**:

```python
class Conversation(Base):
    __tablename__ = 'Conversation'
    
    conversation_id = Column(Integer, primary_key=True)
    agent_id = Column(Integer, ForeignKey('Agent.agent_id'))
    user_id = Column(Integer, ForeignKey('User.user_id'))
    title = Column(String(255))
    messages = Column(JSON)  # Message history (serialized)
    create_date = Column(DateTime)
    last_message_date = Column(DateTime)
```

**Session-based conversations**: Each conversation has a unique ID (session ID) that maps to a LangGraph checkpointer thread ID.

## Skills

Skills are reusable, Markdown-driven specializations (`SKILL.md` + optional bundled files) attached to agents (M:N via `AgentSkill`). A skill can be **app-scoped** (`Skill.app_id` set) or a **system skill** (`Skill.app_id IS NULL`, platform-managed, YAML-seeded at startup). `Agent.skill_router_enabled` optionally turns on an LLM pre-selection step (default off) that narrows which attached skills are surfaced on a given turn.

See the [Skills guide](../guides/skills.md) for the full package format (frontmatter contract, `allowed_tools` metadata-only clarification), system skills, sandbox activation, and the opt-in router. `backend/tools/skill_tools.py` provides the `load_skill` / `read_skill_file` tools exposed to the agent at runtime; `backend/tools/skill_tools.py::resolve_agent_skills` is the single source of truth for which of an agent's attached skills are actually usable on a given turn (drops disabled skills, dedupes by normalised name).

## File Attachments

### File Upload

Files can be uploaded via:

1. **Internal API**: `/internal/repositories/{repo_id}/files`
2. **Public API**: `/public/v1/files`

**Supported file types**:
- **PDF**: Text extraction or OCR
- **Images** (PNG, JPEG): OCR via vision models
- **Audio** (MP3, WAV): Transcription via Whisper
- **Text** (TXT, MD): Direct read

### Content Extraction

File content is extracted during agent execution:

```python
# Extract text from PDF
text = extract_text_from_pdf(file_path)

# OCR from image
text = extract_text_from_image(image_path, vision_llm)

# Transcribe audio
text = transcribe_audio(audio_path)
```

### Attachment Processing During Execution

**Flow**:

1. **User uploads file** → File stored and FileReference created
2. **User sends message** with file_references
3. **AgentExecutionService** extracts content from files
4. **Augment prompt** with file content:
   ```
   System: You are a helpful assistant.
   
   Attached Files:
   - document.pdf: [extracted text]
   - image.png: [OCR text]
   
   User: Summarize the document
   ```
5. **Agent processes** with full context

## Agent Tools

Built-in tools automatically added to all agents:

### dateTimeTools

```python
from tools.ai.dateTimeTools import get_current_date

@tool
def get_current_date() -> str:
    """Get the current date and time in ISO 8601 format."""
    return datetime.now().isoformat()
```

### fileTools

```python
from tools.ai.fileTools import fetch_file_in_base64

@tool
def fetch_file_in_base64(url: str) -> str:
    """Download a file from URL and return as base64-encoded string."""
    response = requests.get(url)
    return base64.b64encode(response.content).decode()
```

### scrapTools

Web scraping utilities:

```python
from tools.scrapTools import scrape_url

@tool
def scrape_url(url: str) -> str:
    """Scrape text content from a URL."""
    # Implementation
    return extracted_text
```

### PDFTools

PDF processing utilities:

```python
from tools.PDFTools import (
    extract_text_from_pdf,
    convert_pdf_to_images,
    check_pdf_has_text
)
```

### transcriptionTools

Audio transcription via OpenAI Whisper:

```python
from tools.transcriptionTools import transcribe_audio

@tool
def transcribe_audio(audio_path: str) -> str:
    """Transcribe audio file to text using Whisper."""
    # Implementation
    return transcription
```

### ocrAgentTools

OCR utilities for vision models:

```python
from tools.ocrAgentTools import (
    extract_text_from_image,
    format_data_with_text_llm,
    format_data_from_vision,
    get_data_from_extracted_text
)
```

## Execution Flow

### Internal API Execution

```
POST /internal/agents/{agent_id}/chat
    ↓
AgentExecutionService.execute_agent_chat_with_file_refs()
    ↓
Process file attachments
    ↓
Perform RAG retrieval (if silo linked)
    ↓
create_agent(agent, session_id, user_context)
    ↓
executor.astream_events({"messages": [...]})
    ↓
Stream SSE events to client
    ↓
Persist conversation history
```

### Public API Execution

```
POST /public/v1/chat
    ↓
API Key Authentication
    ↓
AgentExecutionService.execute_agent_chat_with_file_refs()
    ↓
[Same as internal API]
```

### Streaming Response

Responses are streamed via **Server-Sent Events (SSE)**:

```
data: {"type": "token", "content": "Hello"}
data: {"type": "token", "content": " "}
data: {"type": "token", "content": "there"}
data: {"type": "tool_call", "tool": "knowledge_base", "args": {...}}
data: {"type": "tool_result", "result": "..."}
data: {"type": "done"}
```

**Frontend consumption**:

```javascript
const eventSource = new EventSource('/internal/agents/1/chat');
eventSource.onmessage = (event) => {
  const data = JSON.parse(event.data);
  if (data.type === 'token') {
    appendToChat(data.content);
  }
};
```

## Marketplace Quota Enforcement

When a user sends a message to a **marketplace agent** via the internal API, the platform checks and enforces a monthly call quota before invoking the agent.

### How It Works

1. The chat route (`POST /internal/marketplace/conversations/{id}/chat`) calls `MarketplaceQuotaService.check_quota(user_id, db)` before executing the agent.
2. The service reads `marketplace_call_quota` from the `system_settings` table.
3. If the quota is `0`, calls are **unlimited** for all users.
4. Users with the `omniadmin` role are **always exempt** regardless of the quota setting.
5. If the user's `call_count` for the current month meets or exceeds the quota, a **HTTP 429** response is returned.
6. On a successful call, `MarketplaceQuotaService.increment_usage(user_id, db)` upserts a row in `marketplace_usage` for the current (year, month).

### HTTP 429 Response

When the quota is exceeded, the endpoint returns:

```json
{
  "detail": "Marketplace call quota exceeded"
}
```

### MarketplaceQuotaService

| Method | Description |
|--------|-------------|
| `check_quota(user_id, db)` | Raises `HTTP 429` if quota is exceeded; no-op for omniadmins or when quota is 0 |
| `increment_usage(user_id, db)` | Upserts the current-month row in `marketplace_usage` |
| `reset_usage(user_id, db)` | Resets `call_count` to 0 for the current month (OMNIADMIN only) |

### Frontend Behaviour

- **Marketplace chat**: Displays a usage badge (e.g. "12 / 50 calls") and an alert banner when the quota is reached. The send button is disabled once the quota is exhausted.
- **User profile page**: Shows a "Marketplace Call Usage (Current Month)" section with current count and quota.
- **Admin user list**: OMNIADMIN users see a "Reset Quota" action per user that calls the reset endpoint.

## Best Practices

1. **System prompts**: Be specific about agent role, behavior, and constraints
2. **Tool selection**: Add only relevant tools (too many tools confuse the agent)
3. **RAG retrieval**: Use RAG for factual knowledge, not for real-time data
4. **Temperature**: Lower (0-0.3) for factual tasks, higher (0.7-1.0) for creative tasks
5. **Memory management**: Configure limits based on LLM context window
6. **File size limits**: Set reasonable limits for file uploads (see [File Processing](../reference/file-processing.md))
7. **Error messages**: Return clear error messages from tools for agent recovery
8. **LangSmith tracing**: Enable for debugging agent behavior and tool usage

## See Also

- [LLM Integration](llm-integration.md) — AI service configuration
- [RAG & Vector Stores](rag-vector-stores.md) — Silo and retrieval
- [MCP Integration](mcp-integration.md) — MCP servers and tools
- [Middleware behaviour and test checklist](../testing/middleware.md) — Middleware types, tool permissions tests
- [Human approval](../guides/human-approval.md) — HITL and its interaction with tool permissions
- [App Chat](app-chat.md) — Hidden internal agent (`Agent.kind = 'internal_chat'`) and per-turn configuration
- [Backend Architecture](../architecture/backend.md) — Agent execution service
- [Database Schema](../architecture/database.md) — Agent model
- [File Processing](../reference/file-processing.md) — File handling details
