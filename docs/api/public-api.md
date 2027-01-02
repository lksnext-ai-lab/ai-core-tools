# Public API

> Part of [Mattin AI Documentation](../README.md)

## Overview

The **Public API** (`/public/v1/*`) provides **external programmatic access** to Mattin AI features. It enables third-party applications to execute agents, manage resources, and perform operations via HTTP requests.

**Base URL**: `http://localhost:8000/public/v1` (dev) or `https://your-domain.com/public/v1` (production)

**Authentication**: API key in header

**Rate Limiting**: Configurable per API key

**OpenAPI Docs**: `http://localhost:8000/docs/public`

## Authentication

### API Key Header

All Public API requests must include an API key in the `X-API-Key` header:

```http
GET /public/v1/agents
X-API-Key: mattin_...
```

### Key Generation

API keys are generated via the Internal API by app owners:

```http
POST /internal/api_keys?app_id=1
Cookie: session=...

{
  "name": "Production API Key",
  "rate_limit": 100
}

Response:
{
  "key": "mattin_ABC123XYZ...",  // Only shown once!
  "key_id": 5,
  "name": "Production API Key"
}
```

**Important**: Save the API key immediately — it's only displayed once during creation.

### Validation

API keys are validated on each request:

```python
from .auth import get_api_key_auth

@router.get("/")
async def list_agents(
    api_key: str = Depends(get_api_key_auth),
    db: Session = Depends(get_db)
):
    # api_key is validated and rate limit checked
    ...
```

**Validation checks**:
1. Key exists in database
2. Key is not revoked (`status = 'active'`)
3. Rate limit not exceeded

## Rate Limiting

### Configuration

Rate limits are set per API key:

```json
{
  "rate_limit": 100  // Requests per minute
}
```

**Default**: 0 (unlimited)

### Headers

Rate limit info included in response headers:

```http
X-RateLimit-Limit: 100
X-RateLimit-Remaining: 95
X-RateLimit-Reset: 1640000000
```

### Exceeded Response

```http
HTTP/1.1 429 Too Many Requests
Content-Type: application/json

{
  "detail": "Rate limit exceeded. Try again in 60 seconds."
}
```

## Endpoints

### Agents

**Base**: `/public/v1/app/{app_id}/agents`

| Method | Endpoint | Purpose |
|--------|----------|---------|
| GET | `/` | List agents in app |
| GET | `/{agent_id}` | Get agent details |
| POST | `/` | Create an agent (`201`) |
| POST | `/ocr` | Create an OCR agent (`201`) |
| PUT | `/{agent_id}` | Update an agent |
| PUT | `/ocr/{agent_id}` | Update an OCR agent |
| DELETE | `/{agent_id}` | Delete an agent (`204`) |
| GET | `/{agent_id}/chat-filters/{field_name}` | Values of one chat filter |

**Example: List Agents**

```http
GET /public/v1/app/1/agents/
X-API-Key: mattin_...

Response:
{
  "agents": [
    {
      "agent_id": 10,
      "name": "Customer Support Bot",
      "type": "agent",
      "is_tool": false,
      "request_count": 3,
      "silo_ids": [2, 5]
    }
  ]
}
```

#### Silos of an agent (`silo_ids`)

