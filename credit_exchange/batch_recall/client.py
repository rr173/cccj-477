"""带 HMAC 签名的命令行客户端（也供本地示例/并发测试复用 ``_request``）。

手动示例（先 ``python -m batch_recall.seed --db data/batch_recall.db --reset``
并启动 ``python -m batch_recall.server --db data/batch_recall.db --port 8083``）::

    python -m batch_recall.client --school S-A model --op op-m1 --model ADP-9 --name 转接头
    python -m batch_recall.client --school S-A batch --op op-b1 --model ADP-9 \
        --batch B-2026-1 --qty 10 --pkg PKG-B1
    python -m batch_recall.client --school S-A recall --op op-rc1 --model ADP-9 --batch B-2026-1
    python -m batch_recall.client --school S-A packages --model ADP-9
"""
from __future__ import annotations

import argparse
import json
import sys
import urllib.error
import urllib.request
from urllib.parse import urlsplit

from .security import new_nonce, now_iso, sign

DEFAULT_BASE = "http://127.0.0.1:8083"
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
    ap = argparse.ArgumentParser(description="batch-recall CLI")
    ap.add_argument("--base", default=DEFAULT_BASE)
    ap.add_argument("--school", required=True, choices=sorted(KEYS))
    sub = ap.add_subparsers(dest="cmd", required=True)

    p = sub.add_parser("model", help="负责校登记型号")
    p.add_argument("--op", required=True)
    p.add_argument("--model", required=True)
    p.add_argument("--name", default="")

    p = sub.add_parser("batch", help="负责校登记本校入库原批次（=一包）")
    p.add_argument("--op", required=True)
    p.add_argument("--model", required=True)
    p.add_argument("--batch", required=True)
    p.add_argument("--qty", type=int, required=True)
    p.add_argument("--pkg", default=None)

    p = sub.add_parser("repack", help="当前持有校拆开重装（body 为完整 JSON 文件）")
    p.add_argument("--file", required=True)

    p = sub.add_parser("transfer", help="当前持有校整包转交")
    p.add_argument("--op", required=True)
    p.add_argument("--pkg", required=True)
    p.add_argument("--to", required=True)

    p = sub.add_parser("recall", help="负责校发布召回批次")
    p.add_argument("--op", required=True)
    p.add_argument("--model", required=True)
    p.add_argument("--batch", required=True)
    p.add_argument("--recall-id", default=None)

    p = sub.add_parser("count", help="当前持有校补录/更正盘点召回件数")
    p.add_argument("--op", required=True)
    p.add_argument("--pkg", required=True)
    p.add_argument("--qty", type=int, required=True)

    p = sub.add_parser("revoke", help="原盘点学校撤销自己的盘点")
    p.add_argument("--op", required=True)
    p.add_argument("--pkg", required=True)

    p = sub.add_parser("packages", help="型号在库包（负责校看各校，他校只看自己）")
    p.add_argument("--model", required=True)
    p = sub.add_parser("overview", help="负责校召回总览")
    p.add_argument("--model", required=True)
    p = sub.add_parser("package", help="单包详情（含谱系/转交/盘点历史）")
    p.add_argument("--pkg", required=True)
    p = sub.add_parser("history", help="单包盘点历史")
    p.add_argument("--pkg", required=True)
    p = sub.add_parser("audit", help="本校成功办理操作顺序")
    p.add_argument("--ref", default=None)
    return ap


def main(argv: list[str] | None = None) -> int:
    args = build_parser().parse_args(argv)
    sid, base, c = args.school, args.base, args.cmd
    result: dict

    if c == "model":
        result = _request("POST", "/models", sid, {
            "op_id": args.op, "model_id": args.model, "name": args.name}, base)
    elif c == "batch":
        body = {"op_id": args.op, "model_id": args.model,
                "batch_id": args.batch, "quantity": args.qty}
        if args.pkg:
            body["package_id"] = args.pkg
        result = _request("POST", "/batches", sid, body, base)
    elif c == "repack":
        with open(args.file, "r", encoding="utf-8") as fh:
            body = json.load(fh)
        result = _request("POST", "/repack", sid, body, base)
    elif c == "transfer":
        result = _request("POST", "/transfers", sid, {
            "op_id": args.op, "package_id": args.pkg,
            "to_school": args.to}, base)
    elif c == "recall":
        body = {"op_id": args.op, "model_id": args.model,
                "batch_id": args.batch}
        if args.recall_id:
            body["recall_id"] = args.recall_id
        result = _request("POST", "/recalls", sid, body, base)
    elif c == "count":
        result = _request("POST", "/inventories", sid, {
            "op_id": args.op, "package_id": args.pkg,
            "recalled_qty": args.qty}, base)
    elif c == "revoke":
        result = _request("POST", "/inventory-revoke", sid, {
            "op_id": args.op, "package_id": args.pkg}, base)
    elif c == "packages":
        result = _get(f"/packages?model_id={args.model}", sid, base)
    elif c == "overview":
        result = _get(f"/recall-overview?model_id={args.model}", sid, base)
    elif c == "package":
        result = _get(f"/package?package_id={args.pkg}", sid, base)
    elif c == "history":
        result = _get(f"/inventory-history?package_id={args.pkg}", sid, base)
    elif c == "audit":
        q = f"?ref_id={args.ref}" if args.ref else ""
        result = _get(f"/audit{q}", sid, base)
    else:  # pragma: no cover
        raise SystemExit(2)

    print(json.dumps(result, ensure_ascii=False, indent=2))
    return 1 if "error" in result else 0


if __name__ == "__main__":
    sys.exit(main())
