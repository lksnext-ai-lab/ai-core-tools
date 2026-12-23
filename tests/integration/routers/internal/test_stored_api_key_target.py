"""The stored key of a service is only sent to the provider and URL it was saved for (real routes and DB)."""

import asyncio
from unittest.mock import patch

import pytest

from core.export_constants import PLACEHOLDER_API_KEY
from schemas.import_schemas import ConflictMode
from tests.factories import (
    AIServiceFactory,
    EmbeddingServiceFactory,
    SandboxServiceFactory,
    configure_factories,
)

pytestmark = pytest.mark.integration

STORED = "stored-secret-1234"  # pragma: allowlist secret
MASKED = "****1234"
URL = "https://service.example.com"
OTHER_URL = "https://attacker.example.com"

KINDS = {
    "ai": (AIServiceFactory, "OpenAI", "ai-services", "services.ai_service_service.AIServiceService"),
    "embedding": (EmbeddingServiceFactory, "OpenAI", "embedding-services",
                  "services.embedding_service_service.EmbeddingServiceService"),
    "sandbox": (SandboxServiceFactory, "opensandbox", "sandbox-services",
                "services.sandbox_service_service.SandboxServiceService"),
}


@pytest.fixture(params=[(kind, scope) for kind in KINDS for scope in ("app", "system")], ids="-".join)
def target(request, db, client, fake_app, owner_headers, admin_headers):
    """A stored service of each kind and scope, with the routes and headers that manage it."""
    kind, scope = request.param
    factory, provider, path, service_class = KINDS[kind]
    configure_factories(db)
    app = fake_app if scope == "app" else None
    service = factory(app=app, name="svc", provider=provider, api_key=STORED, endpoint=URL, description="model")
    db.flush()
    base = f"/internal/apps/{fake_app.app_id}/{path}" if app else f"/internal/admin/system-{path}"
    headers = owner_headers if app else admin_headers

    def body(api_key, url):
        return {"name": "svc", "provider": provider, "model_name": "model", "api_key": api_key, "base_url": url}

    def test_connection(api_key, url):
        """Response of the route, and the key the connection test ran with, if it ran."""
        used = []

        def probe(config):
            with pytest.raises(RuntimeError):
                asyncio.get_running_loop()  # a slow provider must not block the event loop
            used.append(config["api_key"])
            return {"status": "success", "message": "ok"}

        with patch(f"{service_class}.test_connection_with_config", side_effect=probe):
            response = client.post(f"{base}/test-connection?service_id={service.service_id}",
                                   json=body(api_key, url), headers=headers)
        assert response.status_code == 200, response.text
        return response.json(), used

    def save(api_key, url):
        send = client.post if app else client.put
        return send(f"{base}/{service.service_id}", json=body(api_key, url), headers=headers)

    service.run_test, service.save = test_connection, save
    return service


def test_connection_test_reuses_the_key_for_the_same_target(target):
    result, used = target.run_test(MASKED, URL)
    assert result["status"] == "success"
    assert used == [STORED]


@pytest.mark.parametrize("api_key", [MASKED, "", PLACEHOLDER_API_KEY])
def test_connection_test_never_sends_the_key_to_another_url(target, api_key):
    result, used = target.run_test(api_key, OTHER_URL)
    assert STORED not in used
    if api_key == MASKED:
        assert result["status"] == "error"
        assert "Enter the API key again" in result["message"]
        assert not used


def test_saving_another_url_needs_the_key_again(target, db):
    response = target.save(MASKED, OTHER_URL)
    assert response.status_code == 400, response.text
    assert "Enter the API key again" in response.json()["detail"]
    db.refresh(target)
    assert (target.api_key, target.endpoint) == (STORED, URL)

    assert target.save("new-key", OTHER_URL).status_code == 200
    db.refresh(target)
    assert (target.api_key, target.endpoint) == ("new-key", OTHER_URL)


def test_saving_the_same_url_keeps_the_key(target, db):
    assert target.save(MASKED, URL).status_code == 200
    db.refresh(target)
    assert target.api_key == STORED


@pytest.mark.parametrize("kind", ["ai", "embedding"])
@pytest.mark.parametrize("url,expected_key", [(URL, STORED), (OTHER_URL, PLACEHOLDER_API_KEY)])
def test_import_override_drops_the_key_when_the_url_changes(db, fake_app, kind, url, expected_key):
    from services.ai_service_export_service import AIServiceExportService
    from services.ai_service_import_service import AIServiceImportService
    from services.embedding_service_export_service import EmbeddingServiceExportService
    from services.embedding_service_import_service import EmbeddingServiceImportService

    configure_factories(db)
    service = KINDS[kind][0](app=fake_app, api_key=STORED, endpoint=URL, description="model")
    if kind == "ai":
        data = AIServiceExportService(db).export_ai_service(service.service_id, fake_app.app_id, 1)
        data.ai_service.endpoint = url
        summary = AIServiceImportService(db).import_ai_service(
            data, fake_app.app_id, conflict_mode=ConflictMode.OVERRIDE)
    else:
        data = EmbeddingServiceExportService(db).export_embedding_service(service.service_id, fake_app.app_id, 1)
        data.embedding_service.endpoint = url
        summary = EmbeddingServiceImportService(db).import_embedding_service(
            data, fake_app.app_id, conflict_mode=ConflictMode.OVERRIDE)

    db.refresh(service)
    assert (service.api_key, service.endpoint) == (expected_key, url)
    assert bool(summary.next_steps) == (expected_key != STORED)
