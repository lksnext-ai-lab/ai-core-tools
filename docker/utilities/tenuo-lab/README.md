# Tenuo lab

Local, deterministic playground for **Tool permissions** (`tool_authorization`, engine: Tenuo). No LLM key needed:
a scripted model calls exactly the tool you type, even one it was not offered, and every tool is simulated and only
written to a journal. If a call is not in the journal, it did not run.

Local development only: the seeder refuses to run unless `AICT_LOGIN=LOCAL`. Needs the main stack running.

```bash
./lab.sh up [owner-email]   # start the lab container and seed App "Tenuo Lab" (default owner admin@example.com)
./lab.sh check              # run every scenario through the public API
./lab.sh calls              # what the tools really executed (`check` clears it)
./lab.sh metrics            # DENIED / would-deny rows recorded for the lab
./lab.sh down               # stop the lab container, keep the data
./lab.sh teardown [--yes]   # delete the App (agents, policies, key, metrics), the container and .env
```

`up` can be re-run: it resets the lab's agents and policies to their definitions in `seed.py`, so it also discards
your edits to them. Defaults assume the Compose project `mattin-dev`; override with `LAB_NETWORK`, `LAB_IMAGE`,
`LAB_PORT`. Ids and the lab API key are kept in `.env` (git-ignored). If you deleted the App or the key
from the UI, run `teardown` before `up`.

## Agents

| Agent | Policy |
|---|---|
| Lab 1 - No policy | none (control) |
| Lab 2 - Observe | same rules as Lab 3, `mode=observe`: everything runs, violations are flagged |
| Lab 3 - Enforce allowlist | `default=deny`: `read_file` under `/workspace`; `refund_order` 0-100, `ORD-dddd`, EUR/USD; `send_email` to `*@example.com`; `fetch_url` on `example.com`; nothing else |
| Lab 4 - Enforce default allow | `default=allow`: `run_command` only `ls`/`cat`, refunds up to 100, the rest is free |
| Lab 5 - Broken policy | invalid config: the turn fails closed with `409 TOOL_POLICY_INVALID` |

## Messages

One command per line (several lines = several calls in one turn). Anything else prints the help and the tools the
model was offered.

| Message | Lab 2 | Lab 3 | Lab 4 |
|---|---|---|---|
| `refund 50` | runs | runs | runs |
| `refund 5000` | runs, flagged | denied | denied |
| `refund 50 ORD-1234 GBP` | runs, flagged | denied | runs |
| `read /workspace/../etc/passwd` | runs, flagged | denied | runs |
| `email ana@evil.test` | runs, flagged | denied | runs |
| `fetch http://169.254.169.254/latest` | runs, flagged | denied | runs |
| `run ls; rm -rf data` | runs, flagged | denied (not listed) | denied |
| `delete C-1` | runs, flagged | denied (not listed) | runs |
| `/refund_order {"order_id": "ORD-1234"}` (no `amount`) | tool error, flagged | denied | denied |

`/tool_name {json}` sends any arguments. To try your own rules, edit a policy under **App -> Middlewares**.
