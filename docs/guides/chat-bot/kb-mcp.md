# MCP Integration

## What is MCP?

**MCP** (Model Context Protocol) is an open standard for connecting AI agents to external tools and data sources. Mattin AI supports MCP in two directions:

| Direction | Description |
|-----------|-------------|
| **MCP Client** | Your agents connect to external MCP servers and use their tools |
| **MCP Server** | Your agents are exposed as MCP tools to external clients (e.g. Claude Desktop, Cursor) |

## MCP Client — Using External Tools

You can connect your agents to any MCP-compatible tool server. This gives agents access to external capabilities such as database queries, file systems, APIs, or custom business tools.

### Adding an MCP Config to your App

1. Open your App and go to **MCP Configs**.
2. Click **New MCP Config**.
3. Enter the server connection details (URL, transport type, and any required authentication).
4. Save.

### Attaching an MCP Config to an Agent

1. Open the agent configuration.
2. Open **Advanced** and find **MCP Servers**. This list contains saved **MCP Configs** (client connections), not published MCP Servers.
3. Select one or more MCP Configs, choose a tool policy for each connection, then save the agent.

The selected tools will be available to the agent during conversations, subject to the per-link policy described below.

### Choosing tools for an agent

Each selected MCP Config has its own policy on that agent. A newly added MCP Config has no mode selected; choose one of these modes before saving the agent:

| Mode | Effect |
|------|--------|
| **All** | Register every discovered tool, including tools the server adds later. |
| **Custom** | Allow only the checked tools, identified by their server entry and original MCP tool name. Check at least one tool. Checking every tool currently listed still saves **Custom**; tools added later are not automatically included. |
| **Profiles** | Allow the deduplicated union of tools in the selected reusable profiles for this connection. Select at least one profile. |

To configure **Custom**, select that mode and load the catalog. Tools are grouped by server. Check the exact tools the agent needs, then save the agent. For **Profiles**, select one or more profiles from the list; the editor shows the combined tool references, with overlapping tools listed once. Removing the MCP Config from the agent removes its policy and profile assignments too.

The catalog uses the saved MCP Config; the agent editor does not submit connection URLs, commands, headers or credentials. An **Editor** can request a live catalog for HTTP/SSE connections. `stdio` and other transports that are not safe to start from the editor use a snapshot published by an **Administrator**; only an Administrator can refresh and publish that snapshot. Catalog results distinguish empty, failed, partial and not-yet-published states. Until an Administrator publishes a snapshot of a `stdio` connection, the editor cannot choose tools for it, so **All** is the only mode the editor can save for that link. In a partial result, tools from healthy servers remain available. A failed, empty or unpublished catalog never changes a restricted policy to **All**.

If a selected custom tool is no longer in the catalog, it remains visible under the unlisted references and stays selected until removed. It will not be registered or callable unless that exact server entry and original tool name are available again. A renamed server entry or tool is a different identity; permissions are not reassigned by a similar name.

Existing links migrated from before tool policies default to **All** for compatibility. Every link must grant at least one tool: the editor does not save an agent while a linked MCP Config has no mode, a **Custom** selection without tools, or **Profiles** without a profile, and the API rejects a newly added link without a policy (`400`). If an agent does not need tools from an MCP Config, remove the MCP Config from the agent. When an older client updates an agent without sending policy fields, policies on retained links are preserved.

The former **None** mode has been removed. When upgrading, migration `mcptp003` deletes links that granted no tools (**None**, an empty **Custom** selection or **Profiles** without profiles) and profiles without tools, together with their assignments; affected agents lose that MCP Config and must be re-linked with an explicit mode if needed.

**Profiles are managed on the MCP Config.** An **Administrator** creates, edits, or deletes profiles and edits the MCP connection. An **Editor** can list and assign profiles while editing an agent in **Advanced → MCP Servers**. An Editor cannot change the saved connection or manage profile definitions.

A profile stores at least one exact reference by server entry key and original MCP tool name; **Save** stays disabled until a tool is selected. When a profile is saved, every tool it lists must appear in the connection's current catalog, either a complete live listing of that server or the snapshot published by an Administrator; otherwise the save is rejected. Profile edits are picked up by future executions of every agent assigned to that profile; an execution already in progress keeps its resolved tool set. The profile detail API includes a usage count for agent assignments. Before saving changes to an existing profile, the editor shows how many agents it affects and asks for confirmation. Deletion is rejected while any agent is assigned to it; remove those assignments first.

Profiles are an editor convenience for reusing selections, not an administrative cap. They do not limit **All** mode: an agent can still be set to **All** and receive all discovered tools, including tools added later.

> Tool filtering limits which MCP tools the agent can see and invoke. It does not isolate credentials configured on the shared MCP Config, restrict what an authorized tool does internally, or remove prompt-injection risks in tool results and other content. Only link trusted MCP connections and authorize tools whose actions are appropriate.

The selected tools are filtered before registration with the agent and checked again immediately before an MCP call. This applies to normal agents and agents used as tools.

## MCP Server — Exposing Your Agents

You can expose one or more of your agents as MCP tools, allowing external AI clients (Claude Desktop, Cursor, custom apps) to call them.

### Creating an MCP Server

1. Open your App and go to **MCP Servers**.
2. Click **New MCP Server**.
3. Give it a name.
4. Select the **agents** you want to expose as tools.
5. Save.

The platform will provide a connection URL and an API key for external clients to connect to this MCP Server.

### Connecting from an External Client

Use the connection details provided by the MCP Server configuration. For example, in Claude Desktop's `claude_desktop_config.json`:

```json
{
  "mcpServers": {
    "my-mattin-agents": {
      "url": "https://your-platform/mcp/v1/...",
      "headers": {
        "X-API-KEY": "your-api-key"
      }
    }
  }
}
```

## API Keys for MCP Access

External MCP clients and the public API authenticate using **API Keys**.

To create an API Key:
1. Open your App and go to **API Keys**.
2. Click **New API Key**.
3. Copy the key — it is shown only once.
4. Use it as the `X-API-KEY` header in API or MCP requests.

## Notes

- MCP tools are only available when the agent is actively processing a message — they are not background processes.
- Tool results are included in the agent's context and may be visible in the conversation.
- Connecting to external MCP servers requires the server to be accessible from the platform's network.
