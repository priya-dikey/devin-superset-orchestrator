import os
import re
import json
import time
import asyncio
import logging
from contextlib import asynccontextmanager

import httpx
import aiosqlite
from fastapi import FastAPI, BackgroundTasks, HTTPException, Request
from fastapi.responses import HTMLResponse

from app import db
from app.prompts import PROMPT_VERSION, build_prompt
from app.security import verify_github_signature

logging.basicConfig(level=logging.INFO, format="%(asctime)s %(levelname)s %(message)s")
log = logging.getLogger(__name__)

DEVIN_API_KEY         = os.getenv("DEVIN_API_KEY", "")
TARGET_REPO           = os.getenv("TARGET_REPO", "")
GITHUB_WEBHOOK_SECRET = os.getenv("GITHUB_WEBHOOK_SECRET", "")
DB_PATH               = os.getenv("DB_PATH", "/data/sessions.db")
DEVIN_API_BASE        = "https://api.devin.ai/v1"
GITHUB_API_BASE       = "https://api.github.com"

POLL_INTERVAL_SECONDS     = float(os.getenv("POLL_INTERVAL_SECONDS", "15"))
SESSION_TIMEOUT_SECONDS   = float(os.getenv("SESSION_TIMEOUT_SECONDS", "3600"))
# Extra Devin sessions to start, one after another, when a session times out.
MAX_TIMEOUT_RETRIES       = int(os.getenv("MAX_TIMEOUT_RETRIES", "2"))
# Tries per HTTP call to Devin/GitHub on timeouts, connection errors, 429 and 5xx.
API_RETRY_ATTEMPTS        = int(os.getenv("API_RETRY_ATTEMPTS", "3"))
API_RETRY_BACKOFF_SECONDS = float(os.getenv("API_RETRY_BACKOFF_SECONDS", "2"))

RETRYABLE_HTTP_STATUS = {429, 500, 502, 503, 504}
DEVIN_TERMINAL = {"finished", "failed", "stopped", "error", "blocked"}
TASK_STATUS_FOR_DEVIN = {
    "finished": db.FINISHED,
    "blocked": db.BLOCKED,
    "failed": db.FAILED,
    "stopped": db.FAILED,
    "error": db.FAILED,
}


@asynccontextmanager
async def lifespan(app: FastAPI):
    # Fail closed: without a secret, webhooks cannot be verified.
    if not GITHUB_WEBHOOK_SECRET:
        raise RuntimeError(
            "GITHUB_WEBHOOK_SECRET is not set. Refusing to start because "
            "GitHub webhooks cannot be verified without it."
        )
    if not TARGET_REPO:
        log.warning("TARGET_REPO is not set: every webhook will be ignored")
    await db.init_db(DB_PATH)
    interrupted = await db.mark_interrupted(DB_PATH)
    if interrupted:
        log.warning(f"Marked {interrupted} active issue(s) as interrupted after restart")
    yield


app = FastAPI(lifespan=lifespan)


# --------------------------------------------------------------------------
# HTTP helpers
# --------------------------------------------------------------------------

async def request_with_retry(method: str, url: str, *, timeout: float = 30,
                             **kwargs) -> httpx.Response:
    """Send a request. Retry on timeouts, connection errors, 429 and 5xx.

    Returns the last response. Raises the last transport error if every try
    failed without a response.
    """
    last_error: Exception | None = None
    response: httpx.Response | None = None
    for attempt in range(1, API_RETRY_ATTEMPTS + 1):
        try:
            async with httpx.AsyncClient(timeout=timeout) as client:
                response = await client.request(method, url, **kwargs)
            if response.status_code not in RETRYABLE_HTTP_STATUS:
                return response
            last_error = None
            log.warning(f"{method} {url} returned {response.status_code} (try {attempt})")
        except httpx.TransportError as e:  # includes all timeouts
            last_error = e
            log.warning(f"{method} {url} failed: {e!r} (try {attempt})")
        if attempt < API_RETRY_ATTEMPTS:
            await asyncio.sleep(API_RETRY_BACKOFF_SECONDS * 2 ** (attempt - 1))
    if last_error is not None:
        raise last_error
    return response


def devin_headers() -> dict:
    return {"Authorization": f"Bearer {DEVIN_API_KEY}"}


GITHUB_HEADERS = {"Accept": "application/vnd.github+json"}


def pr_mentions_issue(body: str, issue_number: int) -> bool:
    """True if the PR body references #<issue_number> exactly (#1 must not match #12)."""
    return re.search(rf"(?<![\w/])#{issue_number}(?!\d)", body or "") is not None


