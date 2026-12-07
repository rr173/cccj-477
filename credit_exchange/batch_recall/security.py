"""可信身份：HMAC-SHA256 签名 HTTP 请求（与仓库另两个子包同一套约定）。

每个写请求带这些头::

    X-School-Id   学校身份
    X-Timestamp   带时区 ISO-8601 时间戳（±5 分钟窗口）
    X-Nonce       一次性随机串（SQLite nonces 表防重放）
    X-Signature   对签名串的 hex HMAC-SHA256

业务幂等不依赖 nonce：每个写请求体还须带按学校签发的业务操作号 ``op_id``
（``op_log`` 以 (school_id, op_id) 为幂等键）。原样重放返回原结果；同号改
内容或换办理事项拒绝。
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
    """用于哈希与留档的确定性 JSON 编码。"""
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
    return abs(utcnow() - dt.astimezone(timezone.utc)) <= SKEW
