import json
import itertools

import httpx
import pytest
from httpx import ASGITransport, AsyncClient

import app.main as main_module
from app.security import sign

SECRET = "test-webhook-secret"
REPO = "org/repo"


@pytest.fixture
def anyio_backend():
    return "asyncio"


@pytest.fixture(autouse=True)
def settings(monkeypatch, tmp_path):
    """Isolated settings and database for every test."""
    monkeypatch.setattr(main_module, "DB_PATH", str(tmp_path / "sessions.db"))
    monkeypatch.setattr(main_module, "GITHUB_WEBHOOK_SECRET", SECRET)
    monkeypatch.setattr(main_module, "TARGET_REPO", REPO)
    monkeypatch.setattr(main_module, "POLL_INTERVAL_SECONDS", 0)
    monkeypatch.setattr(main_module, "API_RETRY_BACKOFF_SECONDS", 0)
    return main_module


@pytest.fixture
async def ac(settings):
    """HTTP client with the app's startup (lifespan) already run."""
    app = main_module.app
    async with app.router.lifespan_context(app):
        async with AsyncClient(transport=ASGITransport(app=app), base_url="http://test") as client:
            yield client


def issue_payload(number=1, issue_id=None, action="opened", repo=REPO, title="Fix bug", body="It crashes."):
    return {
        "action": action,
        "issue": {"id": issue_id or 1000 + number, "number": number, "title": title, "body": body},
        "repository": {"full_name": repo},
    }


async def post_webhook(client, payload, event="issues", secret=SECRET, signature=None):
    body = json.dumps(payload).encode()
    headers = {"X-GitHub-Event": event, "Content-Type": "application/json"}
    if signature is None and secret is not None:
        signature = sign(secret, body)
    if signature is not None:
        headers["X-Hub-Signature-256"] = signature
    return await client.post("/webhook/github", content=body, headers=headers)


def response(method, url, status=200, json_body=None):
    return httpx.Response(status, json=json_body, request=httpx.Request(method, url))


class FakeAPIs:
    """Stands in for request_with_retry: fake Devin and GitHub APIs."""

    def __init__(self, devin_status=None, prs=None, create_status=200, issue=None):
        self.devin_status = devin_status or (lambda session_id: "working")
        self.prs = prs if prs is not None else []
        self.create_status = create_status
        self.issue = issue
        self.created = []      # (session_id, json body) per POST
        self.terminated = []   # session ids
        self._ids = (f"devin-{i}" for i in itertools.count(1))

    async def __call__(self, method, url, **kwargs):
        if method == "POST" and url.endswith("/sessions"):
            if self.create_status != 200:
                return response(method, url, self.create_status, {"detail": "error"})
            session_id = next(self._ids)
            self.created.append((session_id, kwargs.get("json")))
            return response(method, url, 200, {"session_id": session_id, "url": "u"})
        if method == "DELETE":
            self.terminated.append(url.rsplit("/", 1)[1])
            return response(method, url, 200, {})
        if method == "GET" and "/v1/sessions/" in url:
            return response(method, url, 200, {"status_enum": self.devin_status(url.rsplit("/", 1)[1])})
        if method == "GET" and "/pulls" in url:
            return response(method, url, 200, self.prs)
        if method == "GET" and "/issues/" in url:
            if self.issue is None:
                return response(method, url, 404, {"message": "Not Found"})
            return response(method, url, 200, self.issue)
        raise AssertionError(f"unexpected call {method} {url}")
