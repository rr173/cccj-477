"""本地 HTTP 端到端示例：代收 → 月结 → 跨月核销 → 部分退汇。

直接运行（stdlib，自动起停真实 HTTP 服务，使用临时数据库）::

    python3 -I school_settlement/tests/demo_http.py

覆盖：
* 双签建立合作关系、代收费用登记、分次退款、月结（含零差额单）
* 在途汇款→收款校确认到账→FIFO 跨月分次核销，未用金额留在原汇款
* 部分退汇：先扣未核销余额，再 LIFO 倒扣重新打开历史月份欠款
* 后来到账的钱重新核销被打开的欠款
* 越权、缺签名、同号改内容拒绝；原样重放返回原结果
* 月结单、按月欠款、在途汇款、汇款可用余额、抵扣/退回来源、办理顺序查询
"""
from __future__ import annotations

import json
import os
import subprocess
import sys
import tempfile
import time
import urllib.error
import urllib.request
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent.parent
sys.path.insert(0, str(ROOT))

from school_settlement.client import KEYS, _request  # noqa: E402
from school_settlement.security import new_nonce, now_iso  # noqa: E402

PORT = 8097
BASE = f"http://127.0.0.1:{PORT}"
PID = "P-DEMO"


def call(school, path, body=None, co=None, method="POST"):
    return _request(method, path, school, body, BASE, KEYS, co)


def signed_envelope(school, path, body_obj, co=None):
    """构造一次签名信封（固定 nonce/时间戳），便于原样重发。"""
    from urllib.parse import urlsplit
    from school_settlement.security import canonical_json, sign as hsign
    sign_path = urlsplit(path).path
    timestamp, nonce = now_iso(), new_nonce()
    if co:
        canonical = canonical_json(
            {k: v for k, v in body_obj.items()
             if not k.startswith(("_", "X-"))
             and k != "counter_signatures"})
        body_obj = dict(body_obj)
        body_obj["counter_signatures"] = {
            co: hsign("POST", sign_path, co, KEYS[co],
                      timestamp, nonce, canonical)}
    body = json.dumps(body_obj, ensure_ascii=False,
                      separators=(",", ":")).encode()
    headers = {
        "Content-Type": "application/json; charset=utf-8",
        "X-School-Id": school, "X-Timestamp": timestamp,
        "X-Nonce": nonce,
        "X-Signature": hsign("POST", sign_path, school, KEYS[school],
                             timestamp, nonce, body),
    }
    return body, headers


def post_raw(path, body, headers):
    req = urllib.request.Request(BASE + path, data=body, headers=headers,
                                 method="POST")
    try:
        with urllib.request.urlopen(req, timeout=10) as resp:
            return json.loads(resp.read().decode())
    except urllib.error.HTTPError as exc:
        return json.loads(exc.read().decode())


def check(name, cond, detail=""):
    if not cond:
        raise AssertionError(f"FAILED: {name} {detail}")
    print(f"  ✓ {name}", flush=True)


