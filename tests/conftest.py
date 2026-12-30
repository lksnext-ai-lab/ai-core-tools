"""
Shared pytest fixtures for Mattin AI test suite.

Architecture:
  - test_engine  (session-scoped): creates the test DB schema once per session
  - db           (function-scoped): per-test session with connection-level rollback
  - client       (function-scoped): FastAPI TestClient with get_db overridden
  - fake_user / fake_app / fake_agent: convenience fixtures for common entities
  - auth_headers : Bearer token for fake_user minted directly via mint_access_token (LOCAL issuer)

Transaction isolation strategy:
  Each test gets a fresh connection with an explicit BEGIN. The Session is created
  with join_transaction_mode="create_savepoint" so that service-level session.commit()
  calls emit SAVEPOINT / RELEASE SAVEPOINT rather than committing to the DB.
  After the test, connection.rollback() undoes ALL changes — nothing persists between tests.

  Note: Session(bind=connection) uses the SA 2.x deprecated `bind` kwarg, which
  remains functional in 2.x and is the standard pattern for this use-case.
  It will be replaced with the SA 3.0 API when that version is adopted.
"""

import atexit
import os
import shutil
import sys
import tempfile
from pathlib import Path
import pytest
from sqlalchemy import create_engine, text
from sqlalchemy.orm import Session

# Ensure backend/ is on sys.path so that imports like `from models.xxx` work
# regardless of how pytest is invoked.
_backend_dir = str(Path(__file__).resolve().parent.parent / "backend")
if _backend_dir not in sys.path:
    sys.path.insert(0, _backend_dir)
from fastapi.testclient import TestClient

# ---------------------------------------------------------------------------
# Belt-and-suspenders env defaults
#
# pytest.ini is the active config file (it takes precedence over pyproject.toml),
# so the pytest-env `env=` block lives in pytest.ini.  These setdefault calls are
# a fallback so that running a single file directly (e.g. `python -m pytest
# tests/unit/...`) without pytest-env loaded never aborts at collection time with
# "SECRET_KEY not set".  An explicitly-set shell value always wins.
# ---------------------------------------------------------------------------
os.environ.setdefault("SECRET_KEY", "test-secret-key-32chars-minimum-ok")
os.environ.setdefault("AICT_LOGIN", "LOCAL")
os.environ.setdefault("AICT_OMNIADMINS", "admin@test.com")
os.environ.setdefault("AICT_MODE", "SELF-HOSTED")
os.environ.setdefault("FRONTEND_URL", "http://localhost:5173")
# The `client` fixture reruns the full app lifespan (incl. omniadmin_bootstrap) on every
# test. bootstrap_omniadmins provisions AICT_OMNIADMINS via its own real, auto-committing
# SessionLocal() -- a separate connection from the `db` fixture's rolled-back outer
# transaction. Several tests' `admin_headers` fixtures monkeypatch AICT_OMNIADMINS to
# fake_user's email (already flushed-but-uncommitted in the `db` session); bootstrap's
# separate session then tries to INSERT that same email and blocks waiting for the `db`
# session's transaction to finish -- which can't happen until the test body runs, which
# can't start until `client` setup (running bootstrap) finishes. Disabling the default
# here avoids that deadlock; tests that exercise bootstrap_omniadmins directly already
# monkeypatch this flag to "true" themselves (see test_local_auth_provisioning.py).
#
# GENERAL RULE: any future lifespan hook that performs its own DB write (own
# SessionLocal(), separate from the `db` fixture's rolled-back transaction) needs the
# same treatment: either an opt-out env var handled here, or a `monkeypatch` no-op in the
# `client` fixture below (see `seed_system_skills` for the latter pattern). Otherwise it
# both (a) leaks real, never-rolled-back rows into the shared test DB for the rest of the
# whole pytest session, and (b) can deadlock outright if a `db`-fixture test ever flushes
# (uncommitted) a row that collides with a unique constraint the lifespan write also
# targets -- the lifespan's separate connection blocks on that index until the `db`
# transaction completes, which can't happen until the test body (blocked on `client`
# setup) runs.
os.environ.setdefault("AUTH_BOOTSTRAP_OMNIADMINS", "false")
# Same for the HITL expiry sweeper: it reads and resolves approvals with its own sessions.
os.environ.setdefault("HITL_EXPIRY_SWEEPER_ENABLED", "false")
# Same for the file cleanup sweep: it also deletes old files under the developer's real TMP_BASE_FOLDER.
os.environ.setdefault("TMP_CLEANUP_ENABLED", "false")

