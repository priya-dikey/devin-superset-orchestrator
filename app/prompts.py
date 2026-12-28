"""Builds the prompt sent to Devin from two template files.

- prompt_templates/system.md    fixed rules (role, branch, PR format, security)
- prompt_templates/fix_issue.md per-issue task with the untrusted issue text

The Devin v1 API takes one ``prompt`` string, so the two parts are joined.
Templates use ``string.Template`` ($name) and not ``str.format``: the JSON
example in system.md contains braces, which ``str.format`` would reject.
"""
from __future__ import annotations

import secrets
from pathlib import Path
from string import Template

# Change this value when you change a template. It is stored with each session.
PROMPT_VERSION = "fix-issue-v1"

MAX_ISSUE_BODY_CHARS = 8000
MAX_FILES_CHANGED = 3

_TEMPLATE_DIR = Path(__file__).parent / "prompt_templates"
SYSTEM_TEMPLATE = Template((_TEMPLATE_DIR / "system.md").read_text(encoding="utf-8"))
TASK_TEMPLATE = Template((_TEMPLATE_DIR / "fix_issue.md").read_text(encoding="utf-8"))


def _truncate(text: str, limit: int) -> str:
    if len(text) <= limit:
        return text
    return text[:limit] + f"\n[truncated: original length {len(text)} characters]"


def build_prompt(
    *,
    repo: str,
    issue_number: int,
    issue_title: str,
    issue_body: str | None,
    fence: str | None = None,
) -> str:
    """Return the full prompt: system rules, a separator, then the task."""
    fence = fence or secrets.token_hex(8)
    system = SYSTEM_TEMPLATE.substitute(
        repo=repo,
        issue_number=issue_number,
        max_files_changed=MAX_FILES_CHANGED,
    )
    task = TASK_TEMPLATE.substitute(
        repo=repo,
        issue_number=issue_number,
        fence=fence,
        issue_title=(issue_title or "").strip() or "(no title)",
        issue_body=_truncate((issue_body or "").strip(), MAX_ISSUE_BODY_CHARS)
        or "(no description provided)",
    )
    return f"{system.rstrip()}\n\n---\n\n{task.rstrip()}\n"
