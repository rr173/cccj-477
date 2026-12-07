"""真实 HTTP 下的并发、幂等与重启可核对测试（stdlib）。

覆盖：
* 并发月结只有一笔成功，其余被串行化拒绝，op_log 顺序连续无空洞
* 并发核销同方向欠款，总额不超欠款、跨两笔汇款的可用额，账目守恒
* 失败请求（超额核销）不产生任何部分账目
* 服务重启后办理顺序与各账户余额仍可逐笔核对
"""
from __future__ import annotations

import os
import subprocess
import sys
import tempfile
import threading
import time
import urllib.request
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent.parent
sys.path.insert(0, str(ROOT))

from school_settlement.client import KEYS, _request  # noqa: E402

PORT = 8099
BASE = f"http://127.0.0.1:{PORT}"
PID = "P-CONC"


def call(school, path, body=None, co=None, method="POST"):
    return _request(method, path, school, body, BASE, KEYS, co)


def wait_health(server):
    for _ in range(60):
        try:
            urllib.request.urlopen(BASE + "/health", timeout=1)
            return
        except Exception:
            time.sleep(0.1)
    raise RuntimeError("server did not become healthy")


def start_server(dbp):
    return subprocess.Popen(
        [sys.executable, "-m", "school_settlement.server", "--db", dbp,
         "--port", str(PORT), "--quiet"], cwd=ROOT,
        stdout=subprocess.PIPE, stderr=subprocess.STDOUT, text=True)


def seed_data():
    call("S-B", "/partnerships",
         {"op_id": "op-p", "partnership_id": PID, "school_a": "S-A",
          "school_b": "S-B", "start_month": "2026-09"}, co="S-A")
    # 9 月：A 净 1000，B 净 600 → A 付 B 400
    call("S-A", "/fees", {"op_id": "op-fa", "partnership_id": PID,
                          "student_id": "X-1", "amount_cents": 1000})
    call("S-B", "/fees", {"op_id": "op-fb", "partnership_id": PID,
                          "student_id": "X-2", "amount_cents": 600})