# ---------------------------------------------------------------------------
# Helpers
# ---------------------------------------------------------------------------

# IMPORTANT: Always use a dedicated test database, never the dev/prod one.
# Use TEST_DATABASE_URL env var to override; SQLALCHEMY_DATABASE_URI is intentionally
# ignored here to prevent tests from accidentally destroying the dev database.
TEST_DATABASE_URL = os.environ.get(
    "TEST_DATABASE_URL",
    "postgresql://test_user:test_pass@localhost:5433/test_db",
)


def _validate_test_db_url(url: str) -> None:
    """Fail fast if TEST_DATABASE_URL points to a dev/prod database."""
    _FORBIDDEN_PATTERNS = [("mattin_ai", "dev DB name"), ("iacore", "dev DB name")]
    if ":5432/" in url and ":5433" not in url:
        raise RuntimeError(
            f"SAFETY: TEST_DATABASE_URL uses port 5432 (dev/prod). "
            f"Expected test DB on port 5433.\n  TEST_DATABASE_URL = {url}"
        )
    for pattern, reason in _FORBIDDEN_PATTERNS:
        if pattern in url:
            raise RuntimeError(
                f"SAFETY: TEST_DATABASE_URL contains '{pattern}' ({reason}). "
                f"Refusing to run tests.\n  TEST_DATABASE_URL = {url}"
            )


_validate_test_db_url(TEST_DATABASE_URL)

# SAFETY: Force SQLALCHEMY_DATABASE_URI to test DB BEFORE any backend import.
# This prevents database.py's module-level engine from connecting to dev DB
# when backend.main is imported by the test client fixture.
os.environ["SQLALCHEMY_DATABASE_URI"] = TEST_DATABASE_URL

# SAFETY: Force the file storage to an empty temporary folder BEFORE any backend import (modules
# resolve it at load time, and load_dotenv() does not override it). Ids of the test DB also exist
# in the dev DB, so with the developer's own folders the tests would delete real files.
_TEST_STORAGE = tempfile.mkdtemp(prefix="mattin-test-storage-")
atexit.register(shutil.rmtree, _TEST_STORAGE, ignore_errors=True)
for _variable, _name in (("REPO_BASE_FOLDER", "repositories"), ("TMP_BASE_FOLDER", "tmp")):
    os.environ[_variable] = os.path.join(_TEST_STORAGE, _name)
    os.mkdir(os.environ[_variable])


# ---------------------------------------------------------------------------
# Database fixtures
# ---------------------------------------------------------------------------


@pytest.fixture(scope="session")
def test_engine():
    """
    Create a SQLAlchemy engine pointing to the test DB and set up the schema.
    Runs once for the entire pytest session.
    Schema is created via Base.metadata.create_all (faster than alembic for tests).
    """
    # Import models so SQLAlchemy registers them with Base.metadata
    import models  # noqa: F401 — registers all ORM models
    from db.database import Base

    engine = create_engine(
        TEST_DATABASE_URL,
        pool_size=5,
        max_overflow=2,
        pool_pre_ping=True,
        echo=False,
    )

    # Runtime safety check: verify we connected to the test DB, not dev/prod.
    # Accepts the shared `test_db`/`mattin_test_temp` names plus any `test_db_*` variant
    # (e.g. `test_db_hotfix`) used to isolate a branch's test run from concurrent CI/dev
    # runs against the shared test DB server on :5433.
    with engine.connect() as conn:
        db_name = conn.execute(text("SELECT current_database()")).scalar()
        assert db_name in ("test_db", "mattin_test_temp") or db_name.startswith("test_db_"), (
            f"SAFETY: test_engine connected to '{db_name}' instead of test database. "
            f"Aborting to prevent data loss."
        )

    Base.metadata.create_all(bind=engine)

    # a2a-sdk tables (a2a_tasks/a2a_task_events/a2a_task_versions) are NOT part of
    # Mattin's Base.metadata (AD-2) -- the a2a001 Alembic migration creates them for
    # real, but this fixture builds the schema via create_all, not Alembic, so they
    # need their own create_all against the registry that is the schema source of
    # truth. get_sdk_metadata() also guarantees the three model classes have been
    # declared (they are memoized, so this is safe to call once per session).
    # The Mattin-owned ix_a2a_tasks_last_updated index (not part of the SDK mixins;
    # see a2a001's upgrade()) is declared ON the registry's `a2a_tasks` model itself
    # (sdk_models.get_sdk_models()), so create_all below creates it too -- no
    # second, ad-hoc declaration here.
    from services.a2a_server.sdk_models import get_sdk_metadata

    sdk_metadata = get_sdk_metadata()
    sdk_metadata.create_all(bind=engine)

    yield engine

    sdk_metadata.drop_all(bind=engine)
    Base.metadata.drop_all(bind=engine)
    engine.dispose()


