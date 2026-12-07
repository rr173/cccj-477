"""带 HMAC 签名的命令行客户端。

示例（先 ``python -m school_settlement.server`` 起服务）::

    python -m school_settlement.client --school S-B partnerships \
        --partnership P-1 --other S-A --start-month 2026-09
    python -m school_settlement.client --school S-A fee \
        --partnership P-1 --op op-fee-1 --student X-2026-001 --amount 1000
    python -m school_settlement.client --school S-A close \
        --partnership P-1 --op op-close-1 --month 2026-09
    python -m school_settlement.client --school S-B writeoff \
        --partnership P-1 --op op-wof-1 --remittance RM-1 --amount 300
    python -m school_settlement.client --school S-B debts --partnership P-1
"""
from __future__ import annotations

import argparse
import json
import sys
import urllib.error
import urllib.request
from urllib.parse import urlsplit

from .security import canonical_json, new_nonce, now_iso, sign

DEFAULT_BASE = "http://127.0.0.1:8081"
KEYS = {
    "S-A": "origin-secret-a-0123456789abcdef",
    "S-B": "receiving-secret-b-fedcba9876543210",
}


def _request(method: str, path: str, school_id: str, body_obj: dict | None,
             base: str, keys: dict[str, str],
             co_sign: str | None = None) -> dict:
    sign_path = urlsplit(path).path
    body = b"" if body_obj is None else json.dumps(
        body_obj, ensure_ascii=False, separators=(",", ":")).encode()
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
        canonical = canonical_json(
            {k: v for k, v in body_obj.items()
             if not k.startswith(("_", "X-"))
             and k != "counter_signatures"})
        body_obj["counter_signatures"] = {
            co_sign: sign(method, sign_path, co_sign, keys[co_sign],
                          timestamp, nonce, canonical),
        }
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


def build_parser() -> argparse.ArgumentParser:
    ap = argparse.ArgumentParser(description="inter-school settlement CLI")
    ap.add_argument("--base", default=DEFAULT_BASE)
    ap.add_argument("--school", required=True, choices=sorted(KEYS))
    sub = ap.add_subparsers(dest="cmd", required=True)

    p = sub.add_parser("partnerships")
    p.add_argument("--partnership", required=True)
    p.add_argument("--other", required=True, choices=sorted(KEYS))
    p.add_argument("--start-month", required=True)
    p.add_argument("--op", required=True)

    p = sub.add_parser("fee")
    p.add_argument("--partnership", required=True)
    p.add_argument("--op", required=True)
    p.add_argument("--student", required=True)
    p.add_argument("--amount", type=int, required=True)
    p.add_argument("--fee-id", default=None)

    p = sub.add_parser("refund")
    p.add_argument("--partnership", required=True)
    p.add_argument("--op", required=True)
    p.add_argument("--fee-id", required=True)
    p.add_argument("--amount", type=int, required=True)
    p.add_argument("--refund-id", default=None)

    p = sub.add_parser("close")
    p.add_argument("--partnership", required=True)
    p.add_argument("--op", required=True)
    p.add_argument("--month", required=True)

    p = sub.add_parser("remit")
    p.add_argument("--partnership", required=True)
    p.add_argument("--op", required=True)
    p.add_argument("--remittance", required=True)
    p.add_argument("--amount", type=int, required=True)

    p = sub.add_parser("arrive")
    p.add_argument("--op", required=True)
    p.add_argument("--remittance", required=True)

    p = sub.add_parser("writeoff")
    p.add_argument("--partnership", required=True)
    p.add_argument("--op", required=True)
    p.add_argument("--remittance", required=True)
    p.add_argument("--amount", type=int, required=True)

    p = sub.add_parser("return")
    p.add_argument("--partnership", required=True)
    p.add_argument("--op", required=True)
    p.add_argument("--remittance", required=True)
    p.add_argument("--return-id", required=True)
    p.add_argument("--amount", type=int, required=True)

    # queries
    p = sub.add_parser("partnership-list")
    p = sub.add_parser("statements"); p.add_argument("--partnership", required=True)
    p = sub.add_parser("debts"); p.add_argument("--partnership", required=True)
    p = sub.add_parser("in-transit"); p.add_argument("--partnership", required=True)
    p = sub.add_parser("balances"); p.add_argument("--partnership", required=True)
    p = sub.add_parser("remittance"); p.add_argument("--remittance", required=True)
    p = sub.add_parser("debt"); p.add_argument("--debt-id", required=True)
    p = sub.add_parser("audit"); p.add_argument("--partnership", default=None)
    return ap