async def find_pr_for_issue(repo: str, issue_number: int, state: str = "open",
                            per_page: int = 10) -> str | None:
    """Return the URL of a PR that references the issue, or None."""
    try:
        r = await request_with_retry(
            "GET", f"{GITHUB_API_BASE}/repos/{repo}/pulls?state={state}&per_page={per_page}",
            headers=GITHUB_HEADERS, timeout=10,
        )
    except httpx.HTTPError as e:
        log.warning(f"GitHub poll error: {e!r}")
        return None
    prs = r.json() if r.status_code == 200 else None
    if not isinstance(prs, list):  # rate limit or 404 returns an object, not a list
        log.warning(f"GitHub PR list unavailable: HTTP {r.status_code}")
        return None
    for pr in prs:
        if pr_mentions_issue(pr.get("body") or "", issue_number):
            return pr.get("html_url")
    return None


async def get_devin_status(session_id: str) -> str | None:
    try:
        r = await request_with_retry("GET", f"{DEVIN_API_BASE}/sessions/{session_id}",
                                     headers=devin_headers(), timeout=30)
        r.raise_for_status()
        data = r.json()
    except (httpx.HTTPError, ValueError) as e:
        log.warning(f"Devin poll error for {session_id}: {e!r}")
        return None
    return data.get("status_enum", data.get("status", "unknown"))


async def terminate_session(session_id: str) -> None:
    """Stop a Devin session. Best effort: log and continue on failure."""
    try:
        r = await request_with_retry("DELETE", f"{DEVIN_API_BASE}/sessions/{session_id}",
                                     headers=devin_headers(), timeout=30)
        log.info(f"Terminate Devin session {session_id}: HTTP {r.status_code}")
    except httpx.HTTPError as e:
        log.warning(f"Could not terminate Devin session {session_id}: {e!r}")


# --------------------------------------------------------------------------
# Read endpoints
# --------------------------------------------------------------------------

@app.get("/health")
async def health():
    return {"status": "ok"}


@app.get("/sessions")
async def list_sessions():
    async with aiosqlite.connect(DB_PATH) as conn:
        conn.row_factory = aiosqlite.Row
        async with conn.execute("SELECT * FROM sessions ORDER BY started_at DESC") as cur:
            rows = await cur.fetchall()
            return [dict(r) for r in rows]


@app.get("/tasks")
async def list_tasks():
    """One row per GitHub issue: status, attempts, current Devin session."""
    return await db.list_tasks(DB_PATH)


@app.get("/", response_class=HTMLResponse)
async def dashboard():
    with open("dashboard/index.html") as f:
        return f.read()


# --------------------------------------------------------------------------
# Triggers
# --------------------------------------------------------------------------

@app.post("/webhook/github")
async def github_webhook(request: Request, background_tasks: BackgroundTasks):
    # 1. Verify the signature on the raw bytes, before parsing anything.
    body = await request.body()
    if not verify_github_signature(GITHUB_WEBHOOK_SECRET, body,
                                   request.headers.get("X-Hub-Signature-256")):
        log.warning("Rejected webhook with invalid signature (delivery %s)",
                    request.headers.get("X-GitHub-Delivery", "unknown"))
        raise HTTPException(401, "invalid signature")

    event = request.headers.get("X-GitHub-Event", "")
    if event == "ping":
        return {"ok": True, "status": "pong"}

    try:
        payload = json.loads(body)
    except ValueError:
        raise HTTPException(400, "body is not valid JSON")

    if event != "issues" or payload.get("action") != "opened":
        return {"ok": True, "status": "ignored"}

    # 2. Only act on the configured repository. Never take the repo from the payload.
    repo = (payload.get("repository") or {}).get("full_name", "")
    if not TARGET_REPO or repo.lower() != TARGET_REPO.lower():
        log.warning(f"Ignored webhook for repository '{repo}' (TARGET_REPO is '{TARGET_REPO}')")
        return {"ok": True, "status": "ignored", "reason": "repository is not TARGET_REPO"}

    issue = payload.get("issue") or {}
    if not isinstance(issue.get("id"), int) or not isinstance(issue.get("number"), int):
        raise HTTPException(400, "issue.id and issue.number are required")

    # 3. Claim the issue by GitHub issue id before any Devin call.
    claimed = await db.claim_new(DB_PATH, issue_id=issue["id"], repo=TARGET_REPO,
                                 issue_number=issue["number"],
                                 issue_title=issue.get("title") or "")
    if not claimed:
        log.info(f"Duplicate webhook for issue #{issue['number']} (id {issue['id']}) ignored")
        return {"ok": True, "status": "duplicate", "issue_id": issue["id"]}

    log.info(f"Issue opened: #{issue['number']} — {issue.get('title')}")
    background_tasks.add_task(run_issue, TARGET_REPO, issue, attempt=1, previous_session_id=None)
    return {"ok": True, "status": "accepted", "issue_id": issue["id"]}