@pytest.fixture
def db(test_engine):
    """
    Per-test database session with automatic rollback after each test.

    Uses a connection-level transaction so that service commits (session.commit())
    only emit SAVEPOINTs. The outer BEGIN is rolled back unconditionally at teardown,
    leaving the DB in the same state as before the test.
    """
    connection = test_engine.connect()
    transaction = connection.begin()

    # SA 2.x: bind= is deprecated but functional; join_transaction_mode ensures
    # session.commit() uses SAVEPOINTs within our outer transaction.
    session = Session(  # noqa: SA20-deprecated-bind
        bind=connection,
        join_transaction_mode="create_savepoint",
        autocommit=False,
        autoflush=True,
    )

    yield session

    session.close()
    transaction.rollback()
    connection.close()


@pytest.fixture
def client(db, monkeypatch):
    """
    FastAPI TestClient with the get_db dependency overridden to use the test session.

    All HTTP requests made through this client will share the same test DB session,
    making test-inserted data visible to the app without committing to the real DB.
    """
    from main import app
    from db.database import get_db

    # `TestClient(app)` runs the FULL real lifespan on every test that uses this fixture,
    # including `backend/main.py`'s unconditional `seed_system_skills(...)` call. That
    # seeder opens its own `SessionLocal()` -- a separate connection/transaction from this
    # fixture's `db`, so its commit of the curated system skills is invisible to the `db`
    # fixture's rollback-based cleanup and persists as REAL rows for the rest of the whole
    # pytest session (leaking into unrelated tests' exact-count assertions), and can
    # deadlock outright against an uncommitted same-named `db`-fixture row (see the
    # `AUTH_BOOTSTRAP_OMNIADMINS` note above for the identical hazard class). No-op it here;
    # `services/system_skills_seeder.py`'s own dedicated tests (`test_system_skills_seeder.py`,
    # `test_curated_skill_packages_ac33.py`) call `seed_system_skills` directly (bound at
    # module-import time in those test modules), so they are unaffected by this patch --
    # only the lifespan's own late, function-local `from services.system_skills_seeder
    # import seed_system_skills` re-read picks it up.
    import services.system_skills_seeder as _seeder
    monkeypatch.setattr(_seeder, "seed_system_skills", lambda _db: None)

    def override_get_db():
        yield db

    app.dependency_overrides[get_db] = override_get_db

    with TestClient(app, raise_server_exceptions=True) as test_client:
        yield test_client

    app.dependency_overrides.pop(get_db, None)


# ---------------------------------------------------------------------------
# Entity fixtures
# ---------------------------------------------------------------------------


@pytest.fixture
def fake_user(db):
    """A persisted (but not committed to real DB) test User."""
    from models.user import User

    user = User(
        email="testuser@mattin-test.com",
        name="Test User",
        is_active=True,
        platform_role="editor",
    )
    db.add(user)
    db.flush()  # assigns user_id without committing the outer transaction
    return user


@pytest.fixture
def fake_app(db, fake_user):
    """A test App owned by fake_user."""
    from models.app import App

    app_obj = App(
        name="Test Workspace",
        slug="test-workspace-fixture",
        owner_id=fake_user.user_id,
        agent_rate_limit=0,
        max_file_size_mb=10,
    )
    db.add(app_obj)
    db.flush()
    return app_obj


@pytest.fixture
def fake_ai_service(db, fake_app):
    """A test AIService (OpenAI provider) linked to fake_app."""
    from models.ai_service import AIService

    svc = AIService(
        name="Test OpenAI Service",
        provider="OpenAI",
        api_key="sk-test-key",  # pragma: allowlist secret
        app_id=fake_app.app_id,
    )
    db.add(svc)
    db.flush()
    return svc


@pytest.fixture
def fake_embedding_service(db, fake_app):
    """A test EmbeddingService linked to fake_app (required by agents with memory)."""
    from models.embedding_service import EmbeddingService

    svc = EmbeddingService(name="Test Embedding Service", provider="OpenAI", app_id=fake_app.app_id)
    db.add(svc)
    db.flush()
    return svc


