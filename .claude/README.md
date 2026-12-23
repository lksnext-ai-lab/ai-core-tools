# Claude Code Agent System — Mattin AI

A native **Claude Code** multi-agent development system for this repo: spec-driven development, issue resolution, full-stack implementation experts, and a **risk-based review** of every change before it's committed.

> This is **separate from and parallel to** `.github/` (the GitHub Copilot ecosystem). The two never modify each other. This system lives entirely under `.claude/` and is version-controlled with the repo.

## How it works (the orchestration model)

The **main conversation is the orchestrator (tech lead)**. Claude Code lets subagents spawn others, but agents here don't, so every step stays visible to you: you run a **command** (`/spec`, `/implement`, …) and the command spawns specialist subagents, feeds each one's output to the next, runs the auditors the change needs, fixes serious findings, re-checks once, and commits behind confirmation gates. It makes small, single-area changes itself.

```
You → /command  ──►  expert subagent (implements, isolated context, returns a summary)
                ──►  code-reviewer + the specialist for the main risk (review the diff)
                ──►  findings? → fix → one re-check; still serious → ask you
                ──►  confirmation gate → git commit / push / PR  (via the git-workflow skill)
```

"Interaction between agents" = this delegation graph, conducted by the command. Agents never talk to each other directly.

## Commands (`/…`) — the workflows

| Command | Use it for |
|---|---|
| `/spec <request \| #issue>` | Spec-driven development: explore → `product-analyst` writes `spec.md` → `solution-architect` writes `plan.md`. |
| `/plan <slug>` | (Re)generate the technical step plan for an existing spec. |
| `/implement <slug>` | **Core.** Execute the plan step by step with tests, risk-based review and confirmation-gated commits. |
| `/solve-issue <#>` | End-to-end: triage a GitHub issue → route to spec or direct impl → execute → gated PR. |
| `/fix <bug>` | Reproduce-first bug fix: root cause → failing test → fix → verify → audit. |
| `/review [--fix]` | Review the current diff (`code-reviewer` + one specialist) → prioritized report; `--fix` fixes and re-checks once. |
| `/production-audit [area]` | Full production-readiness sweep (incl. concurrency, fault tolerance, isolation) → prioritized roadmap (what's missing to ship). |
| `/release-check [patch\|minor\|major]` | Release-readiness checklist → GO/NO-GO (leaves the git release to you). |
| `/new-agent <type> <name>` | Extend this system (scaffold an agent/command/skill via `claude-system-architect`). |

## Agents (21) — `.claude/agents/`

**Research (1):** `codebase-explorer` (haiku, read-only).

**Discovery / Spec / Plan (4):** `issue-triager`, `root-cause-analyst`, `product-analyst`, `solution-architect`.

**Implementation experts (7):** `backend-engineer`, `frontend-engineer`, `database-engineer`, `ai-engineer`, `test-engineer`, `devops-engineer`, `docs-engineer`. *(File ops only — they never run git; the command commits.)*

**Review board — auditors (8):** `code-reviewer`, `security-auditor`, `performance-auditor`, `architecture-reviewer`, `accessibility-auditor`, `production-readiness-analyst`, **`reliability-auditor` (SRE — concurrency, fault tolerance, isolation)**, `dependency-auditor`. *(Read-only on the code. Six keep `memory: project`; a hook limits their Edit/Write to `.claude/agent-memory/`. They still have Bash, which that hook doesn't cover.)*

**System maintenance (1):** `claude-system-architect`.

Model tiers: **haiku** = fast research · **sonnet** = implementation and narrow audits (performance, accessibility, dependencies) · **opus** = `code-reviewer`, spec, architecture, root cause, security, reliability and production readiness. `effort` is set per agent.

## Skills (4) — `.claude/skills/`

| Skill | Role |
|---|---|
| `git-workflow` | Confirmation-gated commit/push/PR procedure (invoked by the commands). |
| `spec-driven` | Templates & conventions for `spec.md` / `plan.md` / `status.yaml` (background knowledge). |
| `review-board` | Choosing auditors by risk, severity, finding format, and the fix loop. |
| `production-standards` | Best-practice rubric per dimension — **concurrency, fault tolerance/resilience, isolation**, observability, ops — that reliability/readiness auditors hold findings against. |

## Delegation graph

```
/solve-issue → issue-triager ─┬─ large → /spec → product-analyst → solution-architect → /implement
                              └─ small ────────────────────────────────────────────────→ /implement
/fix → diagnose (root-cause-analyst if it spans layers) → failing test → fix (directly or {expert}) → verify → review → git-workflow (gated)
/implement (per step): directly or {expert} → tests → review (code-reviewer + specialist) → fix → one re-check → git-workflow (gated)
/review:           code-reviewer + specialist (parallel) → merge and verify findings → [--fix] fix → one re-check
/production-audit: production-readiness ∥ reliability(concurrency/faults/isolation) ∥ security ∥ performance ∥ architecture ∥ accessibility ∥ dependency → roadmap
codebase-explorer: feeds context to planners and implementers
claude-system-architect: maintains .claude/ (via /new-agent)
```

## Specs — `.claude/specs/`

Specs, plans, and status manifests live under `.claude/specs/<slug>/` and are **not committed** (internal working docs; the guard hook and `git-workflow` block staging them). See [`specs/README.md`](specs/README.md) and the `spec-driven` skill.

## Hooks — `.claude/settings.json` + `.claude/hooks/*.py` (Python 3, via `run.sh`)

- **PreToolUse / Edit|Write** → `guard_secrets.py`: deny editing `.env`/`*.pem`/credentials/`settings.local.json` (templates allowed).
- **PreToolUse / Bash `git add`** → `guard_git_add.py`: block `git add -A/./--all` and staging of secrets/`.claude/specs`.
- **PostToolUse / Edit|Write** → `lint_frontend.py`: run `eslint` on edited `frontend/**/*.{ts,tsx}` (non-blocking).
- **SessionStart** → `session_context.py`: list the specs (Claude Code already provides branch and status).

`settings.json` also allowlists common read-only commands (git status/log/diff, pytest, eslint) and sets `includeCoAuthoredBy: false` (project policy: no Co-Authored-By lines).

## Getting started

- New feature from a GitHub issue → `/solve-issue 166`
- New feature from a description → `/spec "add per-app usage quotas to the public API"` then `/implement <slug>`
- A bug → `/fix "playground freezes uploading a PDF over 10MB"`
- Review your current branch → `/review` (or `/review --fix`)
- "Is it production-ready?" → `/production-audit`

> **Note:** agents/commands/skills added directly on disk load on the **next session start**. Components created via the `/agents` UI load immediately.

## Conventions

- Stack truth: LangChain ≥1.3.9 / LangGraph ≥1.0 (1.x), Pydantic v2, SQLAlchemy 2.x, FastAPI, React 19. Experts check unfamiliar library APIs against the installed version or official docs.
- Backend layering: router → service → repository → model; RBAC `@require_min_role`; tenant isolation by `app_id`.
- Frontend: all HTTP via `services/api.ts`; Tailwind + dark mode + WCAG 2.1.
- Git: GPG-signed, Conventional Commits, GitFlow off `develop`; publishing actions always pause for confirmation.
- `.github/` is off-limits to this system.
