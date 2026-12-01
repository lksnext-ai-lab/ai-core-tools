from unittest.mock import MagicMock


def test_health_returns_readiness_status():
    from fastapi.testclient import TestClient

    from db.database import get_db
    from main import app

    db = MagicMock()

    def override_get_db():
        yield db

    app.dependency_overrides[get_db] = override_get_db
    try:
        response = TestClient(app).get("/health")
    finally:
        app.dependency_overrides.pop(get_db, None)

    assert response.status_code == 200, response.text
    assert response.json() == {
        "status": "healthy",
        "database": "connected",
        "version": app.version,
    }
    db.execute.assert_called_once()