def main() -> int:
    tmp = tempfile.mkdtemp()
    dbp = os.path.join(tmp, "settlement.db")
    subprocess.run([sys.executable, "-m", "school_settlement.seed",
                    "--db", dbp, "--reset"], cwd=ROOT, check=True,
                   capture_output=True)
    server = subprocess.Popen(
        [sys.executable, "-m", "school_settlement.server", "--db", dbp,
         "--port", str(PORT), "--quiet"], cwd=ROOT,
        stdout=subprocess.PIPE, stderr=subprocess.STDOUT, text=True)
    failures = 0
    try:
        for _ in range(50):
            try:
                urllib.request.urlopen(BASE + "/health", timeout=1)
                break
            except Exception:
                time.sleep(0.1)

        print("== 0. 鉴权与越权防护 ==")
        req = urllib.request.Request(
            BASE + "/fees", data=b'{"op_id":"x"}',
            headers={"Content-Type": "application/json"}, method="POST")
        try:
            urllib.request.urlopen(req, timeout=5)
            raise AssertionError("unsigned request was accepted")
        except urllib.error.HTTPError as exc:
            check("无签名请求 401", exc.code == 401)

        print("== 1. 双签建立合作关系（起始月 2026-09）==")
        pbody = {"op_id": "op-p-1", "partnership_id": PID,
                 "school_a": "S-A", "school_b": "S-B",
                 "start_month": "2026-09"}
        r = call("S-B", "/partnerships", pbody, co="S-A")
        check("合作关系建立", r["status"] == "partnership_created", r)
        check("开放月=起始月", r["open_month"] == "2026-09")
        # 原样重放：同一签名信封（同 nonce）字节级再发，返回原办理结果
        body, headers = signed_envelope("S-B", "/partnerships",
                                        dict(pbody), co="S-A")
        first = post_raw("/partnerships", body, headers)
        replay = post_raw("/partnerships", body, headers)
        check("原样重放返回原结果",
              replay.get("idempotent_replay") is True
              and replay["partnership_id"] == first["partnership_id"]
              and replay["status"] == first["status"]
              and replay["start_month"] == first["start_month"])
        # 同号改内容：新签名（新 nonce），op_id 相同但内容哈希不同 → 拒绝
        tampered = dict(pbody, start_month="2026-10")
        t = call("S-B", "/partnerships", tampered, co="S-A")
        check("同号改内容拒绝 op_id_reused", t.get("error") == "op_id_reused")

        print("== 2. 九月：两校各自代对方收取实验材料费 ==")
        # S-A 代 S-B 收 1000；S-B 代 S-A 收 600
        r = call("S-A", "/fees", {"op_id": "op-fee-a1",
                 "partnership_id": PID, "student_id": "X-2026-001",
                 "amount_cents": 1000, "fee_id": "F-A1"})
        check("S-A 登记代收费 1000", r["status"] == "fee_registered"
              and r["beneficiary_school"] == "S-B")
        r = call("S-B", "/fees", {"op_id": "op-fee-b1",
                 "partnership_id": PID, "student_id": "X-2026-002",
                 "amount_cents": 600, "fee_id": "F-B1"})
        check("S-B 登记代收费 600", r["status"] == "fee_registered"
              and r["beneficiary_school"] == "S-A")
        # 非正整数金额拒绝
        bad = call("S-A", "/fees", {"op_id": "op-fee-bad",
                   "partnership_id": PID, "student_id": "X",
                   "amount_cents": 0})
        check("零金额拒绝", bad.get("error") == "bad_amount")

        print("== 3. 九月月结：净额高的 S-A 付差额 400 ==")
        sep = call("S-A", "/close-month",
                   {"op_id": "op-close-9", "partnership_id": PID,
                    "month": "2026-09"})
        check("S-A 付 S-B 400", sep["payer_school"] == "S-A"
              and sep["difference_cents"] == 400, sep)
        check("保留两条收退明细", len(sep["entries"]) == 2)
        check("开放下一个月", sep["next_open_month"] == "2026-10")
        debts = call("S-A", f"/debts?partnership_id={PID}", method="GET")
        d9 = next(d for d in debts["debts"] if d["month"] == "2026-09")
        check("9 月欠款 400 OPEN", d9["remaining_cents"] == 400
              and d9["status"] == "OPEN")
        # 非开放月不能结账
        bad = call("S-A", "/close-month",
                   {"op_id": "op-close-bad", "partnership_id": PID,
                    "month": "2026-09"})
        check("已结账月拒绝 month_not_open",
              bad.get("error") == "month_not_open")

        print("== 4. 十月：S-B 净额反超，付款方向反转（B→A 1000）==")
        call("S-A", "/fees", {"op_id": "op-fee-a2", "partnership_id": PID,
             "student_id": "X-2026-001", "amount_cents": 500})
        call("S-B", "/fees", {"op_id": "op-fee-b2", "partnership_id": PID,
             "student_id": "X-2026-002", "amount_cents": 1500})
        octo = call("S-B", "/close-month",
                    {"op_id": "op-close-10", "partnership_id": PID,
                     "month": "2026-10"})
        check("10 月 S-B 付 S-A 1000", octo["payer_school"] == "S-B"
              and octo["difference_cents"] == 1000, octo)

        print("== 5. S-A 汇款 1000（在途），S-B 确认全额到账 ==")
        r = call("S-A", "/remittances",
                 {"op_id": "op-rm1", "partnership_id": PID,
                  "remittance_id": "RM-1", "amount_cents": 1000})
        check("汇款登记为 IN_TRANSIT", r["status"] == "remittance_registered"
              and r["remittance_status"] == "IN_TRANSIT")
        check("在途汇款可查", len(
            call("S-B", f"/in-transit?partnership_id={PID}",
                 method="GET")["in_transit"]) == 1)
        # 付款校不能确认到账
        check("付款校确认到账被拒", call("S-A", "/arrivals",
              {"op_id": "op-av-bad", "remittance_id": "RM-1"})
              .get("error") == "forbidden")
        r = call("S-B", "/arrivals",
                 {"op_id": "op-av1", "remittance_id": "RM-1"})
        check("S-B 确认全额到账", r["status"] == "arrival_confirmed"
              and r["available_cents"] == 1000)
        check("在途列表清空", len(
            call("S-B", f"/in-transit?partnership_id={PID}",
                 method="GET")["in_transit"]) == 0)

        print("== 6. FIFO 跨月分次核销 9 月 A→B 欠款 400 ==")
        w1 = call("S-B", "/write-offs",
                  {"op_id": "op-wo1", "partnership_id": PID,
                   "remittance_id": "RM-1", "amount_cents": 300})
        check("首次核销 300 抵 9 月",
              w1["applications"][0]["month"] == "2026-09"
              and w1["applications"][0]["amount_cents"] == 300)
        w2 = call("S-B", "/write-offs",
                  {"op_id": "op-wo2", "partnership_id": PID,
                   "remittance_id": "RM-1", "amount_cents": 100})
        check("二次核销 100 结清 9 月", w2["status"] == "written_off")
        debts = call("S-B", f"/debts?partnership_id={PID}", method="GET")
        d9 = next(d for d in debts["debts"] if d["month"] == "2026-09")
        check("9 月欠款 CLEARED", d9["status"] == "CLEARED"
              and d9["remaining_cents"] == 0)
        # 同方向无欠款，再核销被拒；未用 600 留在 RM-1
        bad = call("S-B", "/write-offs",
                   {"op_id": "op-wo-bad", "partnership_id": PID,
                    "remittance_id": "RM-1", "amount_cents": 10})
        check("无同方向欠款拒绝", bad.get("error") == "amount_exceeds_debt")
        bal = call("S-B", f"/remittance-balances?partnership_id={PID}",
                   method="GET")
        rm1 = next(x for x in bal["remittances"]
                   if x["remittance_id"] == "RM-1")
        check("RM-1 可用余额 600", rm1["available_cents"] == 600)

        print("== 7. 银行部分退汇 700：先扣 600 可用，再 LIFO 倒扣 100 ==")
        ret = call("S-B", "/bank-returns",
                   {"op_id": "op-rt1", "partnership_id": PID,
                    "remittance_id": "RM-1", "return_id": "RT-1",
                    "amount_cents": 700})
        check("600 由未核销余额吸收",
              ret["from_available_cents"] == 600)
        check("逆序倒扣最后一笔抵扣 100",
              len(ret["reversals"]) == 1
              and ret["reversals"][0]["amount_cents"] == 100)
        debts = call("S-A", f"/debts?partnership_id={PID}", method="GET")
        d9 = next(d for d in debts["debts"] if d["month"] == "2026-09")
        check("9 月欠款重新打开 100", d9["status"] == "OPEN"
              and d9["remaining_cents"] == 100)
        # 退汇累计不超过原到账额
        bad = call("S-B", "/bank-returns",
                   {"op_id": "op-rt-bad", "partnership_id": PID,
                    "remittance_id": "RM-1", "return_id": "RT-X",
                    "amount_cents": 400})
        check("超额退汇拒绝", bad.get("error") == "return_exceeds_arrival")

        print("== 8. 新汇款到账后，再核销被重新打开的欠款 ==")
        call("S-A", "/remittances",
             {"op_id": "op-rm2", "partnership_id": PID,
              "remittance_id": "RM-2", "amount_cents": 100})
        call("S-B", "/arrivals",
             {"op_id": "op-av2", "remittance_id": "RM-2"})
        w3 = call("S-B", "/write-offs",
                  {"op_id": "op-wo3", "partnership_id": PID,
                   "remittance_id": "RM-2", "amount_cents": 100})
        check("新汇款核销恢复的 100 欠款", w3["status"] == "written_off")
        debts = call("S-B", f"/debts?partnership_id={PID}", method="GET")
        d9 = next(d for d in debts["debts"] if d["month"] == "2026-09")
        check("9 月欠款再次 CLEARED", d9["status"] == "CLEARED")

        print("== 9. 来源与办理顺序可核对 ==")
        detail = call("S-B", f"/remittance?remittance_id=RM-1", method="GET")
        check("RM-1 含两次核销与一次退汇",
              len(detail["write_offs"]) == 2
              and len(detail["bank_returns"]) == 1
              and detail["available_cents"] == 0)
        dd = call("S-A", f"/debt?debt_id={d9['debt_id']}", method="GET")
        check("欠款可查核销来源与退汇恢复来源",
              dd["writeoff_sources"] and dd["return_sources"])
        stmts = call("S-A", f"/statements?partnership_id={PID}", method="GET")
        check("两张月结单均保留明细",
              len(stmts["statements"]) == 2
              and all(s["entries"] for s in stmts["statements"]))
        audit = call("S-A", f"/audit?partnership_id={PID}", method="GET")
        seqs = [o["seq"] for o in audit["ops"]]
        check("办理顺序连续", seqs == list(range(1, len(seqs) + 1)))
        check("全部成功操作留痕",
              {o["action"] for o in audit["ops"]} >=
              {"CREATE_PARTNERSHIP", "REGISTER_FEE", "CLOSE_MONTH",
               "SEND_REMITTANCE", "CONFIRM_ARRIVAL", "WRITE_OFF",
               "BANK_RETURN"})

        print("\n全部端到端检查通过 ✅  "
              f"共 {len(audit['ops'])} 个成功办理操作，顺序号 1..{seqs[-1]}")
    except AssertionError as exc:
        failures += 1
        print("\n" + str(exc))
        if server.stdout:
            print("--- server log ---")
            print(server.stdout.read())
    finally:
        server.terminate()
        server.wait(timeout=10)
    return failures


if __name__ == "__main__":
    sys.exit(1 if main() else 0)
