"""Duplicate protection by GitHub issue id, retries and timeouts."""
import asyncio
from unittest.mock import AsyncMock, patch

import httpx
import pytest

import app.main as main_module
from app import db
from tests.conftest import FakeAPIs, issue_payload, post_webhook, response


async def task_for(issue_id):
    return await db.get_task(main_module.DB_PATH, issue_id)


# ---- Duplicate webhooks -------------------------------------------------

@pytest.mark.anyio
async def test_same_webhook_twice_starts_one_fix(ac):
    with patch("app.main.run_issue", new=AsyncMock()) as run:
        first = await post_webhook(ac, issue_payload(number=7))
        second = await post_webhook(ac, issue_payload(number=7))
    assert first.json()["status"] == "accepted"
    assert second.json()["status"] == "duplicate"
    assert run.await_count == 1


@pytest.mark.anyio
async def test_concurrent_webhooks_start_one_fix(ac):
    with patch("app.main.run_issue", new=AsyncMock()) as run:
        results = await asyncio.gather(*[post_webhook(ac, issue_payload(number=8)) for _ in range(5)])
    statuses = sorted(r.json()["status"] for r in results)
    assert statuses == ["accepted"] + ["duplicate"] * 4
    assert run.await_count == 1


@pytest.mark.anyio
async def test_dedupe_uses_issue_id_not_number(ac):
    # Same number, different GitHub ids (e.g. issue deleted and recreated): two tasks.
    with patch("app.main.run_issue", new=AsyncMock()) as run:
        await post_webhook(ac, issue_payload(number=9, issue_id=501))
        await post_webhook(ac, issue_payload(number=9, issue_id=502))
    assert run.await_count == 2


# ---- Manual retry via /fix ---------------------------------------------

def github_issue(number=10, issue_id=1010):
    return {"id": issue_id, "number": number, "title": "Fix bug", "body": "It crashes."}


@pytest.mark.anyio
async def test_fix_blocked_while_issue_is_active(ac):
    with patch("app.main.run_issue", new=AsyncMock()):
        await post_webhook(ac, issue_payload(number=10, issue_id=1010))
    with patch("app.main.request_with_retry", new=FakeAPIs(issue=github_issue())), \
         patch("app.main.run_issue", new=AsyncMock()) as run:
        r = await ac.post("/fix/10")
    assert r.status_code == 409
    run.assert_not_called()


@pytest.mark.anyio
async def test_fix_blocked_after_success(ac):
    with patch("app.main.run_issue", new=AsyncMock()):
        await post_webhook(ac, issue_payload(number=10, issue_id=1010))
    await db.set_task_status(main_module.DB_PATH, 1010, db.FINISHED)
    with patch("app.main.request_with_retry", new=FakeAPIs(issue=github_issue())):
        r = await ac.post("/fix/10")
    assert r.status_code == 409
    assert "finished" in r.json()["detail"]


@pytest.mark.anyio
async def test_fix_retries_failed_issue_and_terminates_old_session(ac):
    fake = FakeAPIs(issue=github_issue(), devin_status=lambda s: "failed")
    with patch("app.main.request_with_retry", new=fake):
        await post_webhook(ac, issue_payload(number=10, issue_id=1010))
    task = await task_for(1010)
    assert task["status"] == db.FAILED and task["devin_session_id"] == "devin-1"

    fake.devin_status = lambda s: "finished"
    with patch("app.main.request_with_retry", new=fake):
        r = await ac.post("/fix/10")
    assert r.status_code == 200
    assert r.json() == {"ok": True, "status": "retry", "attempt": 2,
                        "message": "Retry started for issue #10"}
    assert fake.terminated == ["devin-1"]
    task = await task_for(1010)
    assert task["status"] == db.FINISHED and task["attempts"] == 2
    assert task["devin_session_id"] == "devin-2"


@pytest.mark.anyio
async def test_concurrent_manual_retries_claim_once(ac):
    with patch("app.main.run_issue", new=AsyncMock()):
        await post_webhook(ac, issue_payload(number=10, issue_id=1010))
    await db.set_task_status(main_module.DB_PATH, 1010, db.FAILED, "boom")
    with patch("app.main.request_with_retry", new=FakeAPIs(issue=github_issue())), \
         patch("app.main.run_issue", new=AsyncMock()) as run:
        results = await asyncio.gather(ac.post("/fix/10"), ac.post("/fix/10"), ac.post("/fix/10"))
    assert sorted(r.status_code for r in results) == [200, 409, 409]
    assert run.await_count == 1


@pytest.mark.anyio
async def test_restart_marks_active_issues_interrupted_and_allows_retry(ac):
    with patch("app.main.run_issue", new=AsyncMock()):
        await post_webhook(ac, issue_payload(number=10, issue_id=1010))
    assert (await task_for(1010))["status"] == db.CLAIMED
    # Simulate a restart: run startup again.
    async with main_module.app.router.lifespan_context(main_module.app):
        pass
    assert (await task_for(1010))["status"] == db.INTERRUPTED
    with patch("app.main.request_with_retry", new=FakeAPIs(issue=github_issue())), \
         patch("app.main.run_issue", new=AsyncMock()) as run:
        r = await ac.post("/fix/10")
    assert r.status_code == 200
    run.assert_awaited_once()


# ---- Timeouts -----------------------------------------------------------

