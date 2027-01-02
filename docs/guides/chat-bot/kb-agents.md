# Agents

## What is an Agent?

An **Agent** is an AI assistant you configure inside an App. You control its personality and instructions (via a system prompt), the LLM it uses, whether it has access to a knowledge base, and what tools it can call.

## Creating an Agent

1. Open your App and go to **Agents**.
2. Click **New Agent**.
3. Fill in the required fields:
   - **Name** — a label for this agent
   - **AI Service** — the LLM to use
4. Optionally configure:
   - **System Prompt** — instructions that define the agent's role and behavior
   - **Description** — a short summary (shown in the UI and Marketplace)
   - **Knowledge** tab — attach knowledge bases (silos) for retrieval-augmented generation (RAG)
   - **Temperature** — controls response randomness (0 = deterministic, 1 = creative)
5. Save.

## System Prompt

The system prompt is the most important configuration field. It tells the agent:
- What its role is ("You are a customer support agent for Acme Corp.")
- How it should behave ("Be concise. Answer only questions related to our products.")
- Any constraints ("Do not discuss competitors.")

A good system prompt is specific, clear, and tested interactively in the Playground.

## Linking a Knowledge Base (RAG)

If your agent needs to answer questions based on specific documents:
1. Create one or more **Silos** and populate them with your documents (see [Silos and RAG](kb-silos-and-rag.md)).
2. Open the agent's **Knowledge** tab, choose a silo under **Add a silo** and click **Add**. Repeat for each one. Use the arrows to change the order.
3. Save. When users send messages, the agent searches its silos for relevant content and uses it to inform its answers.

The Knowledge tab also holds:

| Setting | What it does |
|---------|--------------|
| **Get files from the repository** | Only for silos with a repository. Lets the agent read a whole file, not just passages. On by default. |
| **Save files to the repository** | Only for silos with a repository. Lets the agent add files to it. Off by default. [Read the risks first](#saving-files-to-a-repository). |
| **Search settings** | Apply to all silos. The limit on searches per turn is shared by all of them. |
| **Fixed filters** | Conditions added to every search. Every silo must have the filtered fields. |
| **Chat filters** | Filters the people chatting can choose. Also available for an agent without silos. |

A fixed filter that is not complete is shown as an error and the agent cannot be saved: complete it or remove it with its delete button. With no silos attached, changes to the fixed filters are not saved; the filters already saved are kept.

> **Chat filters only apply to silos that have the field.** If a user filters by year and one of the silos has no year field, that silo is searched without the filter, so its results can be from any year.

> **Fixed filters limit what is searched, not which files can be fetched.** If users must only see some documents, turn **Get files from the repository** off. The form warns you when both are on.

OCR agents have no Knowledge tab.

## Saving files to a repository

With **Save files to the repository** on, users can ask the agent things like "save this report in the repository". Editors, administrators and the owner can turn it on.

> **Anyone who can use the agent can then add files to that repository**, including marketplace users, API clients and external channels. It does not matter what their own role in the App is. The setting stays on until someone turns it off, even if the person who turned it on leaves the App.

### Risks to accept before turning it on

| Risk | What can happen |
|------|-----------------|
| Prompt injection | Text in a message, document, web page or tool result tricks the agent into saving harmful or false content. Later answers that search that silo can rely on it |
| Saving without being asked | The agent is told to save only when asked, but this is guidance to the model, not a guarantee |
| Files from other tools | Content downloaded from a URL or received from a remote agent can be saved like a file the agent wrote |
| Harmful scripts | Code scripts (`.py` and similar) are allowed. Somebody could download one from the repository and run it |
| Incomplete type filter | Refused types are detected by extension, not by content, so a renamed file can pass. Archives such as `.zip` are stored as they are |
| No limits | There is no limit on the number or size of saved files per turn. A loop, a scheduled task or an API client can fill the disk and add embedding cost |
| No record of who saved | The file does not say which user or conversation saved it. Only the agent's folder and the server log help |
| Shared API key | Without a conversation, parallel requests with the same API key share files, so one request can save another's file |

To reduce them:

- Turn it on only for agents whose users you trust.
- Use a repository meant for this, and check its `agent-output` folder now and then.
- Add a [human approval](../human-approval.md#saving-files-to-a-repository) rule for the tool. The approval covers the file name, not its content or where it goes. Channels that cannot ask a person then save nothing.

### What gets saved, and where

- **Files**: those the user uploaded or the agent generated in the conversation. Not web addresses or server paths.
- **Folder**: `agent-output/<agent number>-<agent name>/`. It keeps working if you rename the agent.
- **Never replaces**: saving the same name again creates `name-2`, `name-3` and so on.
- **Searchable**: only PDF, Word (`.docx`), TXT and Markdown. Other types are stored and shown as **Not indexed**.
- **Refused**: executables, installers, disk images, shell and Windows scripts, Office documents with macros, HTML, SVG, XML, JavaScript and files without an extension.
- **Not available** in the App Chat, in OCR agents, or when the agent is used as a tool by another agent.

Some timing limits:

- API clients: a file sent with the very first message of a conversation can be saved in that reply, not in a later one. Files attached in the playground stay available.
- An image the model itself generates can be saved from the next message.
- Agents without memory can save only the files of the current message.
- A scheduled task that fails after saving is retried and can save another copy.

Deleting the agent keeps the files it saved. Technical details: [Agent System](../../ai/agent-system.md#saving-files-to-a-repository-save_file_to_repository).

## Memory

Agents can remember previous messages in a conversation. By default:
- **Memory** is enabled — the agent remembers the conversation history.
- **Max messages**: configurable limit on how many messages are kept.
- **Max tokens**: configurable token budget for the memory window.
- **Summarize threshold**: when reached, old messages are automatically summarized to save space.

Memory is per conversation session — different conversations with the same agent do not share memory.

## Temperature

| Value | Effect |
|-------|--------|
| 0.0 – 0.3 | Consistent, factual, deterministic |
| 0.4 – 0.7 | Balanced (default: 0.7) |
| 0.8 – 1.0 | Creative, varied, less predictable |

Use low temperature for support bots, data extraction, or factual Q&A. Use higher temperature for creative writing or brainstorming.

## Agent as Tool

Agents with **"Use as Tool"** enabled can be used by other agents as a callable sub-agent. This allows you to build multi-agent workflows where a coordinator agent delegates to specialist agents.

## OCR Agent

**OCR Agents** are a special subtype designed to process scanned documents. They use two LLMs: a vision model for reading the scanned pages, and a text model for structuring the output. OCR Agents appear as a separate type when creating an agent.

## Deleting an Agent

Deleting an agent removes it and all its conversations permanently. If the agent is configured as the platform chatbot, the widget will automatically disappear until a new agent is configured.
