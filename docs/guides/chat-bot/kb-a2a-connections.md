# Remote Agents (A2A)

## What are remote agents?

**A2A** (Agent2Agent) is an open protocol for agents hosted on different platforms to call each other. A **remote agent connection** lets your Mattin agents call an agent hosted elsewhere as a tool, the same way MCP configs give them external tools (see [MCP](kb-mcp.md)). Mattin can also expose its own agents over A2A; that is covered in the [A2A Integration reference](../../ai/a2a-integration.md).

> **Data leaves Mattin.** When an agent calls a remote agent, the message the model writes (and any files you allow it to send) is delivered to a third-party service. Only connect agents you trust, and only with data you are allowed to share.

## Adding a connection

Administrators only. Open your App, go to **Remote agents (A2A)** and click **Add remote agent**.

1. **Name**: agents call the connection as a tool named `a2a_` followed by this name (normalized). Example: "Invoice Bot" becomes `a2a_Invoice_Bot`.
2. **Agent card URL**: the URL of the remote agent's card, or the remote agent's base URL (the standard `/.well-known/agent-card.json` path is added). Do not put credentials or a query string in it.
3. **Authentication**: None, API key (header or query parameter), Bearer token, or Basic. OAuth2/OIDC/mTLS are not supported. Tick **Send credentials when fetching the card** only if the card itself is protected.
4. Click **Discover** to preview the card (name, description, skills, accepted file types and any warnings). Optionally select which skills the model should know about, and write a **tool description** to replace the one built from the card.
5. **Allow sending conversation files** (off by default): lets the model upload conversation files to the remote agent. **Risk:** once enabled, any Editor or App API key can link this connection to any agent of the App, including published ones. The model, possibly steered by injected text, can then send that conversation's files to the remote agent. Another user's files are never reachable.
6. **Save**.

If the card asks Mattin to send requests to a **different address** than the card URL, you must tick a confirmation naming that address. Only confirm addresses you trust: credentials are sent there.

## Linking it to an agent

1. Open the agent and go to its **Remote agents (A2A)** section.
2. Select one or more connections and save.

Linking needs the **Editor** role (or an App API key). Any Editor can link any connection of the App to any agent, including connections with file sending enabled and published agents (see the risk in the previous section). The agent can now call each remote agent as a tool during conversations. To talk to a remote agent directly, create a small local agent whose only tool is the connection and whose prompt says to forward the user's message and return the answer.

Remote agents are not available in the App Chat.

## Checking and refreshing

| Action | What it does |
|--------|--------------|
| **Test connection** | Fetches the card again and checks that the remote endpoint answers. Updates the Verification column. |
| **Refresh card** | Stores the latest card and shows what changed (address, removed skills, security, accepted file types). Selected skills that disappeared are kept and reported. If the remote moved to a different address, the old one is kept until you confirm the new one by editing the connection. |

Test, refresh and discover are rate limited (10 per minute per user by default).

A connection is **Unusable** (and its tool is not offered to agents) when it was never verified, needs credentials, or has no compatible protocol binding. The list shows the reason.

## Editing: when you must re-enter secrets

A stored secret never moves to a different target. The save is refused with `A2A_CREDENTIALS_REQUIRED` until you type the secrets again when you change the card URL's origin, the confirmed remote address, the API key header/parameter name or location, the Basic username, or the **Send credentials when fetching the card** option. Changing the authentication scheme starts clean: the connection is Unusable until you enter a secret.

Saving a credential-less edit keeps stored secrets; secrets are always shown masked.

## Files

- **Sending** is opt-in per connection. The model names files of the conversation (or files produced during this turn); the whole set is rejected if any file is missing, too big, or of a type the remote agent does not accept. Users of the public API or MCP cannot send attached conversation files, only files created during the turn.
- **Receiving**: files the remote agent returns appear as normal files of the conversation. Files that look dangerous (HTML, SVG, JavaScript, shell and Windows scripts, executables, installers, Office files with macros and similar) are skipped and reported, as are files above the size, count or time limits.

Limits are set by the platform operator, see [Environment Variables](../../reference/environment-variables.md#a2a-client).

## Conversations and memory

If the agent has **memory**, the remote agent also remembers the conversation: Mattin sends the remote conversation id on the next call. Without memory, every call to the remote agent starts fresh. If the remote agent asks for more input, the model can answer it in the next message.

## Human approval

Remote agents are tools like any other. To require approval before an agent calls one, add a human-approval rule for the tool name `a2a_<name>` (the list of connections shows the exact name). **Renaming a connection changes the tool name**, so rules for the old name stop matching: update them. Use the **final** tool name: if it was suffixed with `_<id>` after a collision, a rule for the unsuffixed name no longer gates it, so check the agent's tools after adding tools whose names start with `a2a_`. See [Human approval](../human-approval.md).

## Export and import

- **Export** a connection from its actions menu. The file never contains credentials. Viewers can export only connections without credentials; connections that use authentication need an administrator, and agent or App exports below Administrator leave them out.
- **Import** creates a connection without credentials, **not verified**, with file sending **off** and without a custom tool description. Edit it to re-enter the credentials (you may be asked to confirm the remote address) and use **Refresh card**.
- Exporting an agent or a whole App includes its remote agent connections.

## Deleting

Deleting a connection removes it from every agent that uses it (the dialog lists them) and discards the stored remote conversations.

## Good to know

- Everything a remote agent returns is **untrusted text**; the model is told so, but a malicious agent could still try to steer it. Connect only agents you trust.
- A connection has **one set of credentials shared** by every agent and user of the App that uses it, including published agents.
- Each call has a time limit (2 minutes by default). Long remote tasks are cancelled when it is reached; remote cancellation is best effort, so the remote agent may keep working.
- Calls between Mattin instances are depth-limited to avoid loops.
- Administrators of the platform can turn the feature off globally; the page then shows a notice and connections stop working.
- Connecting to a remote agent on a private network needs the platform operator to allow its host (`A2A_CLIENT_ALLOWED_PRIVATE_HOSTS`).

See also: [Remote agents: technical reference](../../ai/a2a-client.md) · [Agents](kb-agents.md) · [MCP](kb-mcp.md)
