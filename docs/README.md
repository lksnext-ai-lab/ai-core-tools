# Mattin AI — Documentation

> Last updated: 2026-03-03 (based on commit `91a003b`)

## Description

Mattin AI is a comprehensive AI toolbox that provides a wide range of artificial intelligence capabilities and tools. This project offers various AI functionalities including:

- Large Language Models (LLMs) integration and management
- Retrieval-Augmented Generation (RAG) systems
- Semantic search capabilities
- Vector database management
- AI agents and automation
- And more...

The project aims to simplify the integration and use of AI technologies within LKS Next, providing a unified platform for various AI-powered solutions.

## Table of Contents

- [Overview](#description)
- [Getting Started](#getting-started)
- [Architecture](#architecture)
- [AI & LLM](#ai--llm)
- [API Reference](#api-reference)
- [Guides](#guides)
- [Copilot Agents & Tooling](#copilot-agents--tooling)
- [Reference](#reference)
- [Contributing](#contributing)
- [Legal](#legal)

---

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
- [Agent System](ai/agent-system.md) — Agent execution engine, memory management, skills, and tools
- [Scheduled Task Output Providers RFC](ai/rfc-scheduled-task-output-providers.md) — Extensible delivery, Teams channels, retries, permissions, and retention
- [Scheduled Task Webhooks RFC](ai/rfc-scheduled-task-webhooks.md) — Proposed generic webhook provider alongside Teams, JSON/multipart contract, optional attachments, authentication, and recovery
- [Connectors: Adding an Output Provider](ai/connectors-adding-a-provider.md) — Connector layers, `OutboundProvider` contract, typed settings, registry, conformance suite, and refactor behavior changes
- [Teams Channel Attachments — Future Design](ai/rfc-teams-channel-attachments.md) — Deferred native attachments, SharePoint uploads, Graph authorization, and recovery
- [MCP Integration](ai/mcp-integration.md) — Model Context Protocol servers, handlers, and configuration
- [A2A Integration](ai/a2a-integration.md) — Agent2Agent protocol JSON-RPC server, visibility, task lifecycle, and deployment runbook
- [A2A Client](ai/a2a-client.md) — Consuming remote A2A agents as tools: connections, SSRF policy and allowlist, credentials, continuity, file exchange, limits, error codes
- [Input Channels (Teams Bot)](ai/input-channels.md) — Chatting with an agent from Microsoft Teams: webhook flow, DBOS processing (at-least-once), privacy, operations and rollback runbook

### API Reference
- [Internal API](api/internal-api.md) — Frontend-backend communication endpoints (session/OIDC auth)
- [Public API](api/public-api.md) — External programmatic API (API key auth, rate limiting)

### Guides
- [Deployment Guide](guides/deployment.md) — Docker, Docker Compose, and Kubernetes deployment
- [Authentication Guide](guides/authentication.md) — OIDC (Entra ID) and LOCAL (admin-provisioned email+password) modes, cookie transport, provisioning workflow, and FAKE-mode migration
- [App Export and Import](guides/app-export-import.md) — Export app configuration and import into a new workspace
- [Agent Marketplace](guides/marketplace.md) — Publish agents to the platform-wide marketplace, manage profiles, ratings, and quotas
- [Platform Chatbot](guides/platform-chatbot.md) — Configure a global AI assistant widget backed by any agent; includes knowledge base files and prompt template for a platform guide agent
- [Teams Bot Channel](guides/teams-bot-channel.md) — Set up an Azure Bot and a Teams app so people can chat with an agent from Teams

### Testing
- [Testing Overview](testing/README.md) — Test pyramid, quick start, running tests for the first time
- [Writing Tests](testing/writing-tests.md) — How to write unit and integration tests with examples
- [Fixtures Reference](testing/fixtures-reference.md) — All shared fixtures in `conftest.py` explained
- [CI/CD](testing/ci.md) — How GitHub Actions runs tests automatically

### Copilot Agents & Tooling
- [Copilot Agents, Skills & Instructions](guides/copilot-agents.md) — Multi-agent Copilot architecture, agent directory, skills, auto-applied instructions, and delegation graph

### Reference
- [Role Authorization](reference/role-authorization.md) — Role hierarchy, decorators, and access control
- [File Processing](reference/file-processing.md) — PDF, OCR, transcription, and media handling

---

## Contributing

We welcome contributions from LKS Next community! To contribute to this project, please follow these guidelines:

1. Fork the repository and create a new branch for your changes.
2. Ensure your changes adhere to the project's coding standards and best practices.
3. Make sure to include appropriate tests for your changes.
4. Submit a pull request, explaining the purpose and details of your changes.
5. All contributions are subject to the GNU Affero General Public License v3.0 (AGPL 3.0).

By contributing to this project, you agree to the terms and conditions of the AGPL 3.0.

### Legal

- [Licensing](LICENSE.md) — Dual-license model (AGPL-3.0 + Commercial), FAQ, and links to all license files
