---
name: production-standards
description: Best-practice rubric for production readiness in Mattin AI — concurrency, fault tolerance/resilience, isolation, observability, and operations. Background reference for reliability-auditor, production-readiness-analyst, and implementation experts.
user-invocable: false
allowed-tools: Read, Grep, Glob
---

# production-standards — Rubric

The bar for production changes in Mattin AI. A finding names the rule it breaks.

## Concurrency
- **C1 Atomic updates.** Usage, quotas and state changes use `UPDATE ... SET n = n + :d`, a compare-and-set or a row lock, never read-then-write in Python.
- **C2 Short locks.** Transaction-scoped advisory locks with a `lock_timeout`; no lock or open transaction held across an LLM or HTTP call.
- **C3 One session per request or task.** `get_db` yields a sync `Session`; never share it between threads or tasks.
- **C4 Free event loop.** Slow queries, file parsing and blocking calls go through `run_in_threadpool` / `asyncio.to_thread`. Short queries in handlers are fine.
- **C5 Bounded fan-out.** `gather` over user-sized input has a semaphore.
- **C6 Safe across processes.** Two workers by default: shared state and locks live in PostgreSQL. Scheduled work runs once.
- **C7 One turn per conversation.** Turns on the same thread don't overlap, and deletion can't race with a running turn.
- **C8 Safe to repeat.** Retried requests and re-run jobs don't duplicate side effects.

## Resilience
- **F1 Timeouts** on every external call and lock wait.
- **F2 Retries** only for transient errors, with backoff and a limit.
- **F3 Contained failure.** A broken tool, silo, sandbox or MCP server degrades the turn instead of failing it, and says so. A retired service is blocked, with no silent switch to another provider.
- **F4 Per-item failure.** Batches record the failed item and continue.
- **F5 Clean shutdown.** Streams, workers and pools close; interrupted work can be resumed or is marked failed.

## Isolation
- **I1 Tenant data.** Every query is scoped by `app_id`, including caches, vector collections and exports.
- **I2 Limits.** Per-agent rate limits, tier quotas and body and file sizes apply on every external surface: `/public/v1`, `/mcp/v1` and `/a2a/v1`.
- **I3 Noisy neighbor.** One tenant or slow provider can't use up shared pools or slots.
- **I4 Network.** Only Caddy is published; server-side requests to user URLs go through `utils/ssrf_guard.py`.

## Operations
- **O1 Logs** use the project logger, have enough context to diagnose a failure, and contain no secrets or user content.
- **O2 Configuration** is documented in `docker/.env.example`, passed through in `docker/docker-compose.yaml` and validated at startup.
- **O3 Migrations** have a tested downgrade and a plan for large tables.
- **O4 Rollback.** The previous image works after rolling back, or the runbook gives the order of steps.
- **O5 Health.** Checks reflect the database and critical dependencies.
