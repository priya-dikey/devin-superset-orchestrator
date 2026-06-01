import os
import time
import asyncio
import logging
import httpx
import aiosqlite
from fastapi import FastAPI, BackgroundTasks, HTTPException, Request
from fastapi.responses import HTMLResponse

logging.basicConfig(level=logging.INFO, format="%(asctime)s %(levelname)s %(message)s")
log = logging.getLogger(__name__)

DEVIN_API_KEY = os.getenv("DEVIN_API_KEY", "")
TARGET_REPO   = os.getenv("TARGET_REPO", "")
DB_PATH       = "/data/sessions.db"

app = FastAPI()


@app.on_event("startup")
async def startup():
    async with aiosqlite.connect(DB_PATH) as db:
        await db.execute("""
            CREATE TABLE IF NOT EXISTS sessions (
                id           TEXT PRIMARY KEY,
                issue_number INTEGER,
                issue_title  TEXT,
                status       TEXT DEFAULT 'running',
                started_at   REAL,
                finished_at  REAL
            )
        """)
        await db.commit()


@app.get("/health")
async def health():
    return {"status": "ok"}


@app.get("/sessions")
async def list_sessions():
    async with aiosqlite.connect(DB_PATH) as db:
        db.row_factory = aiosqlite.Row
        async with db.execute("SELECT * FROM sessions ORDER BY started_at DESC") as cur:
            rows = await cur.fetchall()
            return [dict(r) for r in rows]


@app.get("/", response_class=HTMLResponse)
async def dashboard():
    with open("dashboard/index.html") as f:
        return f.read()


@app.post("/webhook/github")
async def github_webhook(request: Request, background_tasks: BackgroundTasks):
    event   = request.headers.get("X-GitHub-Event", "")
    payload = await request.json()

    if event == "issues" and payload.get("action") == "opened":
        issue = payload["issue"]
        repo  = payload["repository"]["full_name"]
        log.info(f"Issue opened: #{issue['number']} — {issue['title']}")
        background_tasks.add_task(fix_issue, repo, issue)

    return {"ok": True}


@app.post("/fix/{issue_number}")
async def trigger_fix(issue_number: int, background_tasks: BackgroundTasks):
    if not TARGET_REPO:
        raise HTTPException(400, "TARGET_REPO env var not set")

    async with httpx.AsyncClient(timeout=10) as client:
        r = await client.get(
            f"https://api.github.com/repos/{TARGET_REPO}/issues/{issue_number}",
            headers={"Accept": "application/vnd.github+json"},
        )
        if r.status_code == 404:
            raise HTTPException(404, f"Issue #{issue_number} not found")
        r.raise_for_status()
        issue = r.json()

    background_tasks.add_task(fix_issue, TARGET_REPO, issue)
    return {"ok": True, "message": f"Fix started for issue #{issue_number}"}


@app.post("/sessions/{session_id}/sync")
async def sync_session(session_id: str):
    # check github first — if PR exists for the issue, mark finished
    async with aiosqlite.connect(DB_PATH) as db:
        db.row_factory = aiosqlite.Row
        async with db.execute("SELECT issue_number FROM sessions WHERE id=?", (session_id,)) as cur:
            row = await cur.fetchone()

    if row and row["issue_number"] and TARGET_REPO:
        issue_number = row["issue_number"]
        async with httpx.AsyncClient(timeout=10) as client:
            r = await client.get(
                f"https://api.github.com/repos/{TARGET_REPO}/pulls?state=all&per_page=20",
                headers={"Accept": "application/vnd.github+json"},
            )
            for pr in r.json():
                body = pr.get("body") or ""
                if f"#{issue_number}" in body or f"Closes #{issue_number}" in body:
                    async with aiosqlite.connect(DB_PATH) as db:
                        await db.execute(
                            "UPDATE sessions SET status='finished', finished_at=? WHERE id=?",
                            (time.time(), session_id),
                        )
                        await db.commit()
                    return {"session_id": session_id, "status": "finished", "pr": pr["html_url"]}

    # fall back to devin status
    async with httpx.AsyncClient(timeout=10) as client:
        r = await client.get(
            f"https://api.devin.ai/v1/sessions/{session_id}",
            headers={"Authorization": f"Bearer {DEVIN_API_KEY}"},
        )
        r.raise_for_status()
        data = r.json()

    status = data.get("status_enum", data.get("status", "unknown"))
    async with aiosqlite.connect(DB_PATH) as db:
        await db.execute(
            "UPDATE sessions SET status=?, finished_at=? WHERE id=?",
            (status, time.time(), session_id),
        )
        await db.commit()

    return {"session_id": session_id, "status": status}