def main(argv: list[str] | None = None) -> int:
    args = build_parser().parse_args(argv)
    sid, base, c = args.school, args.base, args.cmd
    result: dict

    if c == "partnerships":
        a, b = sorted((sid, args.other))
        body = {"op_id": args.op, "partnership_id": args.partnership,
                "school_a": a, "school_b": b, "start_month": args.start_month}
        result = _request("POST", "/partnerships", sid, body, base, KEYS,
                          co_sign=args.other)
    elif c == "fee":
        body = {"op_id": args.op, "partnership_id": args.partnership,
                "student_id": args.student, "amount_cents": args.amount}
        if args.fee_id:
            body["fee_id"] = args.fee_id
        result = _request("POST", "/fees", sid, body, base, KEYS)
    elif c == "refund":
        body = {"op_id": args.op, "partnership_id": args.partnership,
                "fee_id": args.fee_id, "amount_cents": args.amount}
        if args.refund_id:
            body["refund_id"] = args.refund_id
        result = _request("POST", "/refunds", sid, body, base, KEYS)
    elif c == "close":
        result = _request("POST", "/close-month", sid,
                          {"op_id": args.op,
                           "partnership_id": args.partnership,
                           "month": args.month}, base, KEYS)
    elif c == "remit":
        result = _request("POST", "/remittances", sid,
                          {"op_id": args.op,
                           "partnership_id": args.partnership,
                           "remittance_id": args.remittance,
                           "amount_cents": args.amount}, base, KEYS)
    elif c == "arrive":
        result = _request("POST", "/arrivals", sid,
                          {"op_id": args.op,
                           "remittance_id": args.remittance}, base, KEYS)
    elif c == "writeoff":
        result = _request("POST", "/write-offs", sid,
                          {"op_id": args.op,
                           "partnership_id": args.partnership,
                           "remittance_id": args.remittance,
                           "amount_cents": args.amount}, base, KEYS)
    elif c == "return":
        result = _request("POST", "/bank-returns", sid,
                          {"op_id": args.op,
                           "partnership_id": args.partnership,
                           "remittance_id": args.remittance,
                           "return_id": args.return_id,
                           "amount_cents": args.amount}, base, KEYS)
    elif c == "partnership-list":
        result = _request("GET", "/partnerships", sid, None, base, KEYS)
    elif c == "statements":
        result = _request("GET", f"/statements?partnership_id={args.partnership}",
                          sid, None, base, KEYS)
    elif c == "debts":
        result = _request("GET", f"/debts?partnership_id={args.partnership}",
                          sid, None, base, KEYS)
    elif c == "in-transit":
        result = _request("GET", f"/in-transit?partnership_id={args.partnership}",
                          sid, None, base, KEYS)
    elif c == "balances":
        result = _request("GET",
                          f"/remittance-balances?partnership_id={args.partnership}",
                          sid, None, base, KEYS)
    elif c == "remittance":
        result = _request("GET", f"/remittance?remittance_id={args.remittance}",
                          sid, None, base, KEYS)
    elif c == "debt":
        result = _request("GET", f"/debt?debt_id={args.debt_id}",
                          sid, None, base, KEYS)
    elif c == "audit":
        q = f"?partnership_id={args.partnership}" if args.partnership else ""
        result = _request("GET", f"/audit{q}", sid, None, base, KEYS)
    else:  # pragma: no cover
        raise SystemExit(2)

    print(json.dumps(result, ensure_ascii=False, indent=2))
    return 0 if "error" not in result else 1


if __name__ == "__main__":
    sys.exit(main())
