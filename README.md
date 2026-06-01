# Devin Superset Orchestrator

An event-driven automation that uses the [Devin API](https://docs.devin.ai/api-reference/overview) to automatically fix GitHub issues in a repository by opening pull requests.

Built for the Cognition take-home challenge. Targets a fork of [apache/superset](https://github.com/apache/superset).

---

## How it works

When a GitHub issue is opened, the orchestrator spawns a Devin session that reads the issue, implements a fix, and opens a pull request.

```
GitHub issue opened
        │
        ▼
FastAPI orchestrator (Docker)
  ├─ POST /webhook/github   — receives GitHub webhook
  ├─ POST /fix/{issue}      — manually trigger a fix for an existing issue
  └─ GET  /sessions         — observability API
        │
        ▼
Devin API
  └─ Fixer session  → clones repo, fixes issue, opens PR
        │
        ▼
SQLite (sessions.db)  →  Dashboard at :8000/
```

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

### 3. Start the service

```bash
docker compose up --build
```

The orchestrator runs at `http://localhost:8000`.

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

### Sync a stuck session

If a session is stuck on `running` after the PR was already created:

```bash
curl -X POST http://localhost:8000/sessions/{session_id}/sync
```

---

## API reference

| Method | Path | Description |
|--------|------|-------------|
| `POST` | `/fix/{issue_number}` | Manually trigger a fix for an existing issue |
| `POST` | `/webhook/github` | GitHub webhook receiver |
| `POST` | `/sessions/{id}/sync` | Sync a session's status from Devin/GitHub |
| `GET`  | `/sessions` | List all sessions (JSON) |
| `GET`  | `/health` | Health check |
| `GET`  | `/` | Observability dashboard |

---

## Project structure

```
.
├── app/
│   └── main.py        # FastAPI app — all logic lives here
├── dashboard/
│   └── index.html     # Observability dashboard (vanilla JS)
├── Dockerfile
├── docker-compose.yml
├── requirements.txt
└── .env.example
```

---

## When will it fail?

- **Timeout** — session runs longer than 1 hour (Superset is a large repo)
- **Blocked** — Devin needs human input mid-session; status stays `running` until synced manually
- **Devin API down** — `create_session` fails silently; session never appears in the dashboard
- **No GitHub access** — Devin can't push a branch or open a PR if its GitHub integration isn't configured
