"""GitHub webhook signature verification (X-Hub-Signature-256)."""
from __future__ import annotations

import hashlib
import hmac


def sign(secret: str, body: bytes) -> str:
    """Return the header value GitHub would send for this body."""
    return "sha256=" + hmac.new(secret.encode(), body, hashlib.sha256).hexdigest()


def verify_github_signature(secret: str, body: bytes, signature_header: str | None) -> bool:
    """Return True only if the header is a valid HMAC-SHA256 of the raw body.

    Fails closed: an empty secret or a missing header is always rejected.
    ``body`` must be the raw request bytes, before any JSON parsing.
    """
    if not secret or not signature_header or not signature_header.startswith("sha256="):
        return False
    return hmac.compare_digest(sign(secret, body), signature_header)
