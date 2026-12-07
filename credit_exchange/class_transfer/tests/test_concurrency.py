"""真实 HTTP 下的并发串行化、幂等与重启续办测试（stdlib）。

覆盖：
* 并发把两名学生登记进 cap=1 的空场次：恰一笔成功，另一笔容量拒绝；
* 并发为同一 (学生,课程) 建单：恰一张受理，其余 student_course_pending；
* 全部原校批准后并发确认同一单：恰一笔 CONFIRMED，课表只改一次；
* op_log 全局 seq 连续无空洞（失败操作随事务回滚，不留 op）；
* 服务重启后 PENDING 单与已落库回执仍在，可继续完成剩余原校批准与确认；
  重启后同 op_id 重送仍返回原回执；重启后全局顺序依旧连续、不变量成立。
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

from class_transfer import db as dbmod, services  # noqa: E402
from class_transfer.client import KEYS, _request  # noqa: E402

PORT = 8096
BASE = f"http://127.0.0.1:{PORT}"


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
        [sys.executable, "-m", "class_transfer.server", "--db", dbp,
         "--port", str(PORT), "--quiet"], cwd=ROOT,
        stdout=subprocess.PIPE, stderr=subprocess.STDOUT, text=True)


def seqs_from_db(dbp):
    conn = dbmod.connect(dbp)
    try:
        rows = conn.execute("SELECT seq FROM op_log ORDER BY seq").fetchall()
        return [r["seq"] for r in rows]
    finally:
        conn.close()


def invariant_violations(dbp):
    conn = dbmod.connect(dbp)
    try:
        return services.feasibility_report(conn)
    finally:
        conn.close()


def main() -> int:
    failures = []
    tmp = tempfile.mkdtemp(prefix="ct-conc-")
    dbp = os.path.join(tmp, "class_transfer.db")
    subprocess.run([sys.executable, "-m", "class_transfer.seed",
                    "--db", dbp, "--reset"], cwd=ROOT, check=True,
                   capture_output=True)
    server = start_server(dbp)
    try:
        wait_health()

        # ---- 准备：cap=1 的空场次 CC-Q；互换用 CC-A/CC-B；重启单 CC-D/CC-E ----
        assert call("S-B", "/sessions", {"op_id": "cc-q", "session_id": "CC-Q",
                    "course_code": "CC909",
                    "start_at": "2026-12-01T08:00:00+08:00",
                    "end_at": "2026-12-01T10:00:00+08:00",
                    "capacity": 1})["status"] == "session_registered"
        assert call("S-B", "/sessions", {"op_id": "cc-a", "session_id": "CC-A",
                    "course_code": "CC910",
                    "start_at": "2026-12-02T08:00:00+08:00",
                    "end_at": "2026-12-02T10:00:00+08:00",
                    "capacity": 5})["status"] == "session_registered"
        assert call("S-B", "/sessions", {"op_id": "cc-b", "session_id": "CC-B",
                    "course_code": "CC910",
                    "start_at": "2026-12-02T10:00:00+08:00",
                    "end_at": "2026-12-02T12:00:00+08:00",
                    "capacity": 5})["status"] == "session_registered"
        assert call("S-B", "/sessions", {"op_id": "cc-d", "session_id": "CC-D",
                    "course_code": "CC920",
                    "start_at": "2026-12-03T08:00:00+08:00",
                    "end_at": "2026-12-03T10:00:00+08:00",
                    "capacity": 5})["status"] == "session_registered"
        assert call("S-B", "/sessions", {"op_id": "cc-e", "session_id": "CC-E",
                    "course_code": "CC920",
                    "start_at": "2026-12-03T10:00:00+08:00",
                    "end_at": "2026-12-03T12:00:00+08:00",
                    "capacity": 5})["status"] == "session_registered"
        assert call("S-B", "/enrollments", {"op_id": "cc-e4",
                    "student_id": "X-2026-004", "session_id": "CC-A"})[
                    "status"] == "enrollment_registered"
        assert call("S-B", "/enrollments", {"op_id": "cc-e5",
                    "student_id": "X-2026-005", "session_id": "CC-D"})[
                    "status"] == "enrollment_registered"
        assert call("S-B", "/enrollments", {"op_id": "cc-e6",
                    "student_id": "X-2026-006", "session_id": "CC-D"})[
                    "status"] == "enrollment_registered"

        # ---- 1. 并发登记进 cap=1 空场：恰一笔成功 ----
        enr_results = []
        lock = threading.Lock()

        def enroll_worker(student, op):
            r = call("S-B", "/enrollments",
                     {"op_id": op, "student_id": student, "session_id": "CC-Q"})
            with lock:
                enr_results.append(r)

        threads = [threading.Thread(target=enroll_worker,
                                    args=("X-2026-002", "cc-enr-2")),
                   threading.Thread(target=enroll_worker,
                                    args=("X-2026-003", "cc-enr-3"))]
        for t in threads:
            t.start()
        for t in threads:
            t.join()
        ok = [r for r in enr_results if r.get("status") == "enrollment_registered"]
        bad = [r for r in enr_results if r.get("error")]
        assert len(ok) == 1, enr_results
        assert len(bad) == 1 and bad[0]["error"] == \
            "capacity_forecast_exceeded", enr_results
        q_roster = call("S-B", "/session-roster?session_id=CC-Q",
                        method="GET")["roster"]
        assert len(q_roster) == 1, q_roster
        print("  ✓ 并发初始登记 cap=1：仅一笔成功，败者容量拒绝且无部分写入")

        # ---- 2. 并发为同一学生同一课程建单：恰一张受理 ----
        order_results = []

        def order_worker(i):
            r = call("S-B", "/transfer-orders", {
                "op_id": f"cc-order-{i}", "order_id": f"TO-CC-{i}",
                "lines": [{"student_id": "X-2026-004",
                           "from_session_id": "CC-A",
                           "to_session_id": "CC-B"}]})
            with lock:
                order_results.append(r)

        threads = [threading.Thread(target=order_worker, args=(i,))
                   for i in range(3)]
        for t in threads:
            t.start()
        for t in threads:
            t.join()
        accepted = [r for r in order_results if r.get("status") == "PENDING"]
        rejected = [r for r in order_results if r.get("error")]
        assert len(accepted) == 1, order_results
        assert len(rejected) == 2 and all(
            r["error"] == "student_course_pending" for r in rejected), \
            order_results
        winner_id = accepted[0]["order_id"]
        print(f"  ✓ 并发同 (学生,课程) 建单：仅 {winner_id} 受理，其余 "
              "student_course_pending")

        # ---- 3. 批准后并发确认：恰一笔兑现，名单只改一次 ----
        appr = call("S-C", "/order-approve",
                    {"op_id": "cc-appr-winner", "order_id": winner_id})
        assert appr["status"] == "READY", appr
        conf_results = []

        def confirm_worker(i):
            r = call("S-B", "/order-confirm",
                     {"op_id": f"cc-conf-{i}", "order_id": winner_id})
            with lock:
                conf_results.append(r)

        threads = [threading.Thread(target=confirm_worker, args=(i,))
                   for i in range(4)]
        for t in threads:
            t.start()
        for t in threads:
            t.join()
        done = [r for r in conf_results if r.get("status") == "CONFIRMED"]
        locked = [r for r in conf_results if r.get("error")]
        assert len(done) == 1, conf_results
        assert len(locked) == 3 and all(
            r["error"] == "order_not_active" for r in locked), conf_results
        roster_a = [x["student_id"] for x in
                    call("S-B", "/session-roster?session_id=CC-A",
                         method="GET")["roster"]]
        roster_b = [x["student_id"] for x in
                    call("S-B", "/session-roster?session_id=CC-B",
                         method="GET")["roster"]]
        assert roster_a == [], roster_a
        assert roster_b == ["X-2026-004"], roster_b
        print("  ✓ 并发确认同一单：仅一笔 CONFIRMED，名单原子改动一次")

        # ---- 4. 全局办理顺序连续；任意组合不变量成立 ----
        seqs = seqs_from_db(dbp)
        assert seqs == list(range(1, len(seqs) + 1)), seqs
        assert invariant_violations(dbp) == []
        print(f"  ✓ op_log 全局顺序 1..{seqs[-1]} 连续无空洞；可行性报告为空")

        # ---- 5. 重启前准备一张两原校单并完成 S-A 批准 ----
        rst = call("S-B", "/transfer-orders", {
            "op_id": "cc-rst-create", "order_id": "TO-CC-RST",
            "lines": [
                {"student_id": "X-2026-005", "from_session_id": "CC-D",
                 "to_session_id": "CC-E"},
                {"student_id": "X-2026-006", "from_session_id": "CC-D",
                 "to_session_id": "CC-E"},
            ]})
        assert rst["status"] == "PENDING" and \
            rst["required_origin_schools"] == ["S-A", "S-C"], rst
        sa_appr = call("S-A", "/order-approve",
                       {"op_id": "cc-rst-appr-a", "order_id": "TO-CC-RST"})
        assert sa_appr["status"] == "PENDING", sa_appr
        seqs_before_restart = len(seqs_from_db(dbp))
    except AssertionError as exc:
        failures.append(f"pre-restart: {exc}")
        print("FAILED:", exc)
    finally:
        server.terminate()
        server.wait(timeout=10)

    # ---- 6. 重启：同一数据库新进程，状态与回执可核对、可继续办理 ----
    server = start_server(dbp)
    try:
        wait_health()
        detail = call("S-B", "/order?order_id=TO-CC-RST", method="GET")
        assert detail["status"] == "PENDING", detail
        states = {a["school_id"]: a["state"] for a in detail["approvals"]}
        assert states == {"S-A": "APPROVED", "S-C": "PENDING"}, states
        # 重启后用同一操作号重送 S-A 批准：返回原回执（幂等持久化）
        replay = call("S-A", "/order-approve",
                      {"op_id": "cc-rst-appr-a", "order_id": "TO-CC-RST"})
        assert replay.get("idempotent_replay") is True and \
            replay["status"] == "PENDING", replay
        sc_appr = call("S-C", "/order-approve",
                       {"op_id": "cc-rst-appr-c", "order_id": "TO-CC-RST"})
        assert sc_appr["status"] == "READY", sc_appr
        conf = call("S-B", "/order-confirm",
                    {"op_id": "cc-rst-conf", "order_id": "TO-CC-RST"})
        assert conf["status"] == "CONFIRMED" and \
            conf.get("applied_lines") == 2, conf
        roster_d = [x["student_id"] for x in
                    call("S-B", "/session-roster?session_id=CC-D",
                         method="GET")["roster"]]
        roster_e = sorted(x["student_id"] for x in
                          call("S-B", "/session-roster?session_id=CC-E",
                               method="GET")["roster"])
        assert roster_d == [], roster_d
        assert roster_e == ["X-2026-005", "X-2026-006"], roster_e
        seqs = seqs_from_db(dbp)
        assert seqs == list(range(1, len(seqs) + 1)), seqs
        assert len(seqs) > seqs_before_restart
        assert invariant_violations(dbp) == []
        print(f"  ✓ 重启后 PENDING 单与审批/回执完整，续办成功；"
              f"顺序延续到 {seqs[-1]} 连续，不变量成立")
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
