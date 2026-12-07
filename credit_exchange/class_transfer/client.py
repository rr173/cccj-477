"""带 HMAC 签名的命令行客户端（也供本地示例/并发测试复用 ``_request``）。

手动示例（先 ``python -m class_transfer.seed --db data/class_transfer.db --reset``
并启动 ``python -m class_transfer.server --db data/class_transfer.db --port 8082``）::

    python -m class_transfer.client --school S-B sessions
    python -m class_transfer.client --school S-B order-create \
        --file class_transfer/req/order_swap_full.json
    python -m class_transfer.client --school S-A approve --order TO-SWAP-1 --op op-appr-a
    python -m class_transfer.client --school S-C approve --order TO-SWAP-1 --op op-appr-c
    python -m class_transfer.client --school S-B confirm --order TO-SWAP-1 --op op-confirm
    python -m class_transfer.client --school S-B roster --session CS101-A
    python -m class_transfer.client --school S-A schedule --student X-2026-001
"""
from __future__ import annotations

import argparse
import json
import sys
import urllib.error
import urllib.request
from urllib.parse import urlsplit

from .security import new_nonce, now_iso, sign

DEFAULT_BASE = "http://127.0.0.1:8082"
KEYS = {
    "S-A": "origin-secret-a-0123456789abcdef",
    "S-B": "receiving-secret-b-fedcba9876543210",
    "S-C": "origin-secret-c-2222222222222222",
    "S-D": "origin-secret-d-3333333333333333",
}


def _request(method: str, path: str, school_id: str, body_obj: dict | None,
             base: str, keys: dict[str, str] = KEYS) -> dict:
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
    req = urllib.request.Request(
        base + path, data=body if method == "POST" else None,
        headers=headers, method=method)
    try:
        with urllib.request.urlopen(req, timeout=15) as resp:
            return json.loads(resp.read().decode())
    except urllib.error.HTTPError as exc:
        return json.loads(exc.read().decode())


def _get(path: str, school: str, base: str) -> dict:
    return _request("GET", path, school, None, base)


def build_parser() -> argparse.ArgumentParser:
    ap = argparse.ArgumentParser(description="group class-transfer CLI")
    ap.add_argument("--base", default=DEFAULT_BASE)
    ap.add_argument("--school", required=True, choices=sorted(KEYS))
    sub = ap.add_subparsers(dest="cmd", required=True)

    p = sub.add_parser("session-register", help="登记实验课场次")
    p.add_argument("--op", required=True)
    p.add_argument("--session", required=True)
    p.add_argument("--course", required=True, help="课程编号")
    p.add_argument("--course-name", default="")
    p.add_argument("--start", required=True, help="ISO-8601，如 2026-09-14T08:00:00+08:00")
    p.add_argument("--end", required=True)
    p.add_argument("--capacity", type=int, required=True, help="人数上限，可为 0")

    p = sub.add_parser("capacity", help="修订场次人数上限（时间不可改）")
    p.add_argument("--op", required=True)
    p.add_argument("--session", required=True)
    p.add_argument("--capacity", type=int, required=True)

    p = sub.add_parser("enroll", help="登记交换生初始场次")
    p.add_argument("--op", required=True)
    p.add_argument("--student", required=True)
    p.add_argument("--session", required=True)

    p = sub.add_parser("order-create", help="提交成组调班单（body 为完整 JSON 文件）")
    p.add_argument("--file", required=True)

    for name, help_text in (("approve", "原校批准"), ("reject", "原校驳回"),
                            ("withdraw", "接收校撤单"), ("confirm", "接收校确认兑现")):
        p = sub.add_parser(name, help=help_text)
        p.add_argument("--op", required=True)
        p.add_argument("--order", required=True)
        p.add_argument("--reason", default=None)

    sub.add_parser("sessions", help="本校场次与实际人数")
    p = sub.add_parser("roster", help="场次实际名单")
    p.add_argument("--session", required=True)
    p = sub.add_parser("schedule", help="有交换关系学生的实际课表")
    p.add_argument("--student", required=True)
    sub.add_parser("students", help="与本校有交换关系的学生")
    p = sub.add_parser("orders", help="本校参与的调班单与审批进度")
    p.add_argument("--status", default=None,
                  choices=["PENDING", "READY", "CONFIRMED", "WITHDRAWN", "REJECTED"])
    p = sub.add_parser("order", help="调班单详情")
    p.add_argument("--order", required=True)
    p = sub.add_parser("audit", help="本校成功办理操作顺序")
    p.add_argument("--ref", default=None)
    return ap


def main(argv: list[str] | None = None) -> int:
    args = build_parser().parse_args(argv)
    sid, base, c = args.school, args.base, args.cmd
    result: dict

    if c == "session-register":
        result = _request("POST", "/sessions", sid, {
            "op_id": args.op, "session_id": args.session,
            "course_code": args.course, "course_name": args.course_name,
            "start_at": args.start, "end_at": args.end,
            "capacity": args.capacity}, base)
    elif c == "capacity":
        result = _request("POST", "/session-capacity", sid, {
            "op_id": args.op, "session_id": args.session,
            "capacity": args.capacity}, base)
    elif c == "enroll":
        result = _request("POST", "/enrollments", sid, {
            "op_id": args.op, "student_id": args.student,
            "session_id": args.session}, base)
    elif c == "order-create":
        with open(args.file, "r", encoding="utf-8") as fh:
            body = json.load(fh)
        result = _request("POST", "/transfer-orders", sid, body, base)
    elif c in ("approve", "reject", "withdraw", "confirm"):
        path = {
            "approve": "/order-approve", "reject": "/order-reject",
            "withdraw": "/order-withdraw", "confirm": "/order-confirm",
        }[c]
        body = {"op_id": args.op, "order_id": args.order}
        if c in ("reject", "withdraw") and args.reason is not None:
            body["reason"] = args.reason
        result = _request("POST", path, sid, body, base)
    elif c == "sessions":
        result = _get("/sessions", sid, base)
    elif c == "roster":
        result = _get(f"/session-roster?session_id={args.session}", sid, base)
    elif c == "schedule":
        result = _get(f"/student-schedule?student_id={args.student}", sid, base)
    elif c == "students":
        result = _get("/students", sid, base)
    elif c == "orders":
        q = f"?status={args.status}" if args.status else ""
        result = _get(f"/orders{q}", sid, base)
    elif c == "order":
        result = _get(f"/order?order_id={args.order}", sid, base)
    elif c == "audit":
        q = f"?ref_id={args.ref}" if args.ref else ""
        result = _get(f"/audit{q}", sid, base)
    else:  # pragma: no cover
        raise SystemExit(2)

    print(json.dumps(result, ensure_ascii=False, indent=2))
    return 1 if "error" in result else 0


if __name__ == "__main__":
    sys.exit(main())
