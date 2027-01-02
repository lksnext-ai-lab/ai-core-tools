# Deployment Guide

> Part of [Mattin AI Documentation](../README.md)

## Overview

Mattin AI can be deployed using:
- **Docker Compose** (recommended for development/small deployments)
- **Kubernetes** (recommended for production/scalable deployments)
- **Manual deployment** (advanced users)

## Docker Compose

### Prerequisites

- Docker 20.10+
- Docker Compose 2.0+
- 4GB RAM minimum
- 20GB disk space

### Quick Start

```bash
# 1. Clone repository
git clone https://github.com/lksnext-ai-lab/ai-core-tools.git
cd ai-core-tools/docker

# 2. Copy environment template
cp .env.example .env

# 3. Edit .env — DATABASE_PASSWORD and SECRET_KEY are REQUIRED
nano .env

# 4a. Pull prebuilt images from GHCR (fast path for clients/demos)
docker compose pull backend frontend
docker compose up -d

#     — or —

# 4b. Build from source (for development with local changes)
docker compose up -d --build

# 5. Access
# App:       http://localhost/
# API Docs:  http://localhost/docs/internal
```

### Image sources

The `backend` and `frontend` services reference images published in GHCR:

- `ghcr.io/lksnext-ai-lab/mattinai-backend:${IMAGE_TAG:-develop}`
- `ghcr.io/lksnext-ai-lab/mattinai-frontend:${IMAGE_TAG:-develop}`

Set `IMAGE_TAG` in `.env` to pin a specific commit (`sha-c1feaaf`) or channel
(`develop`). The Dockerfiles are also referenced so `docker compose up --build`
works for dev scenarios with local code changes.

### docker/docker-compose.yaml

The single source of truth for single-host deployments (local dev and client
servers). Caddy sits in front as a reverse proxy.

**Services**:
- **caddy**: Reverse proxy — only service that publishes a port to the host (80)
- **backend**: FastAPI application (Python 3.11)
- **frontend**: React SPA behind Nginx
- **postgres**: PostgreSQL 17 with pgvector extension
- **qdrant**: Qdrant vector database
- **db_test**: Ephemeral test DB (`--profile test` only, port 5433)

**Key features**:
- Health checks for critical services
- Volume persistence for postgres and qdrant
- Auto-restart policies
- Only port 80 exposed — everything else internal to `mattin-network`
- Same origin for front and back → no CORS
- `DATABASE_PASSWORD` and `SECRET_KEY` enforced via `${VAR:?...}` — compose fails if missing

### docker/utilities/qdrant-standalone/

Isolated Qdrant + web UI for experimentation with the vector DB alone:

```bash
docker compose -f docker/utilities/qdrant-standalone/docker-compose.yaml up -d
```

**Ports**:
- Qdrant REST API: `6333:6333`
- Qdrant gRPC: `6334:6334`
- Web UI: `6335:6335`

## Building Images

### Backend Dockerfile

Located at `backend/Dockerfile`:

**Multi-stage build**:

```dockerfile
# Stage 1: Builder (install dependencies)
FROM python:3.11-slim AS builder
- Install Poetry
- Install dependencies (production only)

# Stage 2: Production
FROM python:3.11-slim
- Copy dependencies from builder
- Copy application code
- Run gunicorn server
```

**Build command**:

```bash
docker build -t mattin-backend:latest -f backend/Dockerfile .
```

**Features**:
- Poetry for dependency management
- Multi-stage for smaller image size
- Gunicorn WSGI server (8 workers)
- Health check on `GET /`

### Frontend Dockerfile

Located at `frontend/Dockerfile`:

**Multi-stage build**:

```dockerfile
# Stage 1: Builder (build React app)
FROM node:20-alpine AS builder
- Install dependencies (npm)
- Build production bundle (Vite)

# Stage 2: Production
FROM nginx:alpine
- Copy build from builder to nginx
- Configure nginx for SPA routing
```

**Build command**:

```bash
docker build -t mattin-frontend:latest -f frontend/Dockerfile .
```

**Features**:
- Node 20 for build
- Vite for bundling
- Nginx for serving static files
- SPA fallback routing

## Kubernetes

### Prerequisites

- Kubernetes 1.24+
- kubectl configured
- Helm 3.0+ (optional, for easier management)
- Persistent volume provisioner

### Architecture

```
┌─────────────────────────────────────────┐
│           Ingress Controller            │
│  (nginx-ingress / Traefik / ALB)        │
└─────────────────────────────────────────┘
                    │
        ┌───────────┴───────────┐
        │                       │
┌───────▼──────┐      ┌─────────▼──────┐
│   Frontend   │      │     Backend    │
│  Deployment  │      │   Deployment   │
│  (3 replicas)│      │  (5 replicas)  │
└──────────────┘      └────────────────┘
                              │
                    ┌─────────┴─────────┐
                    │                   │
          ┌─────────▼────┐    ┌─────────▼──────┐
          │  PostgreSQL  │    │     Qdrant     │
          │  StatefulSet │    │  StatefulSet   │
          │  (persistent)│    │  (persistent)  │
          └──────────────┘    └────────────────┘
```

