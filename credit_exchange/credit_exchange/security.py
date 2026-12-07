"""Trust and identity: HMAC-SHA256 signed HTTP requests.

Authentication model
--------------------
Each school holds a pre-provisioned random secret (see ``seed.py``).  Every
mutating request must carry these headers::

    X-School-Id   school identity
    X-Timestamp   UTC ISO-8601 timestamp (skew window 5 minutes)
    X-Nonce       unique random token (replay cache in SQLite)
    X-Signature   hex HMAC-SHA256 of the canonical signing string

Signing string::

    f"{METHOD}\\n{path}\\n{school_id}\\n{timestamp}\\n{nonce}\\n{sha256(body)}"

Rules that bind *both* schools additionally carry the other school's
signature of the same string inside the JSON body field ``counter_signatures``
(mapping school_id -> hex signature), so a receiving-school rule can only be
installed when the origin school has also signed it, and vice versa.
"""
from __future__ import annotations

import hashlib
import hmac
import secrets
from datetime import datetime, timedelta, timezone

SKEW = timedelta(minutes=5)
BODY_MAX = 1 << 20  # 1 MiB


def utcnow() -> datetime:
    return datetime.now(timezone.utc)


def now_iso() -> str:
    return utcnow().replace(microsecond=0).isoformat()


def sha256_hex(data: bytes) -> str:
    return hashlib.sha256(data).hexdigest()


def canonical_json(obj) -> bytes:
    """Deterministic JSON encoding used for hashes and stored payloads."""
    import json

    return json.dumps(obj, sort_keys=True, separators=(",", ":"),
                      ensure_ascii=False).encode("utf-8")


def signing_string(method: str, path: str, school_id: str, timestamp: str,
                   nonce: str, body: bytes) -> bytes:
    return b"\n".join(
        [
            method.upper().encode(),
            path.encode(),
            school_id.encode(),
            timestamp.encode(),
            nonce.encode(),
            sha256_hex(body).encode(),
        ]
    )


def sign(method: str, path: str, school_id: str, secret: str, timestamp: str,
         nonce: str, body: bytes) -> str:
    msg = signing_string(method, path, school_id, timestamp, nonce, body)
    return hmac.new(secret.encode(), msg, hashlib.sha256).hexdigest()


def verify_signature(secret: str, signature: str, method: str, path: str,
                     school_id: str, timestamp: str, nonce: str,
                     body: bytes) -> bool:
    expected = sign(method, path, school_id, secret, timestamp, nonce, body)
    return hmac.compare_digest(expected, signature or "")


def new_nonce() -> str:
    return secrets.token_hex(16)


def new_id(prefix: str) -> str:
    return f"{prefix}_{secrets.token_hex(10)}"


def timestamp_valid(ts: str) -> bool:
    try:
        dt = datetime.fromisoformat(ts)
    except (ValueError, TypeError):
        return False
    if dt.tzinfo is None:
        return False
    return abs(utcnow() - dt) <= SKEW
