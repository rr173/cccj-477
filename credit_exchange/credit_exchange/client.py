"""Command-line client with HMAC request signing.

Examples (server started with ``python -m credit_exchange.server``)::

    python -m credit_exchange.client --school S-A submit --file req/submit.json
    python -m credit_exchange.client --school S-B rules --file req/rule_v1.json --co-sign S-A
    python -m credit_exchange.client --school S-B precheck --student X-2026-001
    python -m credit_exchange.client --school S-A attest --student X-2026-001 --kind ORIGIN_LOCK
    python -m credit_exchange.client --school S-B attest --student X-2026-001 --kind RECEIVING_LOCK
    python -m credit_exchange.client --school S-B certify --student X-2026-001
    python -m credit_exchange.client --school S-A appeal --file req/appeal_item.json
    python -m credit_exchange.client --school S-A report --student X-2026-001
"""
from __future__ import annotations

import argparse
import json
import sys
import urllib.error
import urllib.request
from pathlib import Path
from urllib.parse import urlsplit

from .security import canonical_json, new_nonce, now_iso, sign

DEFAULT_BASE = "http://127.0.0.1:8080"
KEYS = {
    "S-A": "origin-secret-a-0123456789abcdef",
    "S-B": "receiving-secret-b-fedcba9876543210",
}


def _request(method: str, path: str, school_id: str, body_obj: dict | None,
             base: str, keys: dict[str, str],
             co_sign: str | None = None) -> dict:
    # the server signs the path only (no query string)
    sign_path = urlsplit(path).path
    body = b"" if body_obj is None else json.dumps(
        body_obj, ensure_ascii=False, separators=(",", ":")
    ).encode()
    timestamp, nonce = now_iso(), new_nonce()
    headers = {
        "Content-Type": "application/json; charset=utf-8",
        "X-School-Id": school_id,
        "X-Timestamp": timestamp,
        "X-Nonce": nonce,
        "X-Signature": sign(method, sign_path, school_id, keys[school_id],
                            timestamp, nonce, body),
    }
    if co_sign and body_obj is not None:
        # both schools sign the canonical rule document; the primary
        # signature is recomputed over the final envelope carrying the
        # counter signature, exactly as the server verifies it
        canonical = canonical_json(
            {k: v for k, v in body_obj.items()
             if not k.startswith(("_", "X-"))
             and k != "counter_signatures"})
        counters: dict = {}
        counters[co_sign] = sign(method, sign_path, co_sign, keys[co_sign],
                                 timestamp, nonce, canonical)
        body_obj["counter_signatures"] = counters
        body = json.dumps(body_obj, ensure_ascii=False,
                          separators=(",", ":")).encode()
        headers["X-Signature"] = sign(method, sign_path, school_id,
                                      keys[school_id], timestamp, nonce, body)
    req = urllib.request.Request(base + path, data=body if method == "POST"
                                 else None, headers=headers, method=method)
    try:
        with urllib.request.urlopen(req, timeout=10) as resp:
            return json.loads(resp.read().decode())
    except urllib.error.HTTPError as exc:
        return json.loads(exc.read().decode())


def _load(path: str | None) -> dict:
    if not path:
        return {}
    return json.loads(Path(path).read_text(encoding="utf-8"))


def build_parser() -> argparse.ArgumentParser:
    ap = argparse.ArgumentParser(description="credit-exchange CLI client")
    ap.add_argument("--base", default=DEFAULT_BASE)
    ap.add_argument("--school", required=True, choices=sorted(KEYS))
    sub = ap.add_subparsers(dest="cmd", required=True)

    p = sub.add_parser("submit"); p.add_argument("--file", required=True)
    p = sub.add_parser("rules"); p.add_argument("--file", required=True)
    p.add_argument("--co-sign", default=None, choices=sorted(KEYS))

    p = sub.add_parser("precheck"); p.add_argument("--student", required=True)
    p = sub.add_parser("attest")
    p.add_argument("--student", required=True)
    p.add_argument("--kind", required=True,
                   choices=["ORIGIN_LOCK", "RECEIVING_LOCK"])
    p = sub.add_parser("certify"); p.add_argument("--student", required=True)
    p = sub.add_parser("appeal"); p.add_argument("--file", required=True)
    p = sub.add_parser("report"); p.add_argument("--student", required=True)
    return ap


def main(argv: list[str] | None = None) -> int:
    args = build_parser().parse_args(argv)
    sid, base = args.school, args.base
    if args.cmd == "submit":
        result = _request("POST", "/submit", sid, _load(args.file), base, KEYS)
    elif args.cmd == "rules":
        result = _request("POST", "/rules", sid, _load(args.file), base, KEYS,
                          co_sign=args.co_sign)
    elif args.cmd == "precheck":
        result = _request("POST", "/precheck", sid,
                          {"student_id": args.student}, base, KEYS)
    elif args.cmd == "attest":
        result = _request("POST", "/attest", sid,
                          {"student_id": args.student, "kind": args.kind},
                          base, KEYS)
    elif args.cmd == "certify":
        result = _request("POST", "/certify", sid,
                          {"student_id": args.student}, base, KEYS)
    elif args.cmd == "appeal":
        result = _request("POST", "/appeal", sid, _load(args.file), base, KEYS)
    elif args.cmd == "report":
        result = _request("GET", f"/report?student_id={args.student}",
                          sid, None, base, KEYS)
    else:  # pragma: no cover
        raise SystemExit(2)
    print(json.dumps(result, ensure_ascii=False, indent=2))
    return 0 if "error" not in result else 1


if __name__ == "__main__":
    sys.exit(main())
