"""An administratively blocked app (``App.is_admin_blocked``) runs and exposes nothing.

Covers the paths that do not go through ``resolve_user_app_role``: the agent execution core
(every chat, streaming, approval-resume and scheduled turn goes through ``_prepare_turn``), OCR,
and the marketplace (catalog, detail, starters, ratings, conversations, chat and files), including
the published scheduled-task tab. The scheduled runner itself is covered in
``tests/unit/scheduling/test_periodic_agent_task.py``.
"""

import re
from unittest.mock import MagicMock, patch

import pytest
from fastapi import HTTPException
from models.ocr_agent import OCRAgent
from services.agent_execution_service import (
    AgentExecutionService,
    finish_if_agent_unavailable,
)
from sqlalchemy.dialects import postgresql
from sqlalchemy.orm import Query, Session
from utils.app_block import (
    APP_ADMIN_BLOCKED_CODE,
    AppAdminBlockedError,
    app_not_blocked_clause,
    ensure_app_not_blocked,
    is_app_blocked,
)


def _db_returning(flag):
    db = MagicMock()
    db.query.return_value.filter.return_value.scalar.return_value = flag
    return db


# --- helpers ------------------------------------------------------------------------------------


@pytest.mark.parametrize(
    ("flag", "expected"),
    [
        pytest.param(True, True, id="blocked"),
        pytest.param(False, False, id="not-blocked"),
        pytest.param(None, False, id="missing-app"),
        pytest.param(MagicMock(), False, id="mock-is-not-truthy-blocked"),
    ],
)
def test_is_app_blocked_only_on_an_explicit_true(flag, expected):
    assert is_app_blocked(_db_returning(flag), 3) is expected


def test_ensure_app_not_blocked_raises_403_with_the_shared_code():
    db = _db_returning(True)
    with pytest.raises(AppAdminBlockedError) as exc_info:
        ensure_app_not_blocked(db, 3)
    assert exc_info.value.status_code == 403
    assert exc_info.value.detail["code"] == APP_ADMIN_BLOCKED_CODE
    assert APP_ADMIN_BLOCKED_CODE == "APP_ADMIN_BLOCKED"


def test_ensure_app_not_blocked_passes_for_an_active_app():
    ensure_app_not_blocked(_db_returning(False), 3)


def test_not_blocked_clause_is_a_correlated_not_exists():
    from models.agent import Agent

    sql = str(app_not_blocked_clause(Agent.app_id).compile(dialect=postgresql.dialect()))
    assert "NOT (EXISTS" in sql
    assert "is_admin_blocked IS true" in sql


# --- agent execution core -----------------------------------------------------------------------


def _service_with_agent(agent):
    svc = AgentExecutionService.__new__(AgentExecutionService)
    svc.agent_service = MagicMock()
    svc.agent_service.get_agent.return_value = agent
    svc.session_service = MagicMock()
    svc.agent_execution_repo = MagicMock()
    return svc


def _agent():
    agent = MagicMock()
    agent.app_id = 3
    agent.is_internal_chat = False
    agent.is_frozen = False
    return agent


@pytest.mark.asyncio
async def test_a_turn_of_a_blocked_app_stops_before_loading_the_agent_graph():
    svc = _service_with_agent(_agent())
    with (
        patch("services.agent_execution_service.ensure_app_not_blocked", side_effect=AppAdminBlockedError()) as guard,
        pytest.raises(AppAdminBlockedError),
    ):
        await svc._prepare_turn(
            agent_id=11, message="hi", file_references=None, search_params=None,
            user_context={"user_id": 1}, conversation_id=None, db=MagicMock(),
        )
    assert guard.call_args.args[1] == 3
    svc.agent_execution_repo.get_agent_with_relationships.assert_not_called()


@pytest.mark.asyncio
async def test_ocr_of_a_blocked_app_is_refused():
    agent = MagicMock(spec=OCRAgent)
    agent.app_id = 3
    svc = _service_with_agent(agent)
    pdf = MagicMock()
    pdf.filename = "doc.pdf"
    with (
        patch("services.agent_execution_service.ensure_app_not_blocked", side_effect=AppAdminBlockedError()),
        pytest.raises(AppAdminBlockedError),
    ):
        await svc.execute_agent_ocr(agent_id=11, pdf_file=pdf, user_context={}, db=MagicMock())


def test_a_resume_refused_by_the_block_cancels_the_approval_instead_of_retrying_forever():
    db = MagicMock()
    with patch("services.agent_execution_service.approvals.finish") as finish:
        assert finish_if_agent_unavailable(db, "approval-1", AppAdminBlockedError()) is True
    assert finish.call_args.args[:2] == (db, "approval-1")


def test_other_http_errors_still_release_the_approval():
    assert finish_if_agent_unavailable(MagicMock(), "approval-1", HTTPException(status_code=500)) is False


# --- marketplace queries ------------------------------------------------------------------------


