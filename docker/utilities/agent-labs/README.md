# Agent labs

Test agents with a scripted LLM, without an AI provider or keys. [aimock](https://github.com/CopilotKit/aimock) acts as the model and as the other external services: MCP, embeddings and a remote agent. Each lab has its own aimock, so the labs share nothing.

**For development only:** `lab.sh up` does not install anything unless `AICT_LOGIN` is `LOCAL`.

## Usage

With Mattin running in Docker:

```bash
./docker/utilities/agent-labs/lab.sh up
```

This starts the default lab, **echo**, and registers its model as the platform AI service **Lab Echo (local dev)**, which the agents of every App can use. It is safe to repeat; do so if you delete the database.

| Command | What it does |
|---|---|
| `up [lab]` | Starts the lab's aimock and installs the lab |
| `check [lab]` | Runs the lab's checks. With `all`, at the same time |
| `remove [lab] [--yes]` | Uninstalls the lab, with the conversations of its App, and stops its aimock. With `echo`, the agents that use the AI service are left without one, and it is not deleted if a middleware uses it. Asks first unless `--yes` |
| `status` | Shows the labs and the agents that use the echo model |
| `test [message]` | Sends a message to the echo model through the backend and prints the reply |
| `down [lab]` | Stops the lab's aimock. The lab stays installed, and its agents fail until the next `up` |
| `restart [lab]` | Restarts the lab's aimock, for example after editing its files |
| `logs [lab]` | Follows the log of the lab's aimock |

`[lab]` is `echo` (default), `approval`, `showcase` or, except in `logs`, `all`.

The Apps belong to the first `AICT_OMNIADMINS` user that exists. Do not rename them: the script finds them by name.

## Labs

| Lab | Installs | What to write | What it does |
|---|---|---|---|
| `echo` | A platform AI service, no App | Any message | Replies with the message, the size of the system prompt and the tools offered |
| | | `/tool_name {"argument": "value"}` | Calls that tool of the agent and shows its result. Several calls are allowed, one per line |
| | | Any message to an agent with an output parser | Returns sample data generated from the output parser |
| `approval` | An App with the **Refund agent** | `I want a refund` | Asks for approval before it calls `refund` |
| `showcase` | An App with the **Shop assistant** and others | See below | Uses every external service that can be mocked |

To try echo, choose **Lab Echo (local dev)** as the AI service of any agent. It does not reason or decide to use tools by itself.

To use a lab's model in another App, create an AI service in it with provider OpenAI, endpoint `http://lab-<lab>:4010/v1`, the model name (for example `lab-approval`) and any key.

## The showcase

An online shop that uses every external service that Mattin lets you point at a mock. It is also an example for new labs: each capability is a small JSON file in `labs/showcase/fixtures/`.

The model does not understand what you write. It looks for the words in the table, which are case-sensitive, and gives a fixed answer. Any other message gets a default answer, in `zz-default.json`. Unless stated otherwise, write to the **Shop assistant**:

| Element | What to write | What it shows | File |
|---|---|---|---|
| MCP tool | `What is the status of order 7?` | Calls `order_status` | `mcp-tool.json` |
| Tool error | `Please cancel order 7` | The model asks for a tool that does not exist and gets the error | `tool-error.json` |
| RAG | `What warranty do the products have?` | Searches a silo with mock embeddings | `rag.json`, `model.mjs` |
| Agent as a tool | `Write an email` | Calls the Writer agent | `agent-as-tool.json` |
| Remote A2A agent | `Where is my parcel?` | Calls an external agent. Needs configuration, see below | `remote-agent.json` |
| Vision | Attach a picture and write `What do you see?` | Mattin sends the picture to the model. The answer is always the same | `vision.json` |
| Memory and summary | `Hello, my name is Ane` and, later, `What is my name?` | Mattin sends the earlier messages, or their summary. The answer is always the same: `check` verifies what the model received | `memory.json` |
| Approval | `I want a refund for order 9` | Pauses before it calls `refund` | `approval.json` |
| Personal data | `Give me a contact` | Mattin hides the email address that the model writes | `middlewares.json` |
| Call limit | `Start a loop` | Mattin stops the model after 6 calls | `middlewares.json` |
| Provider failure | `Simulate an error 429` or `Simulate an error 500` | Mattin retries, and the turn ends in an error. `check` also verifies that it recovers from a single failure | `failures.json` |
| Cut stream | `Simulate a cut` | The connection closes in the middle of the answer | `failures.json` |
| Output parser | To the **Classifier**: `It arrived broken` | Returns the kind and the urgency | `structured-output.json` |
| OCR | To the **Invoice reader**: any PDF | Always returns the same invoice | `ocr.json` |

**Remote A2A agent.** Mattin blocks internal addresses for security. To try it, add `A2A_CLIENT_ALLOWED_PRIVATE_HOSTS=lab-showcase` to `docker/.env`, recreate the backend (`cd docker && docker compose up -d backend`) and repeat `lab.sh up showcase`. Until then, `check` skips it.

**What is not mocked:**

- Audio transcription: Mattin always calls OpenAI and ignores the endpoint of the AI service.
- Video: only Google is supported, and it does not accept another endpoint either.
- Code interpreter: it uses the real sandbox, and App exports do not include it.
- Vector database: the real one, PGVector.

## Creating a lab

1. Build the App in Mattin. Its AI services use provider OpenAI, endpoint `http://lab-<name>:4010/v1`, any key and a model name of your choice, such as `lab-orders`. Export it to `labs/<name>/app-export.json`. Use only lowercase letters, digits and hyphens in `<name>`, because it is part of a host name.
2. Write what the model answers in `labs/<name>/fixtures/*.json`, in [aimock's format](https://aimock.copilotkit.dev/docs). The first rule that matches wins, and the files are read in alphabetical order:

   ```json
   { "fixtures": [
     { "match": { "model": "lab-orders", "userMessage": "status of order 7", "hasToolResult": false },
       "response": { "toolCalls": [{ "name": "order_status", "arguments": { "order": "7" } }] } },
     { "match": { "model": "lab-orders", "userMessage": "status of order 7", "hasToolResult": true },
       "response": { "content": "Order 7 has been shipped." } }
   ] }
   ```

3. If it needs fake MCP tools or remote agents, describe them in `labs/<name>/aimock.json`, with the `mcp` and `a2a` sections of [aimock's configuration](https://aimock.copilotkit.dev/docs). Mattin finds them at `http://lab-<name>:4010/mcp` and `http://lab-<name>:4010/a2a`.
4. Run `lab.sh up <name>`.

That is enough for a lab to try by hand. These files are optional and need code:

| File | When you need it |
|---|---|
| `labs/<lab>/platform-service.json` | To register the model for the agents of every App, like `echo`. The App is then optional |
| `labs/<lab>/checks.py` | To test the lab with `lab.sh check` |
| `labs/<lab>/setup.py` | To install what the export cannot carry, such as documents |
| `labs/<lab>/model.mjs` | For answers that depend on the request, like those of `echo` |

The rest is common to every lab: `server.mjs` starts each aimock, `lab.py` installs the labs and `labkit.py` helps the checks.

After editing the fixtures, `aimock.json` or `model.mjs` of a lab, run `lab.sh restart <name>`. Changes in `app-export.json` only apply to a new App: run `remove` and `up`, which deletes its conversations.

## Limits

- The answers in JSON are fixed: if you edit the order when you approve a refund, the tool gets the new one, but the model still talks about the old one.
- The labs test the platform, not the quality of a prompt or the decisions of a real model.
