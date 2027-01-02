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
    output_parser_id = Column(Integer, ForeignKey('OutputParser.parser_id'))
    temperature = Column(Float, default=0.7)
    request_count = Column(Integer, default=0)
```

**Key configuration fields**:

| Field | Purpose |
|-------|---------|
| `system_prompt` | Instructions and personality for the agent |
| `service_id` | LLM to use (OpenAI, Anthropic, etc.) |
| `silo_associations` | Vector stores for RAG: none, one or several, in order (`agent_silos` table; `silo_ids` in the APIs) |
| `output_parser_id` | Structured output schema (optional) |
| `temperature` | LLM sampling temperature (0.0-1.0) |
| `marketplace_visibility` | `UNPUBLISHED` / `PRIVATE` / `PUBLIC` (default `UNPUBLISHED`) |
| `enable_code_interpreter` | Enable code interpreter tool (default `false`). The App Chat does not use this flag: its code interpreter is an App-level switch, see [App Chat](app-chat.md#code-interpreter) |
| `server_tools` | JSON list of server-side built-in tool configs (default `[]`) |

**Linked resources**:
- `ai_service`: LLM configuration (OpenAI, Anthropic, etc.)
- `silo_associations`: AgentSilo (many-to-many with Silo, with `position`, `can_get_files` and `can_save_files`)
- `output_parser`: Structured output schema
- `skill_associations`: AgentSkill (many-to-many)
- `mcp_associations`: AgentMCP (many-to-many)
- `tool_associations`: AgentTool (self-referential, agents as tools)
- `marketplace_profile`: `AgentMarketplaceProfile` (1:1, optional) — marketplace catalog metadata

### Creating an Agent

Via Internal API:

```bash
POST /internal/apps/1/agents/0
Content-Type: application/json

