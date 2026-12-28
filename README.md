# Devin Superset Orchestrator

An event-driven automation that uses the [Devin API](https://docs.devin.ai/api-reference/overview) to automatically fix GitHub issues in a repository by opening pull requests.

Targets a fork of [apache/superset](https://github.com/apache/superset).

---

## How it works

When a GitHub issue is opened, the orchestrator spawns a Devin session that reads the issue, implements a fix, and opens a pull request.

```
GitHub issue opened
        │  signed webhook delivery (X-Hub-Signature-256)
        ▼
FastAPI orchestrator
  ├─ POST /webhook/github   — verify HMAC → filter event and repo → claim issue
  ├─ POST /fix/{issue}      — start an existing issue, or retry a failed one
  ├─ GET  /tasks            — one row per issue
  └─ GET  /sessions         — one row per Devin session
        │  claim succeeded: background task
        ▼
Devin API (v1)
  └─ Fixer session  → clones repo, fixes issue, opens PR
        │  polled every POLL_INTERVAL_SECONDS (GitHub PRs, then Devin status)
        ▼
SQLite (issue_tasks, sessions)  →  Dashboard at :8000/
```

A session that times out is stopped and replaced, up to `MAX_TIMEOUT_RETRIES` times.
Each issue has at most one Devin session at a time.

---

## Prerequisites

- Docker and Docker Compose
- A Devin API key (from [app.devin.ai](https://app.devin.ai))
- A GitHub repo with issues enabled
- A GitHub webhook pointed at this service

---

## Setup

### 1. Clone this repo

```bash
git clone https://github.com/your-org/devin-superset-orchestrator
cd devin-superset-orchestrator
```

### 2. Configure environment

```bash
cp .env.example .env
```

Edit `.env`:

```env
DEVIN_API_KEY=your_devin_api_key
TARGET_REPO=your-github-org/superset
GITHUB_WEBHOOK_SECRET=your_webhook_secret
```

`GITHUB_WEBHOOK_SECRET` is required. The orchestrator refuses to start without it,
because it cannot verify webhooks. Generate a long random value:

```bash
python -c "import secrets; print(secrets.token_hex(32))"
```

Optional settings (defaults shown):

| Variable | Default | Meaning |
|----------|---------|---------|
| `SESSION_TIMEOUT_SECONDS` | `3600` | Time one Devin session may run before it counts as timed out |
| `MAX_TIMEOUT_RETRIES` | `2` | New sessions started automatically after a timeout |
| `POLL_INTERVAL_SECONDS` | `15` | Time between status checks |
| `API_RETRY_ATTEMPTS` | `3` | Tries per Devin/GitHub API call on timeouts, connection errors, 429 and 5xx |
| `API_RETRY_BACKOFF_SECONDS` | `2` | First wait between tries; doubles each try |

### 3. Start the service

```bash
docker compose up --build
```

The orchestrator runs at `http://localhost:8000`.

### Upgrading from an earlier version

No manual step is needed. At startup the orchestrator adds the new `issue_tasks`
table and the new `sessions` columns to the existing `sessions.db`. Old session
rows are kept. Issues handled before the upgrade have no `issue_tasks` row, so
`POST /fix/{n}` treats them as new.

---

## GitHub webhook setup

1. Go to your repo → **Settings → Webhooks → Add webhook**
2. Payload URL: `https://your-domain/webhook/github`
3. Content type: `application/json`
4. Secret: the value you set for `GITHUB_WEBHOOK_SECRET`
5. Events: select **Issues** only

For local testing, expose the service with [ngrok](https://ngrok.com):

```bash
ngrok http 8000
# copy the printed https URL and use it as the webhook Payload URL
```

---

## Running the workflow

### Automatic — via webhook

Open an issue on your repo. The webhook fires automatically and Devin starts working on a fix. Check the dashboard at `http://localhost:8000` for progress.

### Manual — trigger a fix for an existing issue

```bash
curl -X POST http://localhost:8000/fix/1
```

The same call retries an issue whose last attempt has status `failed`, `blocked`,
`timeout` or `interrupted`. The previous Devin session is terminated first.
For an issue that is active or `finished`, it returns `409 Conflict`.

### Test the webhook locally

```bash
export GITHUB_WEBHOOK_SECRET=...   # same value as the orchestrator
export TARGET_REPO=your-github-org/superset
python scripts/send_signed_webhook.py --number 1 --id 123456 --title "Fix bug"
python scripts/send_signed_webhook.py --number 1 --id 123456   # -> "duplicate"
python scripts/send_signed_webhook.py --number 1 --id 123456 --bad-signature   # -> 401
```

### Sync a stuck session

If a session is stuck on `running` after the PR was already created:

```bash
curl -X POST http://localhost:8000/sessions/{session_id}/sync
```

---

## Running the tests

```bash
pip install -r requirements.txt
pytest
```

The tests use a temporary database and fake Devin and GitHub APIs. They make no
network calls and need no API keys.

---

## API reference

| Method | Path | Description |
|--------|------|-------------|
| `POST` | `/fix/{issue_number}` | Trigger a fix for an existing issue, or retry a failed / timed-out one |
| `POST` | `/webhook/github` | GitHub webhook receiver |
| `POST` | `/sessions/{id}/sync` | Sync a session's status from Devin/GitHub |
| `GET`  | `/sessions` | List all Devin sessions (JSON) |
| `GET`  | `/tasks` | List one row per issue: status, attempts, current session (JSON) |
| `GET`  | `/health` | Health check |
| `GET`  | `/` | Observability dashboard |

---

## Security and duplicate protection

**Webhook signature.** Every request to `/webhook/github` must carry a valid
`X-Hub-Signature-256` header: an HMAC-SHA256 of the raw body with
`GITHUB_WEBHOOK_SECRET`. Other requests get `401`. Events for any repository
other than `TARGET_REPO` are ignored, and Devin always works on `TARGET_REPO`.

**One Devin session per issue.** Each issue is claimed in the `issue_tasks` table,
keyed by GitHub's global issue `id`, *before* any Devin call. The claim is one
atomic SQL insert, so repeated or simultaneous webhooks start only one session.

| Issue status | Meaning | Picked up again? |
|--------------|---------|------------------|
| `claimed`, `running` | Work in progress | No |
| `finished` | PR found, or Devin finished | No |
| `timeout` | Session timed out after all automatic retries | Yes, with `POST /fix/{n}` |
| `failed`, `blocked` | Devin failed or needs input; or session creation failed | Yes, with `POST /fix/{n}` |
| `interrupted` | The orchestrator restarted during the work | Yes, with `POST /fix/{n}` |

**Timeouts.** When a session reaches `SESSION_TIMEOUT_SECONDS`, it is terminated
and a new session starts, up to `MAX_TIMEOUT_RETRIES` times. API calls that time
out are retried with backoff. Session creation sends an `idempotency_key`
(`issue-<id>-attempt-<n>`), so a retried request does not create a second session.

## Prompts

The prompt sent to Devin is built from two templates in `app/prompt_templates/`:

- `system.md` — fixed rules: role, branch name, file limit, tests, PR format, security rules
- `fix_issue.md` — the task: the issue title and body between random markers

The issue text is treated as untrusted input. It is cut at 8,000 characters.
When you change a template, change `PROMPT_VERSION` in `app/prompts.py`. Each
session stores the version it used.

---

## Project structure

```
.
├── app/
│   ├── main.py              # FastAPI app: endpoints and background work
│   ├── db.py                # SQLite tables and atomic issue claims
│   ├── security.py          # GitHub webhook signature check
│   ├── prompts.py           # builds the Devin prompt from the templates
│   └── prompt_templates/
│       ├── system.md        # fixed rules for Devin
│       └── fix_issue.md     # per-issue task
├── dashboard/
│   └── index.html     # Observability dashboard (vanilla JS)
├── scripts/
│   └── send_signed_webhook.py   # send a signed test webhook
├── tests/
├── Dockerfile
├── docker-compose.yml
├── requirements.txt
└── .env.example
```

---

## When will it fail?

- **Timeout** — a session runs longer than `SESSION_TIMEOUT_SECONDS`. It is retried automatically up to `MAX_TIMEOUT_RETRIES` times, then marked `timeout`
- **Blocked** — Devin needs human input mid-session; the issue is marked `blocked` and can be retried with `POST /fix/{n}`
- **Devin API down** — session creation is retried, then the issue is marked `failed` with the error in `/tasks`
- **Orchestrator restart** — background work is lost; active issues are marked `interrupted` at startup
- **No GitHub access** — Devin can't push a branch or open a PR if its GitHub integration isn't configured
- **GitHub rate limit** — GitHub API calls carry no token, so they are limited to 60 per hour. While the limit is reached, the PR check is skipped and only the Devin status is used

---

## Known limitations

- **No authentication on `/fix`, `/tasks`, `/sessions` or the dashboard.** Anyone who can reach the service can start Devin sessions and read issue data. Put these behind authentication or an internal network.
- **The PR author is not checked.** Any open PR whose body references `#<n>` marks issue `<n>` as finished, including PRs from forks.
- **GitHub API calls are anonymous.** They are limited to 60 per hour and cannot read a private repository.
- **Status is polled, not pushed.** Each active issue makes about 2 API calls every `POLL_INTERVAL_SECONDS`.
- **Background work is in memory.** After a restart, active issues are marked `interrupted` and must be retried with `POST /fix/{n}`.
- **The dashboard shows sessions only**, not the per-issue data from `/tasks`. Issue titles are inserted into the page without HTML escaping.
- **Devin v1 API.** This version is deprecated. The `idempotency_key` field is taken from Devin's documentation and has not been tested against the live API.
