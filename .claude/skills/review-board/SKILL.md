---
name: review-board
description: Audit protocol — choosing auditors by risk, severity, finding format, and the fix loop. Background knowledge for /review, /implement, /production-audit.
user-invocable: false
allowed-tools: Read, Grep, Glob, Bash
---

# review-board — Audit protocol

## Choosing auditors

Default for a code change: **`code-reviewer` plus one specialist**, chosen by the biggest risk in the diff:

| Biggest risk | Specialist |
|---|---|
| Auth, roles, tenant scoping, secrets, user-supplied URLs or files, new tool access for agents | `security-auditor` |
| Concurrency, transactions, streaming, background jobs, external calls, deletion or purge | `reliability-auditor` |
| Migrations, Docker, environment variables, startup, deployment | `production-readiness-analyst` |
| Queries or loops on a hot path, large lists, heavy rendering | `performance-auditor` |
| New UI components, forms, dialogs | `accessibility-auditor` |
| New modules, abstractions or cross-layer moves | `architecture-reviewer` |

- **Only `code-reviewer`:** docs, translations, tests, or a small change without any of these risks.
- **Only `dependency-auditor`:** dependency manifests and lockfiles.
- **A second specialist:** when the diff has two separate serious risks, for example a new public endpoint that also starts background work. Large branches often do. Say why you added it.
- **Full board:** `/production-audit`, or when the user asks.

Tell the user in one line which auditors you chose and why. Run them in parallel, and give each the diff range and the intent of the change, not your own opinion of it.

## Severity

| Severity | Meaning | Before commit |
|---|---|---|
| **CRITICAL** | Exploitable hole, data loss, broken auth, crash on a main path | Fix |
| **HIGH** | Real bug or failure that users or operators will hit | Fix |
| **MEDIUM** | Limited impact, missing test, maintainability | Fix if cheap, else list |
| **LOW** | Optional improvement | List |

## Finding format

```
[SEVERITY] <short title>
- file: path/to/file.py:42
- problem: <what goes wrong, and when>
- fix: <concrete change>
```

Auditors report everything they find; filtering happens afterwards.

## Fix loop

1. Merge duplicates and check each CRITICAL/HIGH finding against the code. Drop those that are wrong, and say so.
2. Fix the rest, directly or with the expert that wrote the change.
3. Re-check **once**: run the tests, and send the fix to the auditors that raised the findings. Continue the same agents if possible.
4. If something serious is still open, stop and show it to the user. Don't start another round without asking.

List MEDIUM/LOW findings in the final report.