def main() -> int:
    failures = []
    tmp = tempfile.mkdtemp()
    dbp = os.path.join(tmp, "settlement.db")
    subprocess.run([sys.executable, "-m", "school_settlement.seed",
                    "--db", dbp, "--reset"], cwd=ROOT, check=True,
                   capture_output=True)
    server = start_server(dbp)
    try:
        wait_health(server)
        seed_data()

        # ---- 1. 并发月结：仅一笔成功 ----
        errors, results = [], []
        lock = threading.Lock()

        def close_worker(school, op_id):
            r = call(school, "/close-month",
                     {"op_id": op_id, "partnership_id": PID,
                      "month": "2026-09"})
            with lock:
                if r.get("error"):
                    errors.append(r["error"])
                else:
                    results.append(r)

        threads = [threading.Thread(target=close_worker, args=("S-A", "op-c1")),
                   threading.Thread(target=close_worker, args=("S-B", "op-c2")),
                   threading.Thread(target=close_worker, args=("S-A", "op-c3"))]
        for t in threads:
            t.start()
        for t in threads:
            t.join()
        assert len(results) == 1, f"期望 1 笔成功，实际 {len(results)}"
        assert set(errors) <= {"month_not_open"}, errors
        print("  ✓ 并发月结仅一笔成功，其余 month_not_open")

        # 准备两笔 A→B 到账汇款（合计可用 400，恰好等于欠款）
        call("S-A", "/remittances", {"op_id": "op-rm1", "partnership_id": PID,
                                     "remittance_id": "RM-1",
                                     "amount_cents": 300})
        call("S-A", "/remittances", {"op_id": "op-rm2", "partnership_id": PID,
                                     "remittance_id": "RM-2",
                                     "amount_cents": 100})
        call("S-B", "/arrivals", {"op_id": "op-av1", "remittance_id": "RM-1"})
        call("S-B", "/arrivals", {"op_id": "op-av2", "remittance_id": "RM-2"})

        # ---- 2. 并发核销：两笔汇款各抵一部分，账目守恒 ----
        wresults = []

        def writeoff_worker(op_id, rm_id, amount):
            r = call("S-B", "/write-offs",
                     {"op_id": op_id, "partnership_id": PID,
                      "remittance_id": rm_id, "amount_cents": amount})
            with lock:
                wresults.append(r)

        jobs = [("op-w1", "RM-1", 300), ("op-w2", "RM-2", 100),
                ("op-w3", "RM-1", 1)]  # 第三笔必然失败（无可用/无欠款）
        threads = [threading.Thread(target=writeoff_worker, args=j)
                   for j in jobs]
        for t in threads:
            t.start()
        for t in threads:
            t.join()
        ok = [r for r in wresults if r.get("status") == "written_off"]
        bad = [r for r in wresults if r.get("error")]
        assert len(ok) == 2, wresults
        assert len(bad) == 1 and bad[0]["error"] in (
            "amount_exceeds_available", "amount_exceeds_debt"), bad
        print("  ✓ 并发核销两笔成功一笔拒绝，失败不留部分账目")

        debts = call("S-B", f"/debts?partnership_id={PID}", method="GET")
        d9 = next(d for d in debts["debts"] if d["month"] == "2026-09")
        assert d9["status"] == "CLEARED" and d9["remaining_cents"] == 0, d9
        # 两笔汇款可用额都应归零
        bal = call("S-B", f"/remittance-balances?partnership_id={PID}",
                   method="GET")
        assert all(r["available_cents"] == 0
                   for r in bal["remittances"]), bal
        print("  ✓ 欠款清零且汇款余额守恒")

        # ---- 3. 失败的超额退汇不产生任何退汇/倒扣记录 ----
        before = call("S-A", f"/remittance?remittance_id=RM-1", method="GET")
        bad_ret = call("S-B", "/bank-returns",
                       {"op_id": "op-rt-bad", "partnership_id": PID,
                        "remittance_id": "RM-1", "return_id": "RT-BAD",
                        "amount_cents": 99999})
        assert bad_ret["error"] == "return_exceeds_arrival", bad_ret
        after = call("S-A", f"/remittance?remittance_id=RM-1", method="GET")
        assert len(after["bank_returns"]) == len(before["bank_returns"]) == 0
        print("  ✓ 超额退汇整体回滚，无部分账目")

        # 一笔合法部分退汇，为重启核对制造 LIFO 倒扣
        ret = call("S-B", "/bank-returns",
                   {"op_id": "op-rt1", "partnership_id": PID,
                    "remittance_id": "RM-1", "return_id": "RT-1",
                    "amount_cents": 300})
        assert ret["reversals"], ret
        seq_before = call("S-A", f"/audit?partnership_id={PID}", method="GET")
        n_before = len(seq_before["ops"])
    finally:
        server.terminate()
        server.wait(timeout=10)

    # ---- 4. 重启：新进程打开同一数据库，办理顺序与余额仍可核对 ----
    server = start_server(dbp)
    try:
        wait_health(server)
        trail = call("S-B", f"/audit?partnership_id={PID}", method="GET")
        seqs = [o["seq"] for o in trail["ops"]]
        assert seqs == list(range(1, len(seqs) + 1)), seqs
        assert len(seqs) == n_before, (len(seqs), n_before)
        # 退汇恢复的欠款在重启后仍是 OPEN，且能查到退回来源
        debts = call("S-A", f"/debts?partnership_id={PID}", method="GET")
        d9 = next(d for d in debts["debts"] if d["month"] == "2026-09")
        assert d9["status"] == "OPEN" and d9["remaining_cents"] == 300, d9
        detail = call("S-B", f"/debt?debt_id={d9['debt_id']}", method="GET")
        assert detail["return_sources"], "缺少退汇恢复来源"
        print(f"  ✓ 重启后办理顺序 1..{seqs[-1]} 连续，欠款与来源可核对")
    except AssertionError as exc:
        failures.append(str(exc))
    finally:
        server.terminate()
        server.wait(timeout=10)

    if failures:
        print("FAILED:", failures)
        return 1
    print("\n并发与重启 HTTP 测试全部通过 ✅")
    return 0


if __name__ == "__main__":
    sys.exit(main())
