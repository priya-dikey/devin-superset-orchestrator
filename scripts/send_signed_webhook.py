"""Send a signed GitHub `issues.opened` webhook to the orchestrator.

Use it to test the HMAC check and duplicate protection without GitHub.

    GITHUB_WEBHOOK_SECRET=... TARGET_REPO=org/superset \
        python scripts/send_signed_webhook.py --number 1 --id 123456 --title "Fix bug"

Send the same --id twice to see the second request return "duplicate".
Add --bad-signature to see the request rejected with HTTP 401.
"""
import argparse
import hashlib
import hmac
import json
import os
import sys
import uuid

import httpx


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    parser.add_argument("--url", default="http://localhost:8000/webhook/github")
    parser.add_argument("--number", type=int, required=True, help="issue number")
    parser.add_argument("--id", type=int, required=True, help="GitHub issue id")
    parser.add_argument("--title", default="Test issue")
    parser.add_argument("--body", default="Test body")
    parser.add_argument("--repo", default=os.getenv("TARGET_REPO", ""))
    parser.add_argument("--bad-signature", action="store_true")
    args = parser.parse_args()

    secret = os.getenv("GITHUB_WEBHOOK_SECRET", "")
    if not secret:
        print("Set GITHUB_WEBHOOK_SECRET to the same value the orchestrator uses.")
        return 2

    body = json.dumps({
        "action": "opened",
        "issue": {"id": args.id, "number": args.number, "title": args.title, "body": args.body},
        "repository": {"full_name": args.repo},
    }).encode()
    signature = "sha256=" + hmac.new(secret.encode(), body, hashlib.sha256).hexdigest()
    if args.bad_signature:
        signature = "sha256=" + "0" * 64

    r = httpx.post(args.url, content=body, headers={
        "Content-Type": "application/json",
        "X-GitHub-Event": "issues",
        "X-GitHub-Delivery": str(uuid.uuid4()),
        "X-Hub-Signature-256": signature,
    })
    print(r.status_code, r.text)
    return 0 if r.status_code < 400 else 1


if __name__ == "__main__":
    sys.exit(main())
