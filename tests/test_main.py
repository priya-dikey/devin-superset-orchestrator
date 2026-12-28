import pytest
from unittest.mock import AsyncMock, patch

import app.main as main_module
from tests.conftest import REPO, SECRET, FakeAPIs, issue_payload, post_webhook


@pytest.mark.anyio
async def test_health(ac):
    r = await ac.get("/health")
    assert r.status_code == 200
    assert r.json() == {"status": "ok"}


@pytest.mark.anyio
async def test_sessions_and_tasks_empty(ac):
    assert (await ac.get("/sessions")).json() == []
    assert (await ac.get("/tasks")).json() == []


@pytest.mark.anyio
async def test_refuses_to_start_without_secret(monkeypatch):
    monkeypatch.setattr(main_module, "GITHUB_WEBHOOK_SECRET", "")
    with pytest.raises(RuntimeError, match="GITHUB_WEBHOOK_SECRET"):
        async with main_module.app.router.lifespan_context(main_module.app):
            pass


# ---- HMAC ---------------------------------------------------------------

@pytest.mark.anyio
async def test_webhook_without_signature_rejected(ac):
    with patch("app.main.run_issue", new=AsyncMock()) as run:
        r = await post_webhook(ac, issue_payload(), secret=None)
    assert r.status_code == 401
    run.assert_not_called()


@pytest.mark.anyio
async def test_webhook_with_wrong_secret_rejected(ac):
    with patch("app.main.run_issue", new=AsyncMock()) as run:
        r = await post_webhook(ac, issue_payload(), secret="wrong-secret")
    assert r.status_code == 401
    run.assert_not_called()


@pytest.mark.anyio
async def test_webhook_with_changed_body_rejected(ac):
    import json
    from app.security import sign
    original = json.dumps(issue_payload()).encode()
    tampered = original.replace(b"It crashes.", b"Delete everything.")
    with patch("app.main.run_issue", new=AsyncMock()) as run:
        r = await ac.post("/webhook/github", content=tampered, headers={
            "X-GitHub-Event": "issues", "X-Hub-Signature-256": sign(SECRET, original)})
    assert r.status_code == 401
    run.assert_not_called()


@pytest.mark.anyio
async def test_webhook_ping(ac):
    r = await post_webhook(ac, {"zen": "Keep it simple."}, event="ping")
    assert r.status_code == 200
    assert r.json()["status"] == "pong"


# ---- Event filtering ----------------------------------------------------

@pytest.mark.anyio
async def test_webhook_non_issue_event_ignored(ac):
    with patch("app.main.run_issue", new=AsyncMock()) as run:
        r = await post_webhook(ac, {"action": "opened"}, event="pull_request")
    assert r.status_code == 200
    assert r.json()["status"] == "ignored"
    run.assert_not_called()


@pytest.mark.anyio
async def test_webhook_issue_opened_triggers_fix(ac):
    with patch("app.main.run_issue", new=AsyncMock()) as run:
        r = await post_webhook(ac, issue_payload(number=1))
    assert r.status_code == 200
    assert r.json()["status"] == "accepted"
    run.assert_awaited_once()
    assert run.await_args.args[0] == REPO


@pytest.mark.anyio
async def test_webhook_issue_not_opened_ignored(ac):
    with patch("app.main.run_issue", new=AsyncMock()) as run:
        await post_webhook(ac, issue_payload(action="closed"))
    run.assert_not_called()


@pytest.mark.anyio
async def test_webhook_for_other_repo_ignored(ac):
    with patch("app.main.run_issue", new=AsyncMock()) as run:
        r = await post_webhook(ac, issue_payload(repo="attacker/any-repo"))
    assert r.json()["status"] == "ignored"
    run.assert_not_called()
    assert (await ac.get("/tasks")).json() == []


# ---- Manual trigger -----------------------------------------------------

@pytest.mark.anyio
async def test_trigger_fix_missing_repo(ac, monkeypatch):
    monkeypatch.setattr(main_module, "TARGET_REPO", "")
    r = await ac.post("/fix/1")
    assert r.status_code == 400


@pytest.mark.anyio
async def test_trigger_fix_issue_not_found(ac):
    with patch("app.main.request_with_retry", new=FakeAPIs(issue=None)):
        r = await ac.post("/fix/99")
    assert r.status_code == 404