@pytest.mark.anyio
async def test_timeout_starts_new_attempts_until_limit(ac, monkeypatch):
    monkeypatch.setattr(main_module, "SESSION_TIMEOUT_SECONDS", 0)
    monkeypatch.setattr(main_module, "MAX_TIMEOUT_RETRIES", 2)
    fake = FakeAPIs()  # Devin never finishes
    with patch("app.main.request_with_retry", new=fake):
        await post_webhook(ac, issue_payload(number=11, issue_id=1011))

    assert [s for s, _ in fake.created] == ["devin-1", "devin-2", "devin-3"]
    assert [body["idempotency_key"] for _, body in fake.created] == [
        "issue-1011-attempt-1", "issue-1011-attempt-2", "issue-1011-attempt-3"]
    assert fake.terminated == ["devin-1", "devin-2", "devin-3"]
    task = await task_for(1011)
    assert task["status"] == db.TIMEOUT and task["attempts"] == 3
    sessions = (await ac.get("/sessions")).json()
    assert {s["status"] for s in sessions} == {"timeout"}
    assert sorted(s["attempt"] for s in sessions) == [1, 2, 3]


@pytest.mark.anyio
async def test_timeout_then_success_on_next_attempt(ac, monkeypatch):
    monkeypatch.setattr(main_module, "SESSION_TIMEOUT_SECONDS", 0.05)
    monkeypatch.setattr(main_module, "POLL_INTERVAL_SECONDS", 0.01)
    fake = FakeAPIs(devin_status=lambda s: "working" if s == "devin-1" else "finished")
    with patch("app.main.request_with_retry", new=fake):
        await post_webhook(ac, issue_payload(number=12, issue_id=1012))
    task = await task_for(1012)
    assert task["status"] == db.FINISHED and task["attempts"] == 2
    assert fake.terminated == ["devin-1"]


@pytest.mark.anyio
async def test_timed_out_issue_can_be_retried_manually(ac, monkeypatch):
    monkeypatch.setattr(main_module, "SESSION_TIMEOUT_SECONDS", 0)
    monkeypatch.setattr(main_module, "MAX_TIMEOUT_RETRIES", 0)
    fake = FakeAPIs(issue=github_issue(number=13, issue_id=1013))
    with patch("app.main.request_with_retry", new=fake):
        await post_webhook(ac, issue_payload(number=13, issue_id=1013))
        assert (await task_for(1013))["status"] == db.TIMEOUT
        with patch("app.main.run_issue", new=AsyncMock()) as run:
            r = await ac.post("/fix/13")
    assert r.status_code == 200
    run.assert_awaited_once()


# ---- Failures never leave an issue stuck ---------------------------------

@pytest.mark.anyio
async def test_create_session_failure_marks_failed(ac):
    fake = FakeAPIs(create_status=500)
    with patch("app.main.request_with_retry", new=fake):
        await post_webhook(ac, issue_payload(number=14, issue_id=1014))
    task = await task_for(1014)
    assert task["status"] == db.FAILED
    assert "could not create Devin session" in task["last_error"]


@pytest.mark.anyio
async def test_unexpected_error_marks_failed(ac):
    with patch("app.main.build_prompt", side_effect=RuntimeError("template broken")):
        await post_webhook(ac, issue_payload(number=15, issue_id=1015))
    task = await task_for(1015)
    assert task["status"] == db.FAILED
    assert "template broken" in task["last_error"]


@pytest.mark.anyio
async def test_github_rate_limit_does_not_crash_polling(ac, monkeypatch):
    monkeypatch.setattr(main_module, "SESSION_TIMEOUT_SECONDS", 5)
    fake = FakeAPIs(prs={"message": "API rate limit exceeded"},
                    devin_status=lambda s: "finished")
    with patch("app.main.request_with_retry", new=fake):
        await post_webhook(ac, issue_payload(number=16, issue_id=1016))
    assert (await task_for(1016))["status"] == db.FINISHED


# ---- HTTP retry and PR matching -----------------------------------------

@pytest.mark.anyio
async def test_request_with_retry_retries_timeouts(monkeypatch):
    url = "https://api.devin.ai/v1/sessions"
    calls = AsyncMock(side_effect=[httpx.ReadTimeout("slow"), response("POST", url, 503),
                                   response("POST", url, 200, {"session_id": "s"})])
    monkeypatch.setattr(main_module, "API_RETRY_ATTEMPTS", 3)
    with patch("httpx.AsyncClient.request", new=calls):
        r = await main_module.request_with_retry("POST", url, json={})
    assert r.status_code == 200 and calls.await_count == 3


@pytest.mark.anyio
async def test_request_with_retry_gives_up(monkeypatch):
    monkeypatch.setattr(main_module, "API_RETRY_ATTEMPTS", 2)
    with patch("httpx.AsyncClient.request", new=AsyncMock(side_effect=httpx.ConnectTimeout("x"))):
        with pytest.raises(httpx.ConnectTimeout):
            await main_module.request_with_retry("GET", "https://example.test")


def test_pr_matching_is_exact():
    assert main_module.pr_mentions_issue("Closes #1", 1)
    assert main_module.pr_mentions_issue("Fixes #1.", 1)
    assert not main_module.pr_mentions_issue("Closes #12", 1)
    assert not main_module.pr_mentions_issue("See other/repo#1", 1)
    assert not main_module.pr_mentions_issue("", 1)