async def fix_issue(repo: str, issue: dict):
    issue_number = issue["number"]
    issue_title  = issue["title"]
    issue_body   = issue.get("body", "")

    prompt = f"""You are an expert software engineer. Fix the following GitHub issue.

Repository: https://github.com/{repo}
Issue #{issue_number}: {issue_title}

{issue_body}

Instructions:
1. Clone the repository.
2. Create a branch named fix/issue-{issue_number}.
3. Implement a clean, minimal fix.
4. Write a unit test covering the fix in the tests/ directory (test_*.py).
5. If the fix requires changes to more than 3 files, stop and comment on the issue explaining why.
6. Open a pull request with title "fix: {issue_title}", body "Closes #{issue_number}", and describe what changed and which test covers it.
7. If you cannot open the PR, comment on issue #{issue_number} with the reason and a link to your branch.

Reply with: {{"pr_url": "<url>", "files_changed": <n>, "summary": "<one sentence>", "test_added": "<file and function>"}}"""

    # start devin session
    async with httpx.AsyncClient(timeout=30) as client:
        r = await client.post(
            "https://api.devin.ai/v1/sessions",
            headers={"Authorization": f"Bearer {DEVIN_API_KEY}", "Content-Type": "application/json"},
            json={"prompt": prompt},
        )
        r.raise_for_status()
        session_id = r.json()["session_id"]

    log.info(f"Devin session started: {session_id} for issue #{issue_number}")

    async with aiosqlite.connect(DB_PATH) as db:
        await db.execute(
            "INSERT INTO sessions (id, issue_number, issue_title, status, started_at) VALUES (?, ?, ?, 'running', ?)",
            (session_id, issue_number, issue_title, time.time()),
        )
        await db.commit()

    # poll until done (max 1 hour)
    for _ in range(240):
        await asyncio.sleep(15)

        # check github for a PR referencing this issue — if found, we're done
        try:
            async with httpx.AsyncClient(timeout=10) as client:
                r = await client.get(
                    f"https://api.github.com/repos/{repo}/pulls?state=open&per_page=10",
                    headers={"Accept": "application/vnd.github+json"},
                )
                prs = r.json()
                for pr in prs:
                    body = pr.get("body") or ""
                    if f"#{issue_number}" in body or f"Closes #{issue_number}" in body:
                        log.info(f"PR found for #{issue_number}: {pr['html_url']}")
                        async with aiosqlite.connect(DB_PATH) as db:
                            await db.execute(
                                "UPDATE sessions SET status='finished', finished_at=? WHERE id=?",
                                (time.time(), session_id),
                            )
                            await db.commit()
                        return
        except httpx.HTTPError as e:
            log.warning(f"GitHub poll error: {e}")

        # also check devin session status
        try:
            async with httpx.AsyncClient(timeout=30) as client:
                r = await client.get(
                    f"https://api.devin.ai/v1/sessions/{session_id}",
                    headers={"Authorization": f"Bearer {DEVIN_API_KEY}"},
                )
                data = r.json()
        except httpx.HTTPError as e:
            log.warning(f"Devin poll error: {e}")
            continue

        status = data.get("status_enum", data.get("status", "unknown"))
        log.info(f"Session {session_id} — {status}")

        if status in {"finished", "failed", "stopped", "error", "blocked"}:
            async with aiosqlite.connect(DB_PATH) as db:
                await db.execute(
                    "UPDATE sessions SET status=?, finished_at=? WHERE id=?",
                    (status, time.time(), session_id),
                )
                await db.commit()
            log.info(f"Fix complete for #{issue_number}: {status}")
            return

    # timed out
    async with aiosqlite.connect(DB_PATH) as db:
        await db.execute(
            "UPDATE sessions SET status='timeout', finished_at=? WHERE id=?",
            (time.time(), session_id),
        )
        await db.commit()
    log.error(f"Session {session_id} timed out")