### ConfigMap

Store configuration:

```yaml
apiVersion: v1
kind: ConfigMap
metadata:
  name: mattin-config
data:
  AICT_LOGIN: "OIDC"
  # One provider: ENTRA_* or OIDC_*, never both
  ENTRA_TENANT_ID: "00000000-0000-0000-0000-000000000000"
  ENTRA_CLIENT_ID: "your-client-id"
  VECTOR_DB_TYPE: "PGVECTOR"
  FRONTEND_URL: "https://mattin.your-domain.com"
```

The frontend container needs the `VITE_OIDC_*` variables at runtime (see [Frontend .env](#frontend-env)). The defaults that `docker-compose.yaml` takes from `OIDC_*` do not exist in Kubernetes, so set them all. In charts and manifests, omit `ENTRA_LEEWAY`, `ENTRA_VALIDATE_*`, `ENTRA_TOKEN_TYPE` and `ENTRA_API_VERSION` when they have no value: earlier backend images do not start with blank ones, which breaks a rollback.

### Secrets

Store sensitive data:

```bash
kubectl create secret generic mattin-secrets \
  --from-literal=DATABASE_PASSWORD=strong_password \
  --from-literal=SECRET_KEY=your-secret-key \
  --from-literal=OPENAI_API_KEY=sk-... \
  --from-literal=ANTHROPIC_API_KEY=sk-ant-...
```

### Backend Deployment

```yaml
apiVersion: apps/v1
kind: Deployment
metadata:
  name: mattin-backend
spec:
  replicas: 5
  strategy:
    type: Recreate   # stop the old pods first: no rolling update across database migrations
  selector:
    matchLabels:
      app: mattin-backend
  template:
    metadata:
      labels:
        app: mattin-backend
    spec:
      containers:
      - name: backend
        image: mattin-backend:latest
        ports:
        - containerPort: 8000
        env:
        - name: SQLALCHEMY_DATABASE_URI
          value: "postgresql://mattin:password@postgres:5432/mattin_ai"
        # The migrations run at startup and read these
        - name: DATABASE_HOST
          value: "postgres"
        - name: DATABASE_PORT
          value: "5432"
        - name: DATABASE_NAME
          value: "mattin_ai"
        - name: DATABASE_USER
          value: "mattin"
        - name: DATABASE_PASSWORD
          valueFrom:
            secretKeyRef:
              name: mattin-secrets
              key: DATABASE_PASSWORD
        - name: SECRET_KEY
          valueFrom:
            secretKeyRef:
              name: mattin-secrets
              key: SECRET_KEY
        resources:
          requests:
            memory: "512Mi"
            cpu: "500m"
          limits:
            memory: "1Gi"
            cpu: "1000m"
        startupProbe:          # allows up to 10 minutes for the migrations
          httpGet:
            path: /
            port: 8000
          periodSeconds: 10
          failureThreshold: 60
        readinessProbe:
          httpGet:
            path: /
            port: 8000
          periodSeconds: 10
        livenessProbe:
          httpGet:
            path: /
            port: 8000
          periodSeconds: 10
```

**Upgrading**: each backend pod runs the database migrations when it starts, and several starting at once can collide. For a release with migrations, back up the database, run `kubectl scale deployment mattin-backend --replicas=0`, change the image, scale to 1, wait until the pod is ready, and then scale to your number of replicas. The changelog says when a release needs this, for example [Upgrading and rolling back the database](../../CHANGELOG.md#upgrading-and-rolling-back-the-database).

### Frontend Deployment

```yaml
apiVersion: apps/v1
kind: Deployment
metadata:
  name: mattin-frontend
spec:
  replicas: 3
  selector:
    matchLabels:
      app: mattin-frontend
  template:
    metadata:
      labels:
        app: mattin-frontend
    spec:
      containers:
      - name: frontend
        image: mattin-frontend:latest
        ports:
        - containerPort: 80
        resources:
          requests:
            memory: "256Mi"
            cpu: "250m"
          limits:
            memory: "512Mi"
            cpu: "500m"
```

### PostgreSQL StatefulSet

```yaml
apiVersion: apps/v1
kind: StatefulSet
metadata:
  name: postgres
spec:
  serviceName: postgres
  replicas: 1
  selector:
    matchLabels:
      app: postgres
  template:
    metadata:
      labels:
        app: postgres
    spec:
      containers:
      - name: postgres
        image: pgvector/pgvector:pg17
        ports:
        - containerPort: 5432
        env:
        - name: POSTGRES_DB
          value: "mattin_ai"
        - name: POSTGRES_USER
          value: "mattin"
        - name: POSTGRES_PASSWORD
          valueFrom:
            secretKeyRef:
              name: mattin-secrets
              key: DATABASE_PASSWORD
        volumeMounts:
        - name: postgres-data
          mountPath: /var/lib/postgresql/data
  volumeClaimTemplates:
  - metadata:
      name: postgres-data
    spec:
      accessModes: [ "ReadWriteOnce" ]
      resources:
        requests:
          storage: 50Gi
```

### Ingress

```yaml
apiVersion: networking.k8s.io/v1
kind: Ingress
metadata:
  name: mattin-ingress
  annotations:
    cert-manager.io/cluster-issuer: "letsencrypt-prod"
spec:
  tls:
  - hosts:
    - mattin.your-domain.com
    - api.mattin.your-domain.com
    secretName: mattin-tls
  rules:
  - host: mattin.your-domain.com
    http:
      paths:
      - path: /
        pathType: Prefix
        backend:
          service:
            name: mattin-frontend
            port:
              number: 80
  - host: api.mattin.your-domain.com
    http:
      paths:
      - path: /
        pathType: Prefix
        backend:
          service:
            name: mattin-backend
            port:
              number: 8000
```

### Persistent Storage

**PostgreSQL**:
- StorageClass: SSD-backed (for performance)
- Size: 50GB minimum (100GB+ for production)
- Backup: Daily snapshots recommended

**File repositories**:
- StorageClass: Standard (cost-effective)
- Size: 100GB+ (depends on usage)
- Mount to backend pods at `/data/repositories`

## Environment Setup

### Backend .env

```bash
# Database
SQLALCHEMY_DATABASE_URI=postgresql://mattin:password@postgres:5432/mattin_ai

# Authentication
AICT_LOGIN=OIDC
SECRET_KEY=production-secret-key-256-bit
AICT_OMNIADMINS=admin@company.com

# Identity provider: Entra ID ...
ENTRA_TENANT_ID=your-tenant-guid
ENTRA_CLIENT_ID=your-client-id
# ... or a generic provider instead (never both)
# OIDC_ISSUER=https://idp.example.com/realms/mattin
# OIDC_CLIENT_ID=mattin-web

# LLM API Keys
OPENAI_API_KEY=sk-proj-...
ANTHROPIC_API_KEY=sk-ant-...

# Frontend URL
FRONTEND_URL=https://mattin.your-domain.com

# LangSmith (optional)
LANGCHAIN_TRACING_V2=true
LANGCHAIN_API_KEY=lsv2_pt_...
LANGCHAIN_PROJECT=mattin-production
```

### Frontend .env

```bash
VITE_API_BASE_URL=https://api.mattin.your-domain.com
VITE_OIDC_ENABLED=true
VITE_OIDC_PROVIDER=entra
VITE_OIDC_AUTHORITY=https://login.microsoftonline.com/{tenant-id}/v2.0
VITE_OIDC_CLIENT_ID=your-azure-client-id
```

The redirect address is always `<origin>/auth/success`; `VITE_OIDC_REDIRECT_URI` does not change it. Provider setup: [Authentication Guide](authentication.md#oidc-mode).

In Docker, put everything in `docker/.env`. With a generic provider, `VITE_OIDC_PROVIDER`, `VITE_OIDC_AUTHORITY` and `VITE_OIDC_CLIENT_ID` follow `OIDC_*` unless set. Set `VITE_OIDC_ENABLED=true` in all cases.

## Upgrading to the generic OIDC login

Entra deployments with normal settings need no change.

**Before upgrading**, check for values that now stop the backend. The container exits before running migrations and the error names the variable:

| Setting | Stops startup when |
|---------|--------------------|
| `OIDC_ISSUER` and `ENTRA_TENANT_ID` | Both are set |
| `ENTRA_TENANT_ID` | Not a GUID |
| `ENTRA_TENANT_ID`, `ENTRA_CLIENT_ID` / `OIDC_ISSUER`, `OIDC_CLIENT_ID` | Missing |
| `ENTRA_LEEWAY`, `OIDC_LEEWAY_SECONDS` (the one for your provider) | Not a whole number from 0 to 300 |
| `OIDC_ALLOW_INSECURE_HTTP` (both providers), `OIDC_REQUIRE_VERIFIED_EMAIL` (generic provider) | Not `true` or `false` |
| `OIDC_DISCOVERY_URL`, `OIDC_ISSUER` | `http` on a host that is not loopback, without `OIDC_ALLOW_INSECURE_HTTP=true` |
| `OIDC_ISSUER` | Has credentials, a query, a fragment or spaces |

**Rollback**: restore these together, as they were before the upgrade:

- `docker/.env`
- `IMAGE_TAG`
- `docker/docker-compose.yaml`

Keep `ENTRA_CLIENT_SECRET` defined: earlier versions need it. Earlier versions have no generic provider. This change adds no database migration, but other changes in the same release may; check the [CHANGELOG](../../CHANGELOG.md).

**Cached configuration**: nginx now serves `config.js` with `Cache-Control: no-store`, and the page requests `/config.js?v=2` to skip old cached copies. A proxy or CDN in front must not cache it.

## CI/CD

### Jenkinsfile

Located at root: `Jenkinsfile`

**Pipeline stages**:
1. **Checkout**: Clone repository
2. **Build**: Build Docker images
3. **Test**: Run unit tests, linters
4. **SonarQube**: Code quality analysis
5. **Push**: Push images to registry
6. **Deploy**: Deploy to staging/production

**Trigger**: On push to `main` branch

### SonarQube Integration

**Configuration**:
```properties
sonar.projectKey=mattin-ai
sonar.sources=backend,frontend/src
sonar.exclusions=**/node_modules/**,**/dist/**,**/*.test.ts
sonar.python.coverage.reportPaths=coverage.xml
sonar.typescript.lcov.reportPaths=frontend/coverage/lcov.info
```

**Run locally**:
```bash
sonar-scanner \
  -Dsonar.projectKey=mattin-ai \
  -Dsonar.sources=. \
  -Dsonar.host.url=http://sonarqube:9000 \
  -Dsonar.login=your-token
```

## Monitoring & Logging

### Health Checks

**Backend**: `GET /` (returns 200; it does not check the database)
```json
{
  "message": "IA Core Tools FastAPI Backend",
  "version": "2.0.0",
  "docs": { "internal": "/docs/internal", "public": "/docs/public" }
}
```

**Frontend**: `GET /` (returns 200)

### Logging

**Backend**: Structured JSON logs
```python
logger.info("Agent execution started", extra={
    "agent_id": 10,
    "user_id": 123
})
```

**Collection**: Use Fluentd, Logstash, or CloudWatch

### Metrics

**Prometheus metrics** (optional):
- Request count
- Response time
- Error rate
- Active connections

## Scaling

### Horizontal Scaling

**Backend**:
- Stateless design
- Scale replicas: `kubectl scale deployment mattin-backend --replicas=10`
- Load balanced via Kubernetes Service

**Frontend**:
- Static assets cached
- Scale replicas: `kubectl scale deployment mattin-frontend --replicas=5`

### Vertical Scaling

**Database**:
- Increase CPU/RAM for PostgreSQL pod
- Use read replicas for high read load

**Vector DB**:
- Scale Qdrant replicas for distributed search

## Security

### Production Checklist

- [ ] HTTPS enabled (TLS certificates via cert-manager)
- [ ] Strong `SECRET_KEY` (256-bit random)
- [ ] Database credentials rotated
- [ ] API keys stored in Kubernetes Secrets
- [ ] CORS configured restrictively
- [ ] Rate limiting enabled
- [ ] Security headers configured (nginx)
- [ ] Regular backups configured
- [ ] Monitoring and alerting active

### Network Policies

Restrict pod-to-pod communication:

```yaml
apiVersion: networking.k8s.io/v1
kind: NetworkPolicy
metadata:
  name: backend-policy
spec:
  podSelector:
    matchLabels:
      app: mattin-backend
  policyTypes:
  - Ingress
  - Egress
  ingress:
  - from:
    - podSelector:
        matchLabels:
          app: mattin-frontend
    ports:
    - protocol: TCP
      port: 8000
  egress:
  - to:
    - podSelector:
        matchLabels:
          app: postgres
    ports:
    - protocol: TCP
      port: 5432
```

## Troubleshooting

| Issue | Cause | Solution |
|-------|-------|----------|
| Backend won't start | Database connection failed | Check `SQLALCHEMY_DATABASE_URI`, ensure PostgreSQL is running |
| Backend won't start with `AICT_LOGIN=OIDC` | Invalid identity provider settings | The log names the variables. See [Authentication Guide](authentication.md#troubleshooting) |
| Frontend 502 error | Backend not ready | Check backend logs, verify health endpoint |
| Database connection timeout | Network issue | Check Kubernetes Service, DNS resolution |
| Out of memory | Insufficient resources | Increase memory limits in deployment |
| Slow performance | Under-provisioned | Scale replicas, increase CPU/RAM |

## See Also

- [Environment Variables](../reference/environment-variables.md) — Configuration reference
- [Authentication Guide](authentication.md) — OIDC setup for production
- [Backend Architecture](../architecture/backend.md) — Application structure