@pytest.fixture
def fake_agent(db, fake_app, fake_ai_service):
    """A minimal test Agent in fake_app."""
    from models.agent import Agent

    agent = Agent(
        name="Test Agent",
        description="Agent for testing",
        system_prompt="You are a helpful test assistant.",
        app_id=fake_app.app_id,
        service_id=fake_ai_service.service_id,
        has_memory=False,
        temperature=0.7,
    )
    db.add(agent)
    db.flush()
    return agent


@pytest.fixture
def fake_api_key(db, fake_app, fake_user):
    """An active APIKey for fake_app."""
    from datetime import datetime
    from tests.factories import build_api_key

    key = build_api_key(
        "test-api-key-for-integration-tests-only",  # pragma: allowlist secret
        name="Test API Key",
        app_id=fake_app.app_id,
        user_id=fake_user.user_id,
        is_active=True,
        created_at=datetime.now(),
    )
    db.add(key)
    db.flush()
    return key


# ---------------------------------------------------------------------------
# Auth fixtures
# ---------------------------------------------------------------------------


@pytest.fixture
def auth_headers(fake_user, db):
    """
    Bearer token headers for fake_user minted directly via mint_access_token (LOCAL issuer).

    The token is signed with the LOCAL issuer/audience so get_current_user_local
    accepts it.  Because fake_user is db.flush()-ed before this fixture runs,
    the DB lookup in get_current_user_local will find the user.

    Using a Bearer header (not a cookie) means the enforce_csrf dependency is a
    NO-OP, so existing mutating integration tests work without CSRF headers.
    """
    from utils.local_auth_tokens import mint_access_token

    db.flush()
    token, _ = mint_access_token(fake_user.user_id, fake_user.email, fake_user.name)
    return {"Authorization": f"Bearer {token}"}


@pytest.fixture
def owner_headers(fake_user, fake_app, db):
    """
    Auth headers for fake_user who is the owner of fake_app.
    Ensures the AppCollaborator OWNER record exists so RBAC checks pass.
    Token is minted directly via mint_access_token (LOCAL issuer) — no HTTP round-trip.
    """
    from models.app_collaborator import AppCollaborator, CollaborationRole, CollaborationStatus
    from utils.local_auth_tokens import mint_access_token
    from datetime import datetime

    collab = AppCollaborator(
        app_id=fake_app.app_id,
        user_id=fake_user.user_id,
        role=CollaborationRole.OWNER,
        invited_by=fake_user.user_id,
        status=CollaborationStatus.ACCEPTED,
        accepted_at=datetime.now(),
    )
    db.add(collab)
    db.flush()

    token, _ = mint_access_token(fake_user.user_id, fake_user.email, fake_user.name)
    return {"Authorization": f"Bearer {token}"}


# ---------------------------------------------------------------------------
# Domain / Crawl fixtures
# ---------------------------------------------------------------------------


@pytest.fixture
def fake_silo(db, fake_app):
    """A test Silo linked to fake_app (for domain tests)."""
    from models.silo import Silo

    silo = Silo(
        name="Test Domain Silo",
        description="Silo for domain testing",
        silo_type="DOMAIN",
        app_id=fake_app.app_id,
    )
    db.add(silo)
    db.flush()
    return silo


@pytest.fixture
def fake_domain(db, fake_app, fake_silo):
    """A test Domain with an associated CrawlPolicy (inactive default)."""
    from models.domain import Domain
    from models.crawl_policy import CrawlPolicy
    from datetime import datetime

    domain = Domain(
        name="Test Domain",
        description="Domain for testing",
        base_url="https://example.com",
        content_tag="body",
        app_id=fake_app.app_id,
        silo_id=fake_silo.silo_id,
        create_date=datetime.now(),
    )
    db.add(domain)
    db.flush()

    # Create default inactive crawl policy
    policy = CrawlPolicy(
        domain_id=domain.domain_id,
        seed_url="https://example.com",
        manual_urls=[],
        max_depth=2,
        include_globs=[],
        exclude_globs=[],
        rate_limit_rps=1.0,
        refresh_interval_hours=168,
        respect_robots_txt=True,
        is_active=False,
        created_at=datetime.now(),
        updated_at=datetime.now(),
    )
    db.add(policy)
    db.flush()
    return domain


# ---------------------------------------------------------------------------
# Auto-markers
# ---------------------------------------------------------------------------


def pytest_collection_modifyitems(config, items):
    """Auto-apply 'unit' / 'integration' markers based on test file location."""
    for item in items:
        path = str(item.fspath)
        if "/integration/" in path or "\\integration\\" in path:
            item.add_marker(pytest.mark.integration)
        elif "/unit/" in path or "\\unit\\" in path:
            item.add_marker(pytest.mark.unit)
