# App Export and Import

> Part of [Mattin AI Documentation](../README.md)

## Overview

Mattin AI supports exporting a complete app configuration to a JSON file and importing it into a new app. The export includes app configuration and component definitions but excludes heavy data and secrets.

This guide documents the internal API endpoints and the export file contents used by the export/import workflow.

## Export

**Endpoint**: `POST /internal/apps/{app_id}/export`

**Auth**: session cookie (internal API)

**Min role**: viewer

**Response**: JSON matching the `AppExportFileSchema` structure.

**Export includes**:

- AI services (API keys removed)
- Embedding services (API keys removed)
- Output parsers
- MCP configs (secrets removed)
- Silos
- Repositories (structure only)
- Domains (structure and URLs only)
- Agents (configuration only, no conversations)
- App metadata (name, rate limit, LangSmith enabled)

**Export excludes**:

- User accounts and permissions
- Conversation history
- Vector data
- Files and attachments
- Usage statistics

**Example**:

```http
POST /internal/apps/42/export
Cookie: session=...
```

```json
{
  "metadata": {
    "export_version": "1.0.0",
    "export_date": "2026-03-03T12:00:00Z",
    "exported_by": "user@example.com",
    "source_app_id": 42
  },
  "app": {
    "name": "My Workspace",
    "agent_rate_limit": 0,
    "enable_langsmith": false
  },
  "ai_services": [
    {
      "name": "GPT-4 Service",
      "api_key": null,
      "provider": "openai",
      "model_name": "gpt-4-turbo",
      "endpoint": null,
      "description": "GPT-4",
      "api_version": null
    }
  ],
  "embedding_services": [],
  "output_parsers": [],
  "mcp_configs": [],
  "silos": [],
  "repositories": [],
  "domains": [],
  "agents": []
}
```

## Preview Import

**Endpoint**: `POST /internal/apps/preview-import`

**Auth**: session cookie (internal API)

**Min role**: user

**Request**: multipart form data with a single `file` field containing the export JSON.

**Response**: `AppImportPreviewSchema` with component inventory, dependencies, and warnings.

**Example**:

```http
POST /internal/apps/preview-import
Cookie: session=...
Content-Type: multipart/form-data

file=@app-export.json
```

## Import

**Endpoint**: `POST /internal/apps/import`

**Auth**: session cookie (internal API)

**Min role**: user

**Request**: multipart form data with a `file` field and optional parameters.

**Query parameters**:

| Parameter | Type | Default | Description |
| --- | --- | --- | --- |
| `conflict_mode` | string | `fail` | How to handle name conflicts: `fail`, `rename`, `override` |
| `new_name` | string | null | Custom app name to use with rename mode |

**Form fields**:

| Field | Type | Description |
| --- | --- | --- |
| `file` | file | Export JSON file (required) |
| `component_selection_json` | string | JSON mapping of component types to a list of names to import |
| `api_keys_json` | string | JSON mapping of AI/embedding service names to API keys |

**Important behavior**:

- Import always creates a new app from the export metadata.
- If `conflict_mode=fail` and an app with the same name exists, the API returns `409`.
- `component_selection_json` is optional; if omitted, all components are imported.

**Component selection keys**:

- `ai_service`
- `embedding_service`
- `output_parser`
- `mcp_config`
- `silo`
- `repository`
- `domain`
- `agent`

**Example**:

```http
POST /internal/apps/import?conflict_mode=rename&new_name=Imported%20Workspace
Cookie: session=...
Content-Type: multipart/form-data

file=@app-export.json
component_selection_json={"ai_service":["GPT-4 Service"],"agent":["Support Bot"]}
api_keys_json={"GPT-4 Service":"sk-..."}
```

If some components cannot be imported, the new app and everything that could be imported are kept. Agents that fail are listed in `summary.total_warnings`, and `success` can still be `true`. Other failures are listed in `summary.total_errors`, with `success: false`. Read both lists, then open the app and fix the problems instead of importing the file again.

## Agent export and import