@app.post("/fix/{issue_number}")
async def trigger_fix(issue_number: int, background_tasks: BackgroundTasks):
    """Start a fix for an issue, or retry one whose last attempt did not succeed."""
    if not TARGET_REPO:
        raise HTTPException(400, "TARGET_REPO env var not set")

    try:
        r = await request_with_retry(
            "GET", f"{GITHUB_API_BASE}/repos/{TARGET_REPO}/issues/{issue_number}",
            headers=GITHUB_HEADERS, timeout=10,
        )
    except httpx.HTTPError as e:
        raise HTTPException(502, f"GitHub request failed: {e!r}")
    if r.status_code == 404:
        raise HTTPException(404, f"Issue #{issue_number} not found")
    if r.status_code != 200:
        raise HTTPException(502, f"GitHub returned HTTP {r.status_code}")
    issue = r.json()
    if "pull_request" in issue:
        raise HTTPException(400, f"#{issue_number} is a pull request, not an issue")

    title = issue.get("title") or ""
    if await db.claim_new(DB_PATH, issue_id=issue["id"], repo=TARGET_REPO,
                          issue_number=issue_number, issue_title=title):
        background_tasks.add_task(run_issue, TARGET_REPO, issue, attempt=1, previous_session_id=None)
        return {"ok": True, "status": "accepted", "attempt": 1,
                "message": f"Fix started for issue #{issue_number}"}

    claimed, previous_session_id = await db.claim_manual_retry(
        DB_PATH, issue_id=issue["id"], issue_title=title)
    task = await db.get_task(DB_PATH, issue["id"])
    if not claimed:
        raise HTTPException(
            409, f"Issue #{issue_number} already has status '{task['status']}'. "
                 f"Retry is allowed only for: {', '.join(db.MANUAL_RETRY_STATUSES)}.")

    background_tasks.add_task(run_issue, TARGET_REPO, issue, attempt=task["attempts"],
                              previous_session_id=previous_session_id)
    return {"ok": True, "status": "retry", "attempt": task["attempts"],
            "message": f"Retry started for issue #{issue_number}"}


@app.post("/sessions/{session_id}/sync")
async def sync_session(session_id: str):
    async with aiosqlite.connect(DB_PATH) as conn:
        conn.row_factory = aiosqlite.Row
        async with conn.execute("SELECT issue_number FROM sessions WHERE id=?", (session_id,)) as cur:
            row = await cur.fetchone()
    if row is None:
        raise HTTPException(404, f"Session {session_id} not found")

    # A PR that references the issue means the work is done.
    if row["issue_number"] and TARGET_REPO:
        pr_url = await find_pr_for_issue(TARGET_REPO, row["issue_number"], state="all", per_page=20)
        if pr_url:
            await db.end_session(DB_PATH, session_id=session_id,
                                 session_status="finished", task_status=db.FINISHED)
            return {"session_id": session_id, "status": "finished", "pr": pr_url}

    status = await get_devin_status(session_id)
    if status is None:
        raise HTTPException(502, "Could not read the session status from Devin")
    if status in DEVIN_TERMINAL:
        await db.end_session(DB_PATH, session_id=session_id, session_status=status,
                             task_status=TASK_STATUS_FOR_DEVIN[status])
    else:
        async with aiosqlite.connect(DB_PATH) as conn:
            await conn.execute("UPDATE sessions SET status=? WHERE id=?", (status, session_id))
            await conn.commit()
    return {"session_id": session_id, "status": status}


# --------------------------------------------------------------------------
# Background work
# --------------------------------------------------------------------------