{
  "name": "Customer Support Bot",
  "description": "Answers customer questions about products",
  "system_prompt": "You are a helpful customer support agent. Be polite and concise.",
  "service_id": 1,
  "silo_ids": [2, 5],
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
4. **Build the search tools** (one per attached silo; `search_params` apply to them)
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
Build the search tools (one per attached silo)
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

The agent gets **one search tool per attached silo** (`search_<silo name>_<silo id>`) and decides which to call. With
several silos, each tool's description also names its repository or silo. This also holds when the agent is used as a
tool of another agent.

- The search settings (number of results, search type, score threshold) and the fixed filters are set on the agent and
  apply to every silo.
- `rag_max_retrieval_calls` is **one limit per agent and turn, shared by all its silos**. Each agent used as a tool has
  its own.
- A silo the fixed filters cannot be applied to returns no documents: see
  [fixed filters](rag-vector-stores.md#fixed-filters-of-an-agent).
- Searching a silo whose embedding service is retired makes the run fail with `SERVICE_RETIRED`. The agent works normally
  while it only searches its other silos.

### Whole repository files (`get_repository_file`)

When an attached silo belongs to a **repository** and has "Get files from the repository" on (`can_get_files`, the
default), the agent also gets `get_repository_file`
(`backend/tools/repository_file_tools.py`). Search returns only chunks; this tool fetches one entire file, for
example a meeting-minutes template the agent must fill in, so users don't have to upload it every time.

- **Lookup**: the file is identified by the `ref` or `name` in the search results' metadata, its path in the
  repository, or its bare name. With several repositories the `ref` is `<repository_id>/<path>`. An ambiguous name
  returns the candidates with repository name and `ref`; an unknown one lists the available files (first 50). Only
  the repositories behind the agent's own silos with "get files" on are reachable (fixed when the tool is built),
  and paths are resolved inside each repository's folder. Files of the others are never listed or fetched.
- **Fixed filters do not apply to this tool**: they limit what is searched, not which files can be fetched. Turn
  "get files" off for a repository whose files must not be fetched in full.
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

A `not_indexed` file is copied like any other. The result says when there is no text extraction for its type.

### Saving files to a repository (`save_file_to_repository`)

The tool adds a file of the conversation to a document repository. It is **write access**: anyone who can use the
agent can then add files there. Read [the risks](../guides/chat-bot/kb-agents.md#saving-files-to-a-repository).
Code: `backend/tools/repository_save_tool.py` (what the model sees) and
`backend/services/agent_file_save_service.py` (the rules).

**When it is offered**

- At least one attached silo has "save files" on (`agent_silos.can_save_files`, default off) and belongs to a
  repository of the agent's App.
- On every channel that runs the agent, such as the playground, marketplace, public API, OpenAI-compatible API, MCP,
  A2A and scheduled tasks.
- **Not** in the App Chat, not for OCR agents, and not for an agent used as a tool by another agent.

**Arguments**: `file` and, when several repositories are available, `repository` (name or id). The description tells
the model to use the tool only when the user or the agent's instructions ask for it. The platform cannot enforce that.
The setting is checked again when the tool runs.

**What can be saved**

| Source | Notes |
|--------|-------|
| Files uploaded to the conversation | By name or file id |
| Files in `output/`, also from earlier turns | By name or `output/<name>`. Includes files brought there by other tools (URL download, remote A2A agents) |

- Paths, URLs, symlinks and files of other conversations or users are refused. A name that matches several files
  returns the candidates.
- Images generated natively by the model are written after the run, so they can be saved from the next turn.
- An upload sent with the message that opens a conversation (no `conversation_id` yet) can be saved in that turn, not
  in a later one (A2A excepted). If that turn pauses for approval, the upload is kept until the approval is answered.
- Without a conversation (agents without memory), only this turn's uploads and newly generated files can be saved. An
  unidentified caller cannot save generated files at all.
- With a remote code sandbox, the current file is fetched from it first, within the `SANDBOX_PULL_*` limits. If the
  sandbox cannot be checked, generated files are refused. If it no longer has the file (for example after a backend
  restart, or on another worker), the platform's last copy may be saved, and the result says it can be an earlier
  version.

**Refused types**: files without an extension, and the deny list in `utils/file_type_policy.py` (executables,
installers, disk images, shell and Windows scripts, macro documents, HTML, SVG, XML, JavaScript). The check uses the
extension and the type it implies, not the content. Code scripts such as `.py`, `.php` and `.rb` are **allowed**.
Archives are stored as they are and never unpacked.

**Target**: `agent-output/<agent id>-<agent name>/`. The folder is found by the agent id, so renaming the agent keeps
the folder, and it is created again if someone removes it. A used name gets a suffix. The model cannot choose the
folder.

**Results**

| Result | Meaning |
|--------|---------|
| Searchable | `.pdf`, `.docx`, `.txt` or `.md`, indexed |
| Stored, not searchable (type) | Any other type. Status `not_indexed`, no embedding or transcription call |
| Stored, not searchable yet | Indexing continues in the background |
| Stored, indexing error | Status `error`, as with uploads. Also when the embedding service is retired |
| Stored, not indexed (busy) | Too many files were being indexed. Status `error`: re-index it |

**Human approval**: a rule can target `save_file_to_repository` by name. The approval covers the arguments (the file
name), not the file's content or the destination, and the request shows no repository when only one is enabled.
Nothing is saved on rejection or expiry, or on a channel that cannot ask a person (MCP, A2A, scheduled tasks,
OpenAI-compatible API, platform chatbot).

**Limits**

- No limit on the number or size of the files saved.
- The saves of one turn run one after another. They share the upload slots (`REPOSITORY_UPLOAD_*`). At most 4 saves
  per App (and backend process) wait for a slot; the rest are refused as busy.
- A turn waits at most 60 s in total for indexing. In each backend process, at most two turns of an App index saved files at once (with the
  default `REPOSITORY_UPLOAD_MAX_CONCURRENCY_PER_APP`); a third one stores its files without indexing them.
- Files still queued for indexing when the backend restarts stay "Indexing has not finished" until re-indexed.
- Calling the same tool call again returns the first result (conversations only), unless the file changed. A retried
  turn or scheduled run can still save a second copy.
- The platform records no user on the file. Each save logs one INFO line with the agent, repository and resource ids.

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

When a service an agent needs (main LLM, OCR vision/text model, transcription, video, embedding of a silo it searches, middleware LLM, or an agent-as-tool's LLM) is past its end of service, the turn fails with `ServiceRetiredError` (HTTP `409 SERVICE_RETIRED`, SSE `error` with `code: "service_retired"`, scheduled runs failed without retry). The exception is the sandbox service: a retired one disables the code interpreter for the turn instead of failing it ([details](rfc-sandbox-providers.md#sandbox-service-end-of-service)). See [Service End of Service](../guides/chat-bot/kb-ai-services.md#service-end-of-service) for the user-facing behavior.

Known limitations:
- A tool that turns out to be retired mid-turn may leave an unanswered tool call in the agent's memory; the next turn recovers through the existing checkpoint rollback.
- Users of a published marketplace agent see the retirement message (service name and notice) of the owning App's service. This is accepted.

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

1. **Internal API**: `/internal/apps/{app_id}/repositories/{repo_id}/resources`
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
Build the search tools (one per attached silo)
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
- [App Chat](app-chat.md) — Hidden internal agent (`Agent.kind = 'internal_chat'`) and per-turn configuration
- [Backend Architecture](../architecture/backend.md) — Agent execution service
- [Database Schema](../architecture/database.md) — Agent model
- [File Processing](../reference/file-processing.md) — File handling details