Agents can be exported and imported one by one (agent list in the web interface, or the [Internal API](../api/internal-api.md#agents)), and are part of a full app export.

### Silos in the file

| Field | Content |
|-------|---------|
| `agent.silo_names` | Names of the silos, in order |
| `agent.silo_can_get_files` | "Get files from the repository" of each one, in the same order |
| `agent.silo_can_save_files` | "Save files to the repository" of each one, in the same order. Never applied on import |
| `agent.silo_name` | First silo only, for older versions |
| `agent.has_fixed_filters` | The agent had fixed filters |
| `silos` (agent file) | Bundled silos: `name`, `silo`, `embedding_service`, `output_parser` |
| `silo`, `silo_embedding_service`, `silo_output_parser` (agent file) | The first bundled silo, for older versions |
| `warnings` | What the export left out |

The export version is still `1.0.0`, and files made before this change import with their one silo.

### How silos are imported

Each silo of the file is handled on its own: the silo you chose, else the bundled one (created in the app), else the silo with the same name. A silo that cannot be found or created is reported as a warning and the others are still attached. In the import wizard you can choose a silo of the app for each one that is missing.

- **Get files**: taken from the file. If the file does not say, a new attachment has it on and an override keeps the current value.
- **Save files**: always **off** after an import, also in a full app import and on override. The import warns for each silo where the file had it on or where it turns it off. To allow it again, turn it on in the agent form, after reading [the risks](chat-bot/kb-agents.md#saving-files-to-a-repository).
- **Repository imports** also turn "save files" off on agents of a silo whose repository changes, and warn about it.
- **OCR agents** are imported without silos.
- **Agents used as tools**: the file has only the names of their silos. On import they get the silos of the app with the same names, if there are any. Check them, because their fixed filters are not in the file.
- **Override** replaces the agent's silos.

### Fixed filters, search settings and chat filters are not exported

> **An imported agent has no access filter.** If the original agent had fixed filters, set them again before using it. The export and the import warn you about this.

An override import keeps the fixed filters the agent already has. If they cannot be applied to every silo of the file, **no silo is attached** and the import says which silo and field do not fit. Overriding also links new copies of the agent's tool agents, which have none of the fixed filters of the ones they replace; read the warnings.

## Security and Data Handling Notes

- Export files use **name-based references** instead of database IDs.
- All API keys are removed from exports. Supply them on import using `api_keys_json`.
- MCP configs are sanitized to remove auth tokens.
- Vectors, file contents, and conversations are not exported.
- AI and embedding services carry their `end_of_service_at` and `deprecation_notice` through export and import (see [Service End of Service](chat-bot/kb-ai-services.md#service-end-of-service)). Sandbox service export/import is not implemented yet (the endpoints return `501`), so sandbox lifecycle fields are not carried.

## Demo App

A curated demo workspace JSON is available at `scripts/demo-app.json`. It can be imported to instantly set up a fully configured demo workspace showcasing all major platform features.

### What's included

| Entity Type | Count | Highlights |
|-------------|-------|------------|
| AI Services | 2 | OpenAI, Ollama (local) |
| Embedding Services | 2 | OpenAI, Ollama (local) |
| Output Parsers | 2 | Structured Summary, Q&A with Confidence |
| MCP Configs | 1 | AWS Docs Search (placeholder) |
| Silos | 1 | PGVector-backed knowledge base |
| Repositories | 1 | File-based document store (empty — upload files after import) |
| Domains | 1 | Web scraping source (placeholder URL) |
| Agents | 6 | RAG KB, conversational (memory), structured output, tool sub-agent, MCP integration, OCR (dual-LLM) |

### Import the demo

Use the import endpoint or the UI import dialog:

```http
POST /internal/apps/import?conflict_mode=rename
Cookie: session=...
Content-Type: multipart/form-data

file=@scripts/demo-app.json
api_keys_json={"Demo OpenAI GPT-5.4":"sk-..."}
```

Or from the frontend: **Apps → Import App → select `demo-app.json` → provide API keys → Import**.

### Post-import manual steps

Some features are not supported by the import schema and must be configured manually after import:

| Feature | Action |
|---------|--------|
| **Skills** | Create skills via the UI and link them to agents |
| **`is_tool` flag** | Edit the "Demo Intent Classifier (Tool)" agent and enable `is_tool` |
| **MCP Server** | Create an MCP server and attach the desired agents |
| **API keys** | Supply real provider API keys (via `api_keys_json` during import or edit each service after import) |

## See Also

- [Internal API](../api/internal-api.md)
