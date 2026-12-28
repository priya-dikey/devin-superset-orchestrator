"""SQLite storage.

Two tables:
- sessions     one row per Devin session (history, shown on the dashboard)
- issue_tasks  one row per GitHub issue, keyed by GitHub's global issue id.
               A row is claimed *before* any Devin call, so the same issue
               can never start two sessions at once.
"""
from __future__ import annotations

import time

import aiosqlite

# issue_tasks.status values
CLAIMED = "claimed"          # claimed, Devin session not created yet
RUNNING = "running"          # Devin session in progress
FINISHED = "finished"        # PR found or Devin finished: never picked up again
FAILED = "failed"            # Devin failed, or the session could not be created
BLOCKED = "blocked"          # Devin is waiting for human input
TIMEOUT = "timeout"          # all automatic timeout retries used
INTERRUPTED = "interrupted"  # orchestrator restarted while the issue was active

ACTIVE_STATUSES = (CLAIMED, RUNNING)
# A person may retry these with POST /fix/{issue_number}.
MANUAL_RETRY_STATUSES = (FAILED, BLOCKED, TIMEOUT, INTERRUPTED)


async def init_db(db_path: str) -> None:
    async with aiosqlite.connect(db_path) as db:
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
        # Columns added after the first release: add them to existing databases.
        async with db.execute("PRAGMA table_info(sessions)") as cur:
            existing = {row[1] for row in await cur.fetchall()}
        for name, sql_type in (("issue_id", "INTEGER"), ("attempt", "INTEGER"),
                               ("prompt_version", "TEXT")):
            if name not in existing:
                await db.execute(f"ALTER TABLE sessions ADD COLUMN {name} {sql_type}")

        await db.execute("""
            CREATE TABLE IF NOT EXISTS issue_tasks (
                issue_id         INTEGER PRIMARY KEY,
                repo             TEXT NOT NULL,
                issue_number     INTEGER NOT NULL,
                issue_title      TEXT,
                status           TEXT NOT NULL,
                devin_session_id TEXT,
                attempts         INTEGER NOT NULL DEFAULT 1,
                last_error       TEXT,
                created_at       REAL NOT NULL,
                updated_at       REAL NOT NULL
            )
        """)
        await db.commit()


async def mark_interrupted(db_path: str) -> int:
    """At startup: active rows have lost their background task. Free them."""
    async with aiosqlite.connect(db_path) as db:
        cur = await db.execute(
            f"UPDATE issue_tasks SET status=?, last_error=?, updated_at=? "
            f"WHERE status IN ({','.join('?' * len(ACTIVE_STATUSES))})",
            (INTERRUPTED, "orchestrator restarted while this issue was active",
             time.time(), *ACTIVE_STATUSES),
        )
        await db.commit()
        return cur.rowcount


async def claim_new(db_path: str, *, issue_id: int, repo: str,
                    issue_number: int, issue_title: str) -> bool:
    """Atomically claim an issue seen for the first time.

    Returns True if this call created the row (the caller owns the issue),
    False if the issue already has a row (duplicate).
    """
    now = time.time()
    async with aiosqlite.connect(db_path) as db:
        cur = await db.execute(
            """INSERT INTO issue_tasks
                   (issue_id, repo, issue_number, issue_title, status,
                    attempts, created_at, updated_at)
               VALUES (?, ?, ?, ?, ?, 1, ?, ?)
               ON CONFLICT(issue_id) DO NOTHING""",
            (issue_id, repo, issue_number, issue_title, CLAIMED, now, now),
        )
        await db.commit()
        return cur.rowcount == 1


