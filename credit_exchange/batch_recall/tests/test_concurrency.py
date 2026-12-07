"""真实 HTTP 下的并发串行化、盘点可行性与重启续办测试（stdlib）。

覆盖：
* 并发把同型号两个整包拆给同一个新包号：恰一笔成功，另一笔 package_exists；
* 并发对同一包补录互相矛盾的盘点：可行性闸门 + BEGIN IMMEDIATE 串行，
  最终有效盘点唯一且与全部历史相容；
* 并发转交同一停发包：停发判定与库存变动按同一办理顺序成立，全部拒绝；
* op_log 全局 seq 连续无空洞（失败操作随事务回滚，不留 op）；
* 杀进程重启后召回、盘点、停发状态与已落库回执完整，可继续办理；
  重启后同 op_id 重送仍返回原回执，全局顺序依旧连续。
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

from batch_recall import db as dbmod, services  # noqa: E402
from batch_recall.client import KEYS, _request  # noqa: E402

PORT = 8097
BASE = f"http://127.0.0.1:{PORT}"
MODEL = "ADP-C"


def call(school, path, body=None, method="POST"):
    return _request(method, path, school, body, BASE, KEYS)


def wait_health():
    for _ in range(60):
        try:
            urllib.request.urlopen(BASE + "/health", timeout=1)
            return
        except Exception:
            time.sleep(0.1)
    raise RuntimeError("server did not become healthy")


def start_server(dbp):
    return subprocess.Popen(
        [sys.executable, "-m", "batch_recall.server", "--db", dbp,
         "--port", str(PORT), "--quiet"], cwd=ROOT,
        stdout=subprocess.PIPE, stderr=subprocess.STDOUT, text=True)


def seqs_from_db(dbp):
    conn = dbmod.connect(dbp)
    try:
        return [r["seq"] for r in conn.execute(
            "SELECT seq FROM op_log ORDER BY seq").fetchall()]
    finally:
        conn.close()


def setup_world():
    assert call("S-A", "/models", {"op_id": "c-model",
                "model_id": MODEL})["status"] == "model_registered"
    assert call("S-A", "/batches", {"op_id": "c-b1", "model_id": MODEL,
                "batch_id": "CB1", "quantity": 10,
                "package_id": "CP1"})["status"] == "batch_registered"
    assert call("S-A", "/batches", {"op_id": "c-b2", "model_id": MODEL,
                "batch_id": "CB2", "quantity": 10,
                "package_id": "CP2"})["status"] == "batch_registered"
    # 重装成 Q1(10)、Q2(10)，再召回 CB1
    assert call("S-A", "/repack", {
        "op_id": "c-rp", "model_id": MODEL, "event_id": "CRP",
        "input_package_ids": ["CP1", "CP2"],
        "outputs": [{"package_id": "CQ1", "quantity": 10},
                    {"package_id": "CQ2", "quantity": 10}]}
    )["status"] == "repacked"
    assert call("S-A", "/recalls", {"op_id": "c-rc", "model_id": MODEL,
                "batch_id": "CB1"})["status"] == "recall_published"


def main() -> int:
    failures = []
    tmp = tempfile.mkdtemp(prefix="br-conc-")
    dbp = os.path.join(tmp, "batch_recall.db")
    subprocess.run([sys.executable, "-m", "batch_recall.seed",
                    "--db", dbp, "--reset"], cwd=ROOT, check=True,
                   capture_output=True)
    server = start_server(dbp)
    lock = threading.Lock()
    try:
        wait_health()
        setup_world()

        # ---- 1. 并发拆装同一在库包：串行化分胜负，仅一笔成功 ----
        results = []
        # 另建一个经盘点确认无召回件、可作输入的在库包 CX。
        assert call("S-A", "/batches", {"op_id": "c-b3", "model_id": MODEL,
                    "batch_id": "CB3", "quantity": 10,
                    "package_id": "CP3"})["status"] == "batch_registered"
        assert call("S-A", "/repack", {
            "op_id": "c-rp-x", "model_id": MODEL, "event_id": "CRPX",
            "input_package_ids": ["CP3"],
            "outputs": [{"package_id": "CX", "quantity": 10}]}
        )["status"] == "repacked"
        # CX 源于非召回批次 CB3，盘点 0 后放行（其召回范围本就恒 0）。
        assert call("S-A", "/inventories", {"op_id": "c-inv-cx",
                    "package_id": "CX", "recalled_qty": 0}
                    )["status"] == "inventory_recorded"
        # CQ1/CQ2 也各盘一份，供后续停发/矛盾盘点小节使用。
        assert call("S-A", "/inventories", {"op_id": "c-inv-q1",
                    "package_id": "CQ1", "recalled_qty": 10}
                    )["status"] == "inventory_recorded"
        assert call("S-A", "/inventories", {"op_id": "c-inv-q2",
                    "package_id": "CQ2", "recalled_qty": 0}
                    )["status"] == "inventory_recorded"

        def repack_same_input(i):
            r = call("S-A", "/repack", {
                "op_id": f"c-rp-c-{i}", "model_id": MODEL,
                "event_id": f"CRP-C{i}",
                "input_package_ids": ["CX"],
                "outputs": [{"package_id": f"DUP{i}", "quantity": 10}]})
            with lock:
                results.append(r)

        threads = [threading.Thread(target=repack_same_input, args=(i,))
                   for i in range(4)]
        for t in threads:
            t.start()
        for t in threads:
            t.join()
        ok = [r for r in results if r.get("status") == "repacked"]
        bad = [r for r in results if r.get("error")]
        assert len(ok) == 1, results
        assert len(bad) == 3 and all(
            r["error"] == "package_not_active" for r in bad), results
        print("  ✓ 并发拆装同一在库包：仅一笔成功，其余 package_not_active，"
              "无部分写入")

        # ---- 2. 并发对同一停发包转交：全部按停发拒绝 ----
        # 重新造一个停发包 CQ1（max=10，仍在库）。并发转交。
        tx_results = []

        def tx_worker(i):
            r = call("S-A", "/transfers", {
                "op_id": f"c-tx-{i}", "package_id": "CQ1",
                "to_school": ("S-B" if i % 2 else "S-C")})
            with lock:
                tx_results.append(r)

        threads = [threading.Thread(target=tx_worker, args=(i,))
                   for i in range(4)]
        for t in threads:
            t.start()
        for t in threads:
            t.join()
        assert all(r.get("error") == "package_held" for r in tx_results), \
            tx_results
        holder = call("S-A", "/package?package_id=CQ1", method="GET")[
            "current_holder_school"]
        assert holder == "S-A", holder
        print("  ✓ 并发转交停发包：全部 package_held，持有校不变")

        # ---- 3. 并发互相矛盾的盘点：可行性 + 串行，终态唯一且相容 ----
        # CQ1 当前盘点 10（ACTIVE）。并发更正：一个改 10（相容），一个改 0
        # （与 CQ2=0 矛盾，总量 0≠10，应被拒）。
        inv_results = []

        def inv_worker(qty, op):
            r = call("S-A", "/inventories", {"op_id": op,
                     "package_id": "CQ1", "recalled_qty": qty})
            with lock:
                inv_results.append((qty, r))

        threads = [
            threading.Thread(target=inv_worker, args=(10, "c-inv-keep")),
            threading.Thread(target=inv_worker, args=(0, "c-inv-zero")),
        ]
        for t in threads:
            t.start()
        for t in threads:
            t.join()
        statuses = {(q, r.get("status") or r.get("error"))
                    for q, r in inv_results}
        # 改 0 的必为 inventory_infeasible；改 10 的受理（或撞同包唯一约束）
        assert any(s == "inventory_infeasible" for _q, s in statuses), statuses
        conn = dbmod.connect(dbp)
        try:
            active = conn.execute(
                "SELECT recalled_qty FROM inventory_counts WHERE package_id='CQ1' "
                "AND status='ACTIVE'").fetchall()
            assert len(active) == 1 and active[0]["recalled_qty"] == 10, active
            # 终态必须仍与历史相容
            ranges, feasible, _ = services._model_ranges(conn, MODEL)
            assert feasible and ranges["CQ1"] == (10, 10), (feasible, ranges)
        finally:
            conn.close()
        print("  ✓ 并发矛盾盘点：不可行者拒绝，ACTIVE 唯一且终态与历史相容")

        # ---- 4. 全局办理顺序连续 ----
        seqs = seqs_from_db(dbp)
        assert seqs == list(range(1, len(seqs) + 1)), seqs
        print(f"  ✓ op_log 全局顺序 1..{seqs[-1]} 连续无空洞")
        seqs_before = len(seqs)
    except AssertionError as exc:
        failures.append(f"pre-restart: {exc}")
        print("FAILED:", exc)
    finally:
        server.terminate()
        server.wait(timeout=10)

    # ---- 5. 重启：状态/回执可核对，可继续办理 ----
    server = start_server(dbp)
    try:
        wait_health()
        detail = call("S-A", "/package?package_id=CQ1", method="GET")
        assert detail["recall"]["stopped"] is True
        assert detail["recall"]["min_recalled"] == 10
        assert detail["recall"]["max_recalled"] == 10
        # 重启后同 op_id 重送召回：返回原回执（幂等持久化）
        replay = call("S-A", "/recalls", {"op_id": "c-rc", "model_id": MODEL,
                      "batch_id": "CB1"})
        assert replay.get("idempotent_replay") is True and \
            replay["status"] == "recall_published", replay
        # 继续办理：放行 CQ1 需先放宽 CQ2；撤销 CQ2 盘点 -> CQ2 回到 [0,10]，
        # 再把 CQ1 改盘为 0、CQ2 盘 10，CQ1 放行后转交 S-B。
        assert call("S-A", "/inventory-revoke", {"op_id": "c-rvk-q2",
                    "package_id": "CQ2"})["status"] == "inventory_revoked"
        assert call("S-A", "/inventories", {"op_id": "c-inv-q1-zero",
                    "package_id": "CQ1", "recalled_qty": 0}
                    )["status"] == "inventory_corrected"
        assert call("S-A", "/inventories", {"op_id": "c-inv-q2-ten",
                    "package_id": "CQ2", "recalled_qty": 10}
                    )["status"] == "inventory_recorded"
        tx = call("S-A", "/transfers", {"op_id": "c-tx-after",
                  "package_id": "CQ1", "to_school": "S-B"})
        assert tx["status"] == "package_transferred", tx
        assert call("S-A", "/package?package_id=CQ1", method="GET")[
            "current_holder_school"] == "S-B"
        seqs = seqs_from_db(dbp)
        assert seqs == list(range(1, len(seqs) + 1)), seqs
        assert len(seqs) > seqs_before
        conn = dbmod.connect(dbp)
        try:
            _ranges, feasible, _b = services._model_ranges(conn, MODEL)
            assert feasible
        finally:
            conn.close()
        print(f"  ✓ 重启后召回/盘点/停发与回执完整，续办成功；顺序延续到 "
              f"{seqs[-1]} 连续，终态相容")
    except AssertionError as exc:
        failures.append(f"post-restart: {exc}")
        print("FAILED after restart:", exc)
    finally:
        server.terminate()
        server.wait(timeout=10)

    if failures:
        print("\n并发/重启测试失败:", failures)
        return 1
    print("\n并发串行化与重启续办测试全部通过 ✅")
    return 0


if __name__ == "__main__":
    sys.exit(main())