async def run_issue(repo: str, issue: dict, *, attempt: int,
                    previous_session_id: str | None) -> None:
    """Run Devin on one claimed issue. Start a new attempt when a session times out."""
    issue_id = issue["id"]
    current: dict = {"session_id": None}
    timeout_retries = 0
    try:
        if previous_session_id:
            # Manual retry: stop the old session so two never run for one issue.
            await terminate_session(previous_session_id)

        while True:
            outcome = await run_attempt(repo, issue, attempt, current)
            if outcome != "timeout":
                return

            session_id = current["session_id"]
            await terminate_session(session_id)
            if timeout_retries >= MAX_TIMEOUT_RETRIES:
                await db.end_session(
                    DB_PATH, session_id=session_id, session_status="timeout",
                    task_status=db.TIMEOUT,
                    last_error=f"timed out {timeout_retries + 1} time(s); retry with POST /fix",
                )
                log.error(f"Issue #{issue['number']}: no automatic retries left after timeout")
                return

            await db.end_session(DB_PATH, session_id=session_id,
                                 session_status="timeout", task_status=None)
            if not await db.claim_timeout_retry(DB_PATH, issue_id=issue_id, session_id=session_id):
                log.info(f"Issue #{issue['number']} changed state; timeout retry skipped")
                return
            timeout_retries += 1
            attempt += 1
            log.warning(f"Issue #{issue['number']}: session {session_id} timed out, "
                        f"starting attempt {attempt}")
    except Exception as e:  # never leave an issue stuck in an active state
        log.exception(f"Unexpected error while working on issue #{issue.get('number')}")
        if current["session_id"]:
            await db.end_session(DB_PATH, session_id=current["session_id"],
                                 session_status="error", task_status=db.FAILED,
                                 last_error=f"orchestrator error: {e!r}")
        else:
            await db.set_task_status(DB_PATH, issue_id, db.FAILED, f"orchestrator error: {e!r}")


async def run_attempt(repo: str, issue: dict, attempt: int, current: dict) -> str:
    """Create one Devin session and poll it. Return its outcome.

    Outcomes: 'finished' (PR found), a Devin terminal status, 'create_failed'
    or 'timeout'. Every outcome except 'timeout' is already saved.
    """
    issue_id     = issue["id"]
    issue_number = issue["number"]
    issue_title  = issue.get("title") or ""

    prompt = build_prompt(repo=repo, issue_number=issue_number,
                          issue_title=issue_title, issue_body=issue.get("body"))

    try:
        r = await request_with_retry(
            "POST", f"{DEVIN_API_BASE}/sessions",
            headers=devin_headers(),
            json={
                "prompt": prompt,
                # Same key on every HTTP retry of this attempt: Devin returns the
                # existing session instead of creating a second one.
                "idempotency_key": f"issue-{issue_id}-attempt-{attempt}",
                "title": f"Fix #{issue_number}: {issue_title[:80]}",
                "tags": ["superset-orchestrator", f"issue-{issue_number}", PROMPT_VERSION],
            },
            timeout=30,
        )
        r.raise_for_status()
        session_id = r.json()["session_id"]
    except (httpx.HTTPError, KeyError, ValueError) as e:
        log.error(f"Could not create Devin session for issue #{issue_number}: {e!r}")
        await db.set_task_status(DB_PATH, issue_id, db.FAILED,
                                 f"could not create Devin session: {e!r}")
        return "create_failed"

    current["session_id"] = session_id
    await db.start_session(DB_PATH, session_id=session_id, issue_id=issue_id,
                           issue_number=issue_number, issue_title=issue_title,
                           attempt=attempt, prompt_version=PROMPT_VERSION)
    log.info(f"Devin session started: {session_id} for issue #{issue_number} (attempt {attempt})")

    deadline = time.monotonic() + SESSION_TIMEOUT_SECONDS
    while time.monotonic() < deadline:
        await asyncio.sleep(POLL_INTERVAL_SECONDS)

        pr_url = await find_pr_for_issue(repo, issue_number)
        if pr_url:
            log.info(f"PR found for #{issue_number}: {pr_url}")
            await db.end_session(DB_PATH, session_id=session_id,
                                 session_status="finished", task_status=db.FINISHED)
            return "finished"

        status = await get_devin_status(session_id)
        if status is None:
            continue
        log.info(f"Session {session_id} — {status}")
        if status in DEVIN_TERMINAL:
            error = None if status == "finished" else f"Devin session ended with status '{status}'"
            await db.end_session(DB_PATH, session_id=session_id, session_status=status,
                                 task_status=TASK_STATUS_FOR_DEVIN[status], last_error=error)
            log.info(f"Fix complete for #{issue_number}: {status}")
            return status

    log.error(f"Session {session_id} timed out")
    return "timeout"