async def claim_manual_retry(db_path: str, *, issue_id: int,
                             issue_title: str) -> tuple[bool, str | None]:
    """Atomically re-claim an issue whose last attempt is retryable.

    Returns (claimed, previous_devin_session_id). The UPDATE only matches when
    the status is retryable, so two retries at the same time claim once.
    """
    async with aiosqlite.connect(db_path) as db:
        async with db.execute(
            "SELECT devin_session_id FROM issue_tasks WHERE issue_id=?", (issue_id,)
        ) as cur:
            row = await cur.fetchone()
        if row is None:
            return False, None
        cur = await db.execute(
            f"""UPDATE issue_tasks
                   SET status=?, attempts=attempts+1, last_error=NULL,
                       issue_title=?, updated_at=?
                 WHERE issue_id=?
                   AND status IN ({','.join('?' * len(MANUAL_RETRY_STATUSES))})""",
            (CLAIMED, issue_title, time.time(), issue_id, *MANUAL_RETRY_STATUSES),
        )
        await db.commit()
        return cur.rowcount == 1, row[0]


async def claim_timeout_retry(db_path: str, *, issue_id: int, session_id: str) -> bool:
    """Atomically move a timed-out RUNNING attempt back to CLAIMED."""
    async with aiosqlite.connect(db_path) as db:
        cur = await db.execute(
            """UPDATE issue_tasks
                  SET status=?, attempts=attempts+1, last_error=?, updated_at=?
                WHERE issue_id=? AND status=? AND devin_session_id=?""",
            (CLAIMED, f"session {session_id} timed out; retrying", time.time(),
             issue_id, RUNNING, session_id),
        )
        await db.commit()
        return cur.rowcount == 1


async def get_task(db_path: str, issue_id: int) -> dict | None:
    async with aiosqlite.connect(db_path) as db:
        db.row_factory = aiosqlite.Row
        async with db.execute("SELECT * FROM issue_tasks WHERE issue_id=?", (issue_id,)) as cur:
            row = await cur.fetchone()
            return dict(row) if row else None


async def list_tasks(db_path: str) -> list[dict]:
    async with aiosqlite.connect(db_path) as db:
        db.row_factory = aiosqlite.Row
        async with db.execute("SELECT * FROM issue_tasks ORDER BY updated_at DESC") as cur:
            return [dict(r) for r in await cur.fetchall()]


async def set_task_status(db_path: str, issue_id: int, status: str,
                          last_error: str | None = None) -> None:
    async with aiosqlite.connect(db_path) as db:
        await db.execute(
            "UPDATE issue_tasks SET status=?, last_error=?, updated_at=? WHERE issue_id=?",
            (status, last_error, time.time(), issue_id),
        )
        await db.commit()


async def start_session(db_path: str, *, session_id: str, issue_id: int,
                        issue_number: int, issue_title: str, attempt: int,
                        prompt_version: str) -> None:
    """Record a new Devin session and mark the issue RUNNING, in one transaction."""
    now = time.time()
    async with aiosqlite.connect(db_path) as db:
        await db.execute(
            """INSERT INTO sessions
                   (id, issue_number, issue_title, status, started_at,
                    issue_id, attempt, prompt_version)
               VALUES (?, ?, ?, 'running', ?, ?, ?, ?)""",
            (session_id, issue_number, issue_title, now, issue_id, attempt, prompt_version),
        )
        await db.execute(
            "UPDATE issue_tasks SET status=?, devin_session_id=?, updated_at=? WHERE issue_id=?",
            (RUNNING, session_id, now, issue_id),
        )
        await db.commit()


async def end_session(db_path: str, *, session_id: str, session_status: str,
                      task_status: str | None, last_error: str | None = None) -> None:
    """Close a session row. Update its issue row only if this is still its session."""
    now = time.time()
    async with aiosqlite.connect(db_path) as db:
        await db.execute(
            "UPDATE sessions SET status=?, finished_at=? WHERE id=?",
            (session_status, now, session_id),
        )
        if task_status is not None:
            # status != CLAIMED: a new attempt for this issue may be starting
            # while devin_session_id still names the old session. Leave it alone.
            await db.execute(
                """UPDATE issue_tasks SET status=?, last_error=?, updated_at=?
                    WHERE devin_session_id=? AND status != ?""",
                (task_status, last_error, now, session_id, CLAIMED),
            )
        await db.commit()
