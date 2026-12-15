# Mattin AI — Documentation

> Last updated: 2026-05-21 (based on commit `fdb3943` — 0.4.2 release: LangSmith env var update, memory constants correction, MCP agent-as-tool fix)

## Table of Contents

- [Overview](#overview)
- [Getting Started](#getting-started)
- [Architecture](#architecture)
- [AI & LLM](#ai--llm)
- [API Reference](#api-reference)
- [Guides](#guides)
- [Copilot Agents & Tooling](#copilot-agents--tooling)
- [Reference](#reference)
- [Legal](#legal)

---

### Overview
- [Project Overview](README.md) — What Mattin AI is, features, licensing, and contribution guidelines

### Getting Started
- [Developer Guide](dev-guide.md) — Setup, conventions, Alembic migrations, and role authorization
- [Environment Variables](reference/environment-variables.md) — Complete configuration reference for backend and frontend

### Architecture
- [Architecture Overview](architecture/overview.md) — High-level system design, data flow, and multi-tenancy model
- [Backend Architecture](architecture/backend.md) — FastAPI structure, services, repositories, and models
- [Frontend Architecture](architecture/frontend.md) — React library, pages, components, contexts, and theming
- [Database Schema](architecture/database.md) — SQLAlchemy models, migrations, and pgvector integration

### AI & LLM
- [LLM Integration](ai/llm-integration.md) — Supported LLM providers, configuration, and structured output
- [RAG & Vector Stores](ai/rag-vector-stores.md) — Silo system, vector database backends (PGVector, Qdrant), and retrieval
- [Multimodal Video RAG](architecture/multimodal-rag.md) — Video analysis pipeline, audio/visual chunk splitting, and retrieval
- [Agent System](ai/agent-system.md) — Agent execution engine, memory management, skills, and tools
- [Scheduled Task Output Providers RFC](ai/rfc-scheduled-task-output-providers.md) — Extensible delivery, Teams channels, retries, permissions, and retention
- [Scheduled Task Webhooks RFC](ai/rfc-scheduled-task-webhooks.md) — Generic webhook provider alongside Teams, JSON/multipart contract, optional attachments, authentication, and recovery
- [Connectors: Adding an Output Provider](ai/connectors-adding-a-provider.md) — Connector layers, `OutboundProvider` contract, typed settings, registry, conformance suite, and refactor behavior changes
- [Teams Channel Attachments — Future Design](ai/rfc-teams-channel-attachments.md) — Deferred native attachments, SharePoint uploads, Graph authorization, and recovery
- [MCP Integration](ai/mcp-integration.md) — Model Context Protocol servers, handlers, and configuration
- [App Chat](ai/app-chat.md) — Per-App Chat: hidden internal agent, per-turn model/source/skills/MCP selection, code interpreter (sandbox), API, isolation, privacy, migrations `ichat001`-`ichat004`
- [A2A Integration](ai/a2a-integration.md) — Agent2Agent protocol JSON-RPC server, visibility, task lifecycle, and deployment runbook
- [A2A Client](ai/a2a-client.md) — Consuming remote A2A agents as tools: connections, SSRF policy and allowlist, credentials, continuity, file exchange, limits, error codes
- [Input Channels (Teams Bot)](ai/input-channels.md) — Chatting with an agent from Microsoft Teams: inbound provider contract, webhook flow, DBOS processing (at-least-once), privacy, operations and rollback runbook, adding a provider

### API Reference
- [Internal API](api/internal-api.md) — Frontend-backend communication endpoints (session/OIDC auth)
- [Public API](api/public-api.md) — External programmatic API (API key auth, rate limiting)

### Guides
- [Deployment Guide](guides/deployment.md) — Docker, Docker Compose, and Kubernetes deployment
- [Authentication Guide](guides/authentication.md) — OIDC (Entra ID) and LOCAL (admin-provisioned email+password) modes, cookie transport, provisioning workflow, and FAKE-mode migration
- [App Export and Import](guides/app-export-import.md) — Export app configuration and import into a new workspace
- [Agent Marketplace](guides/marketplace.md) — Publish agents to the platform-wide marketplace, manage profiles, ratings, and quotas
- [SaaS Mode](guides/saas-mode.md) — SaaS deployment: Stripe billing, subscription tiers, quota enforcement, and `system_defaults.yaml` configuration
- [Platform Chatbot](guides/platform-chatbot.md) — Configure a global AI assistant widget backed by any agent; includes knowledge base files and prompt template for a platform guide agent
- [Human approval in the public API](guides/human-approval.md) — Answer agents' tool-approval requests from your application: pending results, decisions by id, expiry and error codes
- [Skills](guides/skills.md) — Skill packages (SKILL.md frontmatter contract), zip import/export, system skills, sandbox activation, the opt-in skill router, and Claude Code plugin import
- [Chat in an App](guides/chat-bot/app-chat.md) — User guide to the App Chat: picking model, source, skills and MCP per message, files, privacy, warnings, hiding the menu entry
- [Teams Bot Channel](guides/teams-bot-channel.md) — Set up an Azure Bot and a Teams app so people can chat with an agent from Teams: channel form, endpoint, manifest, privacy, troubleshooting
- [Teams Bot Setup (stakeholder guide)](guides/teams-bot-setup.md) — Short step-by-step overview of who does what (infrastructure, Azure, Mattin, Teams admin, users) to enable the Teams bot
- [Git Workflow & Release Process](guides/git-workflow.md) — GitFlow branching model, release workflow, hotfix process, versioning convention, and commit rules
- [SharePoint Sync](guides/sharepoint-sync.md) — Index SharePoint and OneDrive drives into silos via Microsoft Graph delta queries; Azure setup and sync behaviour
- [Agent Metrics](guides/agent-metrics.md) — Platform, app and agent dashboards: executions, errors, latency, time to first token, tokens, tools and channels; how runs are captured and counted
- [User Deletion and App Ownership Transfer](guides/user-deletion-and-app-transfer.md) — Safe user deletion (deletion taxonomy, cascade and transfer modes), admin-direct and voluntary app ownership transfer, migration `userdel001`, and operator runbook

### Copilot Agents & Tooling
- [Copilot Agents, Skills & Instructions](guides/copilot-agents.md) — Multi-agent Copilot architecture, agent directory, skills, auto-applied instructions, and delegation graph

### Reference
- [Role Authorization](reference/role-authorization.md) — Role hierarchy, decorators, and access control
- [File Processing](reference/file-processing.md) — PDF, OCR, transcription, and media handling

### Legal
- [License](LICENSE.md) — LKS S. Coop. Inner Source License