@pytest.fixture
def captured_sql(monkeypatch):
    """Build the real ORM queries on an unbound session and record their SQL instead of running them."""
    statements = []

    def record(result):
        def terminal(self, *args, **kwargs):
            statements.append(str(self.statement.compile(dialect=postgresql.dialect())))
            return result
        return terminal

    monkeypatch.setattr(Query, "first", record(None))
    monkeypatch.setattr(Query, "one_or_none", record(None))
    monkeypatch.setattr(Query, "all", record([]))
    monkeypatch.setattr(Query, "count", record(0))
    return statements


_BLOCK_FILTERS = ("is_admin_blocked IS false", "NOT (EXISTS")


def _filters_blocked_apps(sql: str) -> bool:
    """True when the WHERE part filters on the block flag.

    Only the text after the first WHERE counts: a query that selects ``App`` (or joinedloads
    ``Agent.app``) already names ``is_admin_blocked`` in its column list without filtering on it.
    """
    parts = re.split(r"\sWHERE\s", sql, maxsplit=1)
    return len(parts) == 2 and any(token in parts[1] for token in _BLOCK_FILTERS)


def _all_filter_blocked_apps(statements):
    assert statements, "no query was executed"
    for sql in statements:
        assert _filters_blocked_apps(sql), sql


def test_the_sql_check_rejects_a_query_that_only_selects_the_flag():
    """Control: the assertion above must fail for a query that selects App but does not filter on it."""
    from models.agent import Agent
    from sqlalchemy.orm import joinedload

    query = Session().query(Agent).options(joinedload(Agent.app)).filter(Agent.agent_id == 11).limit(1)
    sql = str(query.statement.compile(dialect=postgresql.dialect()))
    assert "is_admin_blocked" in sql
    assert not _filters_blocked_apps(sql)


def test_marketplace_user_apps_exclude_blocked_apps(captured_sql):
    from services.marketplace_service import MarketplaceService

    assert MarketplaceService._get_user_app_ids(Session(), user_id=5) == set()
    _all_filter_blocked_apps(captured_sql)


def test_marketplace_catalog_hides_agents_of_blocked_apps(captured_sql):
    from services.marketplace_service import MarketplaceService

    MarketplaceService.get_marketplace_catalog(Session(), user_id=5)
    _all_filter_blocked_apps(captured_sql)


@pytest.mark.parametrize(
    "call",
    [
        pytest.param(lambda s, db: s.get_marketplace_agent_detail(db, agent_id=11, user_id=5), id="detail"),
        pytest.param(lambda s, db: s.get_agent_conversation_starters(db, agent_id=11), id="starters"),
        pytest.param(lambda s, db: s.get_user_rating(db, agent_id=11, user_id=5), id="my-rating"),
        pytest.param(lambda s, db: s.get_marketplace_conversations(db, user_id=5), id="conversations"),
    ],
)
def test_marketplace_reads_ignore_blocked_apps(captured_sql, call):
    from services.marketplace_service import MarketplaceService

    call(MarketplaceService, Session())
    _all_filter_blocked_apps(captured_sql)


@pytest.mark.parametrize(
    "call",
    [
        pytest.param(
            lambda s, db: s.create_marketplace_conversation(db, agent_id=11, user_id=5), id="start-conversation"
        ),
        pytest.param(lambda s, db: s.rate_agent(db, agent_id=11, user_id=5, rating=4), id="rate"),
    ],
)
def test_marketplace_writes_treat_a_blocked_app_as_missing(captured_sql, call):
    from services.marketplace_service import MarketplaceService

    with pytest.raises(ValueError):
        call(MarketplaceService, Session())
    _all_filter_blocked_apps(captured_sql)


def test_marketplace_scheduled_tasks_of_blocked_apps_are_hidden(captured_sql):
    from services.scheduled_task_marketplace_service import (
        ScheduledTaskMarketplaceService,
    )

    market = ScheduledTaskMarketplaceService(Session(), user_id=5)
    market.catalog(search=None, my_apps_only=False, page=1, page_size=20)
    assert market.get(7) is None
    _all_filter_blocked_apps(captured_sql)


# --- marketplace router (chat, files, history) --------------------------------------------------


def test_marketplace_agent_of_a_blocked_app_is_unavailable_for_chat_and_files():
    from routers.internal import marketplace as router

    agent = MagicMock(app_id=3)
    with (
        patch.object(router.AgentService, "get_agent", return_value=agent),
        patch.object(router, "is_app_blocked", return_value=True),
        pytest.raises(HTTPException) as exc_info,
    ):
        router._get_agent_or_404(MagicMock(), 11)
    assert exc_info.value.status_code == 403
    assert exc_info.value.detail == router.AGENT_UNAVAILABLE


def test_marketplace_agent_of_an_active_app_is_returned():
    from routers.internal import marketplace as router

    agent = MagicMock(app_id=3)
    with (
        patch.object(router.AgentService, "get_agent", return_value=agent),
        patch.object(router, "is_app_blocked", return_value=False),
    ):
        assert router._get_agent_or_404(MagicMock(), 11) is agent
