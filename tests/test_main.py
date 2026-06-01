import pytest
from unittest.mock import AsyncMock, patch, MagicMock
from httpx import AsyncClient, ASGITransport
import app.main as main_module


@pytest.fixture(autouse=True)
def use_memory_db(monkeypatch):
    monkeypatch.setattr(main_module, "DB_PATH", ":memory:")


@pytest.fixture
def anyio_backend():
    return "asyncio"


@pytest.fixture
async def ac():
    from app.main import app
    async with AsyncClient(transport=ASGITransport(app=app), base_url="http://test") as client:
        yield client


@pytest.mark.anyio
async def test_health(ac):
    r = await ac.get("/health")
    assert r.status_code == 200
    assert r.json() == {"status": "ok"}


@pytest.mark.anyio
async def test_sessions_empty(ac):
    r = await ac.get("/sessions")
    assert r.status_code == 200
    assert r.json() == []


@pytest.mark.anyio
async def test_webhook_non_issue_event_ignored(ac):
    r = await ac.post(
        "/webhook/github",
        json={"action": "opened"},
        headers={"X-GitHub-Event": "pull_request"},
    )
    assert r.status_code == 200
    assert r.json() == {"ok": True}


@pytest.mark.anyio
async def test_webhook_issue_opened_triggers_fix(ac):
    payload = {
        "action": "opened",
        "issue": {"number": 1, "title": "Fix bug", "body": "It crashes."},
        "repository": {"full_name": "org/repo"},
    }
    with patch("app.main.fix_issue", new=AsyncMock()):
        r = await ac.post(
            "/webhook/github",
            json=payload,
            headers={"X-GitHub-Event": "issues"},
        )
    assert r.status_code == 200
    assert r.json() == {"ok": True}


@pytest.mark.anyio
async def test_webhook_issue_not_opened_ignored(ac):
    payload = {
        "action": "closed",
        "issue": {"number": 1, "title": "Fix bug", "body": ""},
        "repository": {"full_name": "org/repo"},
    }
    with patch("app.main.fix_issue", new=AsyncMock()) as mock_fix:
        await ac.post(
            "/webhook/github",
            json=payload,
            headers={"X-GitHub-Event": "issues"},
        )
        mock_fix.assert_not_called()


@pytest.mark.anyio
async def test_trigger_fix_missing_repo(ac, monkeypatch):
    monkeypatch.setattr(main_module, "TARGET_REPO", "")
    r = await ac.post("/fix/1")
    assert r.status_code == 400


@pytest.mark.anyio
async def test_trigger_fix_issue_not_found(ac, monkeypatch):
    monkeypatch.setattr(main_module, "TARGET_REPO", "org/repo")
    mock_response = MagicMock()
    mock_response.status_code = 404
    mock_response.raise_for_status = MagicMock()

    with patch("httpx.AsyncClient.get", new=AsyncMock(return_value=mock_response)):
        r = await ac.post("/fix/99")
    assert r.status_code == 404
