"""可信身份：HMAC-SHA256 签名请求（与 credit_exchange 同一套约定）。

每个写请求带：

    X-School-Id   学校身份
    X-Timestamp   UTC ISO-8601 时间戳（±5 分钟窗口）
    X-Nonce       一次性随机串（SQLite 重放缓存）
    X-Signature   对签名串的 hex HMAC-SHA256

签名串::

    f"{METHOD}\\n{path}\\n{school_id}\\n{timestamp}\\n{nonce}\\n{sha256(body)}"

业务幂等不依赖 nonce：每个写请求体内还须带全局唯一的 ``op_id``（业务操作号）。
原样重放返回原结果；同号改内容（请求体哈希变化）拒绝。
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
    return abs(utcnow() - dt) <= SKEW