An agent can have several silos. `silo_ids` is the ordered list, in responses and in requests. It replaces `silo_id`: see the [migration note](../../CHANGELOG.md#agents-can-have-several-silos-silo_id-is-now-silo_ids).

```http
PUT /public/v1/app/1/agents/10
X-API-Key: mattin_...
Content-Type: application/json

{
  "name": "Customer Support Bot",
  "system_prompt": "You are a helpful support agent.",
  "service_id": 1,
  "silo_ids": [2, 5]
}

Response:
{
  "agent": {
    "agent_id": 10,
    "name": "Customer Support Bot",
    "service_id": 1,
    "silo_ids": [2, 5],
    "rag_max_retrieval_calls": 4,
    "rag_fixed_filters": null
  }
}
```

The response is shortened. In requests:

- `silo_ids` omitted keeps the silos; `[]` detaches all; `null` or a repeated id is `422`.
- `silo_id` is rejected with `422`, whatever its value.
- Each silo must belong to the App (`400` otherwise). OCR agents have no silos.
- `rag_fixed_filters` must apply to every attached silo. Otherwise the request is `400` and `detail` names the silo and the field, and nothing changes.
- Each silo has a "get files" setting, which lets the agent read whole files of the silo's repository. It is not part of the public API and responses do not show it. A newly attached silo has it **on**; updates keep it while the silo stays attached, and detaching a silo and attaching it again turns it back on. Fixed filters do not limit which files can be read: to restrict that, turn the setting off in the agent form.

**A `PUT` is not a partial update** for most fields: `name` is required, and `description`, `system_prompt`, `service_id`, `output_parser_id`, `temperature`, `is_tool` and `has_memory` are reset when omitted. Settings that only the web interface has (code interpreter, sandbox service, server tools) are cleared too. `silo_ids`, `prompt_template`, the `rag_*` fields and the memory limits are kept.

### Chat

**Base**: `/public/v1/chat`

The primary endpoint for agent execution.

#### POST /{agent_id}/call

Execute agent chat with message and optional file attachments.

If the agent has a human-approval middleware, the response can be `status: "requires_approval"`
with a `pending_approval` to answer via `/approvals/{approval_id}/decisions` — see
[Human approval in the public API](../guides/human-approval.md).

**Request**:

```http
POST /public/v1/chat/10/call?app_id=1
X-API-Key: mattin_...
Content-Type: multipart/form-data

message=How do I reset my password?
files=@screenshot.png
conversation_id=null
search_params={"retrieval_count": 5}
```

**Parameters**:

| Parameter | Type | Required | Description |
|-----------|------|----------|-------------|
| `message` | string | Yes | User message |
| `files` | file[] | No | File attachments (images, PDFs, text) |
| `file_references` | JSON | No | Array of existing file IDs to include |
| `search_params` | JSON | No | RAG search parameters |
| `conversation_id` | int | No | Continue existing conversation |

**Response**: `/call` returns one JSON body (see [Response fields](#response-fields)); the streaming variant `/call/stream` returns Server-Sent Events, for example:

```
data: {"type":"token","data":{"content":"To"}}
data: {"type":"token","data":{"content":" reset"}}
data: {"type":"token","data":{"content":" your"}}
...
data: {"type":"done","data":{"response":"To reset your password, ...","conversation_id":42,"files":[],"status":"completed"}}
```

Every event is `{"type": ..., "data": {...}}`. The `done` data carries `response`, `conversation_id`, `files` and `status` (`completed` or `requires_approval`), plus `outputs_skipped` when output files were skipped and `files_pending` when a paused turn's files are not ready yet (see [Response fields](#response-fields)).

#### Response fields

`POST /{agent_id}/call` (`AgentResponseSchema`):

| Field | Type | Description |
|-------|------|-------------|
| `status` | string | `completed` or `requires_approval` |
| `response` | string or object | The answer (an object when the agent has an output parser) |
| `conversation_id` | int or null | Conversation of the turn |
| `usage` | object or null | Turn metadata: `agent_name`, `agent_type`, `files_processed`, `has_memory` and, only when set, `outputs_skipped` and `files_pending` |
| `pending_approval` | object or null | Present when `status` is `requires_approval` |

`usage.outputs_skipped` (integer) is the number of files the agent's code interpreter produced that could not be delivered, because of the output limits (20 files, 50 MB per file, 100 MB in total, a 20 s time budget; see [Environment Variables](../reference/environment-variables.md#sandbox-providers)) or an error while pulling them. It is omitted when no file was skipped. The answer text is never changed. On `/call/stream` the same count is sent as `outputs_skipped` in the data of the `done` event, again only when greater than 0.

A turn that pauses for approval (`status: "requires_approval"`) delivers the files produced so far and reports `outputs_skipped` the same way. If the delivery takes more than a few seconds the paused response is returned without waiting: `usage.files_pending` (`files_pending` in the `done` data) is `true`, the files are added to the conversation shortly after, and the skipped count is not known at that point. Both keys are omitted otherwise.

**Files of a paused turn**: on `/call/stream` (and `/decisions/stream`) they are listed in `done.files`. The `/call` and `/decisions` JSON bodies have no files field; list the conversation's files with `GET /public/v1/app/{app_id}/files/{agent_id}/attached-files?conversation_id=...`.

**File handling**:
- New files uploaded with request are automatically persisted
- If `file_references` not provided, ALL attached files included
- If `file_references` provided, only those specific files included

**Supported file types**:
- PDF (.pdf): Text extracted automatically
- Text (.txt, .md, .json, .csv): Content read directly
- Images (.png, .jpg): OCR via vision models
- Audio (.mp3, .wav): Transcription via Whisper

**Memory behavior**:
- **WITH memory**: If no `conversation_id`, new conversation auto-created and ID returned
- **WITHOUT memory**: Each call is independent (no persistence)

**Example with curl**:

```bash
curl -X POST "http://localhost:8000/public/v1/chat/10/call?app_id=1" \
  -H "X-API-Key: mattin_..." \
  -F "message=How do I reset my password?" \
  -F "files=@screenshot.png"
```

**Example response parsing (JavaScript)**:

```javascript
const response = await fetch('/public/v1/chat/10/call/stream?app_id=1', {
  method: 'POST',
  headers: {
    'X-API-Key': 'mattin_...'
  },
  body: formData
});

const reader = response.body.getReader();
const decoder = new TextDecoder();

while (true) {
  const { done, value } = await reader.read();
  if (done) break;
  
  const text = decoder.decode(value);
  const lines = text.split('\n');
  
  for (const line of lines) {
    if (line.startsWith('data: ')) {
      const data = JSON.parse(line.slice(6));
      if (data.type === 'token') {
        console.log(data.data.content);
      }
    }
  }
}
```

### Files

**Base**: `/public/v1/files`

| Method | Endpoint | Purpose |
|--------|----------|---------|
| POST | `/{agent_id}/attach-file` | Pre-attach file to agent |

#### POST /{agent_id}/attach-file

Pre-attach a file to an agent for later use in conversations.

**Request**:

```http
POST /public/v1/files/10/attach-file?app_id=1
X-API-Key: mattin_...
Content-Type: multipart/form-data

file=@document.pdf
conversation_id=null
```

**Response**:

```json
{
  "file_id": "abc123",
  "filename": "document.pdf",
  "file_size": 1024000
}
```

Use the returned `file_id` in subsequent `/chat` calls via `file_references` parameter.

### Repositories

**Base**: `/public/v1/app/{app_id}/repositories`

| Method | Endpoint | Purpose |
|--------|----------|---------|
| GET | `/` | List repositories |
| POST | `/` | Create repository |
| GET / PUT / DELETE | `/{repo_id}` | Get, update or delete a repository |
| POST | `/{repo_id}/docs/find` | Find indexed chunks |
| GET / POST | `/{repo_id}/media` | List or upload video and audio |
| POST | `/{repo_id}/media/youtube` | Add a YouTube video |
| GET / DELETE | `/{repo_id}/media/{media_id}` | Media status, or delete |
| POST | `/{repo_id}/media/{media_id}/move` | Move media (form `new_folder_id`) |

**Example: List Repositories**

```http
GET /public/v1/app/1/repositories/
X-API-Key: mattin_...

Response:
{
  "repositories": [
    {
      "repository_id": 5,
      "name": "Documentation",
      "app_id": 1,
      "type": null,
      "status": "active",
      "create_date": "..."
    }
  ]
}
```

### Silos

**Base**: `/public/v1/app/{app_id}/silos`

| Method | Endpoint | Purpose |
|--------|----------|---------|
| GET | `/` | List silos (vector stores) |
| GET | `/{silo_id}` | Get silo details |

### Resources

**Base**: `/public/v1/app/{app_id}/resources`

| Method | Endpoint | Purpose |
|--------|----------|---------|
| GET | `/{repo_id}` | List documents of a repository |
| POST | `/{repo_id}` | Upload documents (`files`, optional `folder_id`), answers `201` |
| DELETE | `/{repo_id}/{resource_id}` | Delete a document |
| GET | `/{repo_id}/{resource_id}/download` | Download a document |

**Uploading does not replace files.** A name already used in the folder is stored as `name-2.ext`, `name-3.ext`, and so on. Read the stored name from `created_resources[].uri`; `original_filename` is the name you sent. To replace a document, delete the old one first, then upload.

```bash
curl -X DELETE "http://localhost:8000/public/v1/app/1/resources/5/42" \
  -H "X-API-Key: mattin_..."

curl -X POST "http://localhost:8000/public/v1/app/1/resources/5" \
  -H "X-API-Key: mattin_..." \
  -F "files=@report.pdf"
```

```json
{
  "message": "Successfully uploaded 1 files to repository 5",
  "created_resources": [
    { "resource_id": 43, "uri": "report.pdf", "original_filename": "report.pdf", "repository_id": 5, "content_type": ".pdf", "status": "indexed", "error_message": null, "create_date": "...", "size": null }
  ],
  "failed_files": [],
  "indexing_failures": []
}
```

Accepted types: `.pdf`, `.docx`, `.txt`, `.md`. Check `failed_files`: the request succeeds even if some files were rejected.

**Document `status`**: `indexed`, `error` (see `error_message`), `not_indexed`, or `null` for old documents. A file an agent has just saved is `error` with the message "Indexing has not finished..." until it is indexed: that is not a failure. `not_indexed` is a file [saved by an agent](../ai/agent-system.md#saving-files-to-a-repository-save_file_to_repository) whose type is never indexed: any extension outside the list above, except the refused ones. It has no `error_message` and cannot be searched. The public API cannot turn the agent's "save files" setting on, and ignores it if sent.

**Downloads** always answer `Content-Type: application/octet-stream`, `Content-Disposition: attachment` and `X-Content-Type-Options: nosniff`. Take the file type from the file name.

#### Errors on repository files

| Status | When | What to do |
|--------|------|------------|
| `409` | Repository busy: document upload and delete; media move, delete and YouTube add; repository deletion | Retry after a few seconds |
| `409` | A video or audio item is still being processed (media move) | Retry when it has finished, or delete the item |
| `409` | Media move out of a folder that is being deleted | Retry when the deletion has ended |
| `500` | A document, media item or repository could not be deleted, for example because the vector store is down | Repeat the deletion later |
| `503` | No free slot: document upload; document, repository media and silo media deletion | Wait the `Retry-After` seconds and retry |

A media file upload reports a busy repository in `failed_files` instead of answering `409`. Deleting or resetting a conversation can also answer `409` "repository busy". After a `409` or `500` on a deletion, an item can still be listed but no longer be searchable: repeat the deletion. Slot limits: see [Environment Variables](../reference/environment-variables.md).

Media sent straight to a silo is deleted with `DELETE /public/v1/app/{app_id}/silos/{silo_id}/media/{media_id}`. It answers `500` and keeps the item if its content cannot be removed, and `503` when no slot is free.

### OCR

**Base**: `/public/v1/ocr`

| Method | Endpoint | Purpose |
|--------|----------|---------|
| POST | `/extract` | Extract text from image |

**Example: OCR Request**

```http
POST /public/v1/ocr/extract?app_id=1
X-API-Key: mattin_...
Content-Type: multipart/form-data

file=@receipt.jpg

Response:
{
  "text": "Receipt\nTotal: $45.99\n..."
}
```

### Authentication Validation

**Base**: `/public/v1/auth`

| Method | Endpoint | Purpose |
|--------|----------|---------|
| GET | `/validate` | Validate API key |

**Example**:

```http
GET /public/v1/auth/validate?app_id=1
X-API-Key: mattin_...

Response:
{
  "valid": true,
  "app_id": 1,
  "key_id": 5,
  "rate_limit": 100
}
```

## API Examples

### Python Example

```python
import requests

API_KEY = "mattin_..."
BASE_URL = "http://localhost:8000/public/v1"
APP_ID = 1

def chat_with_agent(agent_id, message, files=None):
    """Send a message to an agent and stream the response."""
    url = f"{BASE_URL}/chat/{agent_id}/call"
    headers = {"X-API-Key": API_KEY}
    data = {"message": message}
    files_data = {"files": open(files, "rb")} if files else None
    
    params = {"app_id": APP_ID}
    
    with requests.post(url, headers=headers, data=data, files=files_data, 
                       params=params, stream=True) as response:
        response.raise_for_status()
        for line in response.iter_lines():
            if line.startswith(b'data: '):
                data = json.loads(line[6:])
                if data['type'] == 'token':
                    print(data['content'], end='', flush=True)

# Usage
chat_with_agent(10, "How do I reset my password?")
```

### Node.js Example

```javascript
const fetch = require('node-fetch');
const FormData = require('form-data');
const fs = require('fs');

const API_KEY = 'mattin_...';
const BASE_URL = 'http://localhost:8000/public/v1';
const APP_ID = 1;

async function chatWithAgent(agentId, message, filePath = null) {
  const formData = new FormData();
  formData.append('message', message);
  
  if (filePath) {
    formData.append('files', fs.createReadStream(filePath));
  }
  
  const response = await fetch(
    `${BASE_URL}/chat/${agentId}/call?app_id=${APP_ID}`,
    {
      method: 'POST',
      headers: {
        'X-API-Key': API_KEY,
        ...formData.getHeaders()
      },
      body: formData
    }
  );
  
  const reader = response.body;
  reader.on('data', (chunk) => {
    const lines = chunk.toString().split('\n');
    for (const line of lines) {
      if (line.startsWith('data: ')) {
        const data = JSON.parse(line.slice(6));
        if (data.type === 'token') {
          process.stdout.write(data.content);
        }
      }
    }
  });
}

// Usage
chatWithAgent(10, 'How do I reset my password?');
```

### cURL Example

```bash
# Simple chat
curl -X POST "http://localhost:8000/public/v1/chat/10/call?app_id=1" \
  -H "X-API-Key: mattin_..." \
  -F "message=Hello, how can you help me?"

# Chat with file attachment
curl -X POST "http://localhost:8000/public/v1/chat/10/call?app_id=1" \
  -H "X-API-Key: mattin_..." \
  -F "message=Summarize this document" \
  -F "files=@document.pdf"

# Continue conversation
curl -X POST "http://localhost:8000/public/v1/chat/10/call?app_id=1" \
  -H "X-API-Key: mattin_..." \
  -F "message=Can you elaborate?" \
  -F "conversation_id=42"

# List agents
curl -X GET "http://localhost:8000/public/v1/agents?app_id=1" \
  -H "X-API-Key: mattin_..."
```

## A2A (Agent2Agent protocol)

External agent executions are limited independently per agent within each App by `App.agent_rate_limit` (requests per minute; `0` means unlimited). The limit applies to chat, OCR, OpenAI-compatible, approval resumptions, marketplace, and A2A executions; non-execution API operations and Playground use do not consume this budget.

Agents can also be opted into the **A2A** (Agent2Agent) protocol, a separate JSON-RPC surface at `/a2a/v1/apps/{app_slug}/agents/{agent_id}` that lets external A2A-compliant clients and agent frameworks call Mattin agents as peers. It reuses the same app API keys and per-agent `agent_rate_limit`/origin controls described above, but is opt-in per agent (disabled by default) and uses its own task lifecycle (send/stream/get/list/cancel/subscribe) instead of the `/chat` endpoint.

See [A2A Integration](../ai/a2a-integration.md) for the full reference: URLs, visibility modes, auth semantics, supported methods, input/output handling, rate limits, env vars, and the deployment runbook.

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
| 400 | Bad Request (validation error) |
| 401 | Unauthorized (invalid API key) |
| 403 | Forbidden (revoked API key) |
| 404 | Not Found |
| 409 | Conflict: a service the request needs is past its end of service (`error_code: "SERVICE_RETIRED"`), or a resource is busy (see [Errors on repository files](#errors-on-repository-files)) |
| 429 | Too Many Requests (rate limit exceeded) |
| 500 | Internal Server Error |
| 503 | Busy, retry after `Retry-After` seconds |

**Retired services**: chat and silo endpoints (including indexing and search) return `409` with `{"detail": "<service name, retirement date and deprecation notice>", "error_code": "SERVICE_RETIRED"}` when the agent's LLM, or the silo's embedding, transcription or video service, is retired. Streaming responses send an SSE `error` event with `code: "service_retired"`. The OpenAI-compatible endpoint returns `409`, or an error chunk when streaming. Retired services are not retried, so fix it by selecting another service. Public silo responses do not include `lifecycle_warnings` (internal API only). See [Service End of Service](../guides/chat-bot/kb-ai-services.md#service-end-of-service).

**Example error responses**:

```json
// Invalid API key
{
  "detail": "Invalid API key"
}

// Rate limit exceeded
{
  "detail": "Rate limit exceeded. Try again in 60 seconds."
}

// Agent not found
{
  "detail": "Agent not found"
}
```

## Best Practices

1. **Store API keys securely**: Never commit keys to version control
2. **Use environment variables**: Store keys in `.env` files
3. **Handle rate limits**: Implement exponential backoff on 429 responses
4. **Stream responses**: Use streaming for real-time chat experiences
5. **Validate responses**: Check for errors before processing SSE data
6. **Set timeouts**: Configure appropriate timeouts for long-running agent calls
7. **Log errors**: Track API errors for debugging and monitoring

## Security Considerations

1. **HTTPS in production**: Always use HTTPS for API calls in production
2. **Key rotation**: Rotate API keys periodically
3. **Revoke compromised keys**: Immediately revoke keys if compromised
4. **Rate limiting**: Set appropriate rate limits to prevent abuse
5. **Input validation**: Sanitize user input before sending to agents
6. **File size limits**: Enforce file upload size limits (see app settings)

## See Also

- [Internal API](internal-api.md) — Frontend-backend API
- [A2A Integration](../ai/a2a-integration.md) — Agent2Agent protocol JSON-RPC surface
- [Backend Architecture](../architecture/backend.md) — Router implementation
- [Agent System](../ai/agent-system.md) — Agent execution details
- [Authentication Guide](../guides/authentication.md) — API key management
- [Human approval in the public API](../guides/human-approval.md) — Answering tool-approval requests
