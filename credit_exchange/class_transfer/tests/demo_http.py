"""本地 HTTP 端到端调用例子：满员班互换 + 待办单任意组合冲突 + 审批/撤驳/幂等。

直接运行（stdlib，自动起停真实 HTTP 服务，使用临时数据库与仓库自带种子）::

    python3 -I class_transfer/tests/demo_http.py

演示主线：
1. 无签名拒绝；接收校查本校场次实际名单；原校按交换关系查学生课表（含首尾相接）。
2. 两个满员班 CS101-A/CS101-B 互换两名学生：单内净增减为 0，无需空位即受理；
   一张单涉及 S-A、S-C 两个原校，分别批准后接收校一次确认，名单与课表同时改。
3. 待办单冲突：P1 可能腾出满员 Q 的位置，P2 纯迁入 Q 在"P1 不生效"组合下超员，
   被保守闸门拒绝（不把另一张待办单可能腾出的位置当空位）；净零互换 P2' 可受理，
   并与 P1 各自独立批准兑现。
4. 跨课撞课拒绝；原校驳回、接收校撤单后原排课照常；操作号重放/改内容/换事项拒绝。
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

from class_transfer.client import KEYS, _request  # noqa: E402
from class_transfer.security import canonical_json, new_nonce, now_iso, sign  # noqa: E402

PORT = 8098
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


def signed_envelope(school, path, body_obj):
    """构造固定 nonce/时间戳的签名信封，用于字节级原样重发。"""
    from urllib.parse import urlsplit
    sign_path = urlsplit(path).path
    timestamp, nonce = now_iso(), new_nonce()
    body = json.dumps(body_obj, ensure_ascii=False,
                      separators=(",", ":")).encode()
    headers = {
        "Content-Type": "application/json; charset=utf-8",
        "X-School-Id": school, "X-Timestamp": timestamp,
        "X-Nonce": nonce,
        "X-Signature": sign("POST", sign_path, school, KEYS[school],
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
    tmp = tempfile.mkdtemp(prefix="ct-demo-")
    dbp = os.path.join(tmp, "class_transfer.db")
    proc = subprocess.run(
        [sys.executable, "-m", "class_transfer.seed", "--db", dbp, "--reset"],
        cwd=ROOT, capture_output=True, text=True)
    if proc.returncode != 0:
        print(proc.stdout, proc.stderr)
        return 2
    server = subprocess.Popen(
        [sys.executable, "-m", "class_transfer.server", "--db", dbp,
         "--port", str(PORT), "--quiet"], cwd=ROOT,
        stdout=subprocess.PIPE, stderr=subprocess.STDOUT, text=True)
    failures = 0
    try:
        wait_health()

        print("== 0. 鉴权：无签名请求 401 ==")
        req = urllib.request.Request(
            BASE + "/sessions", data=b'{"op_id":"x"}',
            headers={"Content-Type": "application/json"}, method="POST")
        try:
            urllib.request.urlopen(req, timeout=5)
            raise AssertionError("unsigned request was accepted")
        except urllib.error.HTTPError as exc:
            check("无签名请求被拒 401", exc.code == 401)

        print("== 1. 初始场次与实际名单、交换关系课表 ==")
        sessions = call("S-B", "/sessions", method="GET")["sessions"]
        by_id = {s["session_id"]: s for s in sessions}
        check("种子 7 个场次", len(sessions) == 7, len(sessions))
        check("CS101-A 满员 2/2",
              by_id["CS101-A"]["actual_count"] == 2
              and by_id["CS101-A"]["capacity"] == 2)
        check("CS101-B 满员 2/2",
              by_id["CS101-B"]["actual_count"] == 2
              and by_id["CS101-B"]["capacity"] == 2)
        ra = call("S-B", "/session-roster?session_id=CS101-A", method="GET")
        check("接收校查 CS101-A 实际名单",
              [x["student_id"] for x in ra["roster"]] ==
              ["X-2026-001", "X-2026-002"], ra["roster"])
        check("S-A 不能查 S-C 学生 X-003 课表",
              call("S-A", "/student-schedule?student_id=X-2026-003",
                   method="GET").get("error") == "forbidden")
        check("S-C 可查本校原籍学生 X-003 课表",
              any(s["course_code"] == "CS101" for s in
                  call("S-C", "/student-schedule?student_id=X-2026-003",
                       method="GET")["schedule"]))
        check("无交换关系的 S-D 被拒",
              call("S-D", "/student-schedule?student_id=X-2026-001",
                   method="GET").get("error") == "forbidden")
        sched1 = call("S-A", "/student-schedule?student_id=X-2026-001",
                      method="GET")["schedule"]
        ds = next(s for s in sched1 if s["course_code"] == "DS202")
        os3 = next(s for s in sched1 if s["session_id"] == "OS301-C")
        check("首尾相接合法（DS202-A 12:00 结束 = OS301-C 12:00 开始）",
              ds["end_at"] == os3["start_at"] == "2026-09-15T12:00:00+08:00",
              (ds["end_at"], os3["start_at"]))

        print("== 2. 两个满员班互换（一张单涉 S-A、S-C 两个原校）==")
        swap_file = Path(__file__).resolve().parent.parent / "req" / \
            "order_swap_full.json"
        swap_body = json.loads(swap_file.read_text(encoding="utf-8"))
        order = call("S-B", "/transfer-orders", swap_body)
        check("满员互换单受理 PENDING（不要求空位）",
              order["status"] == "PENDING"
              and order["order_id"] == "TO-SWAP-1", order)
        check("涉及原校去重为 S-A、S-C",
              order["required_origin_schools"] == ["S-A", "S-C"],
              order["required_origin_schools"])
        check("两个原校各有 PENDING 审批任务",
              {(a["school_id"], a["state"]) for a in order["approvals"]} ==
              {("S-A", "PENDING"), ("S-C", "PENDING")})
        check("待办期间 CS101-A 实际名单不变",
              [x["student_id"] for x in
               call("S-B", "/session-roster?session_id=CS101-A",
                    method="GET")["roster"]] ==
              ["X-2026-001", "X-2026-002"])
        check("待办期间 CS101-B 实际名单不变",
              [x["student_id"] for x in
               call("S-B", "/session-roster?session_id=CS101-B",
                    method="GET")["roster"]] ==
              ["X-2026-003", "X-2026-004"])
        check("S-A 可查本单审批进度",
              call("S-A", "/order?order_id=TO-SWAP-1",
                   method="GET")["order_id"] == "TO-SWAP-1")
        a = call("S-A", "/order-approve",
                 {"op_id": "op-demo-appr-sa", "order_id": "TO-SWAP-1"})
        check("S-A 批准后仍 PENDING（还差 S-C）",
              a["status"] == "PENDING"
              and next(x for x in a["approvals"] if x["school_id"] == "S-A"
                       )["state"] == "APPROVED")
        c = call("S-C", "/order-approve",
                 {"op_id": "op-demo-appr-sc", "order_id": "TO-SWAP-1"})
        check("S-C 批准后全部原校齐备 -> READY", c["status"] == "READY", c)
        check("同一原校重复批准被拒 already_approved",
              call("S-A", "/order-approve",
                   {"op_id": "op-demo-appr-sa-2",
                    "order_id": "TO-SWAP-1"}).get("error") == "already_approved")
        conf = call("S-B", "/order-confirm",
                    {"op_id": "op-demo-confirm-swap", "order_id": "TO-SWAP-1"})
        check("接收校确认 -> CONFIRMED，整组 2 行一起兑现",
              conf["status"] == "CONFIRMED" and conf.get("applied_lines") == 2,
              conf)
        check("兑现后 CS101-A = 陈二 + 周三",
              [x["student_id"] for x in
               call("S-B", "/session-roster?session_id=CS101-A",
                    method="GET")["roster"]] ==
              ["X-2026-002", "X-2026-003"])
        check("兑现后 CS101-B = 林一 + 赵四",
              [x["student_id"] for x in
               call("S-B", "/session-roster?session_id=CS101-B",
                    method="GET")["roster"]] ==
              ["X-2026-001", "X-2026-004"])
        s1 = next(s for s in call("S-A",
                  "/student-schedule?student_id=X-2026-001", method="GET")
                  ["schedule"] if s["course_code"] == "CS101")
        s3 = next(s for s in call("S-C",
                  "/student-schedule?student_id=X-2026-003", method="GET")
                  ["schedule"] if s["course_code"] == "CS101")
        check("学生课表同步换场（林一->CS101-B，周三->CS101-A）",
              s1["session_id"] == "CS101-B" and s3["session_id"] == "CS101-A",
              (s1["session_id"], s3["session_id"]))

        print("== 3. 操作号幂等：原样重送得原回执；改内容/换事项拒绝 ==")
        replay = call("S-B", "/order-confirm",
                      {"op_id": "op-demo-confirm-swap", "order_id": "TO-SWAP-1"})
        check("同 op_id 新信封重送返回原回执",
              replay.get("idempotent_replay") is True
              and replay["status"] == "CONFIRMED"
              and replay["op_seq"] == conf["op_seq"], replay)
        cap_body = {"op_id": "op-demo-cap-replay", "session_id": "CS101-C",
                    "capacity": 4}
        body, headers = signed_envelope("S-B", "/session-capacity", cap_body)
        first_cap = post_raw("/session-capacity", body, headers)
        second_cap = post_raw("/session-capacity", body, headers)
        check("同一签名信封字节级重放返回原结果",
              first_cap["status"] == "capacity_updated"
              and second_cap.get("idempotent_replay") is True
              and second_cap["op_seq"] == first_cap["op_seq"],
              (first_cap, second_cap))
        tampered = call("S-B", "/session-capacity",
                        {"op_id": "op-demo-cap-replay", "session_id": "CS101-C",
                         "capacity": 5})
        check("同号改内容拒绝 op_id_reused/content_changed",
              tampered.get("error") == "op_id_reused"
              and tampered["details"]["reason"] == "content_changed", tampered)
        switched = call("S-B", "/order-approve",
                        {"op_id": "op-demo-cap-replay",
                         "order_id": "TO-SWAP-1"})
        check("同号换办理事项拒绝 op_id_reused/action_changed",
              switched.get("error") == "op_id_reused"
              and switched["details"]["reason"] == "action_changed", switched)

        print("== 4. 待办单冲突：不把别的单可能腾出的位置当空位 ==")
        for sid, course, start, end, cap, op in [
            ("CF-Q", "CF909", "2026-10-12T08:00:00+08:00",
             "2026-10-12T10:00:00+08:00", 2, "op-demo-cfq"),
            ("CF-R", "CF909", "2026-10-12T10:00:00+08:00",
             "2026-10-12T12:00:00+08:00", 5, "op-demo-cfr"),
            ("CF-T", "CF909", "2026-10-13T08:00:00+08:00",
             "2026-10-13T10:00:00+08:00", 5, "op-demo-cft"),
        ]:
            r = call("S-B", "/sessions", {"op_id": op, "session_id": sid,
                     "course_code": course, "start_at": start, "end_at": end,
                     "capacity": cap})
            check(f"登记场次 {sid}", r.get("status") == "session_registered", r)
        check("登记 X-005->CF-Q",
              call("S-B", "/enrollments",
                   {"op_id": "op-demo-enr-q1", "student_id": "X-2026-005",
                    "session_id": "CF-Q"}).get("status") ==
              "enrollment_registered")
        check("登记 X-006->CF-Q（Q 满员 2/2）",
              call("S-B", "/enrollments",
                   {"op_id": "op-demo-enr-q2", "student_id": "X-2026-006",
                    "session_id": "CF-Q"}).get("status") ==
              "enrollment_registered")
        check("登记 X-002->CF-T",
              call("S-B", "/enrollments",
                   {"op_id": "op-demo-enr-t1", "student_id": "X-2026-002",
                    "session_id": "CF-T"}).get("status") ==
              "enrollment_registered")
        p1 = call("S-B", "/transfer-orders", {
            "op_id": "op-demo-p1", "order_id": "TO-CF-FREE",
            "lines": [{"student_id": "X-2026-005", "from_session_id": "CF-Q",
                       "to_session_id": "CF-R"}]})
        check("P1 受理：X-005 可能腾出 CF-Q", p1["status"] == "PENDING", p1)
        p2 = call("S-B", "/transfer-orders", {
            "op_id": "op-demo-p2", "order_id": "TO-CF-IN",
            "lines": [{"student_id": "X-2026-002", "from_session_id": "CF-T",
                       "to_session_id": "CF-Q"}]})
        check("P2 被拒：{P1 不生效, P2 生效} 组合下 CF-Q=3>2",
              p2.get("error") == "capacity_forecast_exceeded"
              and p2["details"]["violations"][0]["session_id"] == "CF-Q"
              and p2["details"]["violations"][0]["worst_count"] == 3, p2)
        missing = call("S-B", "/order?order_id=TO-CF-IN", method="GET")
        check("被拒单不落库（查询 404）",
              missing.get("error") == "order_not_found", missing)
        p2s = call("S-B", "/transfer-orders", {
            "op_id": "op-demo-p2s", "order_id": "TO-CF-SWAP",
            "lines": [
                {"student_id": "X-2026-006", "from_session_id": "CF-Q",
                 "to_session_id": "CF-T"},
                {"student_id": "X-2026-002", "from_session_id": "CF-T",
                 "to_session_id": "CF-Q"},
            ]})
        check("净零互换 P2' 与 P1 并存仍受理",
              p2s["status"] == "PENDING"
              and p2s["required_origin_schools"] == ["S-A", "S-C"], p2s)
        check("冲突演示期间 CF-Q 实际名单仍是 X-005/X-006",
              [x["student_id"] for x in
               call("S-B", "/session-roster?session_id=CF-Q",
                    method="GET")["roster"]] ==
              ["X-2026-005", "X-2026-006"])
        check("P2' 经 S-C、S-A 分别批准并由 S-B 确认",
              call("S-C", "/order-approve",
                   {"op_id": "op-demo-p2s-sc",
                    "order_id": "TO-CF-SWAP"})["status"] == "PENDING"
              and call("S-A", "/order-approve",
                       {"op_id": "op-demo-p2s-sa",
                        "order_id": "TO-CF-SWAP"})["status"] == "READY"
              and call("S-B", "/order-confirm",
                       {"op_id": "op-demo-p2s-conf",
                        "order_id": "TO-CF-SWAP"})["status"] == "CONFIRMED")
        check("P2' 兑现后 CF-Q={X-002,X-005}，CF-T={X-006}",
              [x["student_id"] for x in
               call("S-B", "/session-roster?session_id=CF-Q",
                    method="GET")["roster"]] ==
              ["X-2026-002", "X-2026-005"]
              and [x["student_id"] for x in
                   call("S-B", "/session-roster?session_id=CF-T",
                        method="GET")["roster"]] == ["X-2026-006"])
        check("P1 仍在待办（未等其他单）",
              call("S-B", "/order?order_id=TO-CF-FREE",
                   method="GET")["status"] == "PENDING")
        call("S-A", "/order-approve",
             {"op_id": "op-demo-p1-sa", "order_id": "TO-CF-FREE"})
        p1c = call("S-B", "/order-confirm",
                   {"op_id": "op-demo-p1-conf", "order_id": "TO-CF-FREE"})
        check("P1 随后独立批准兑现", p1c["status"] == "CONFIRMED", p1c)
        check("P1 兑现后 CF-Q={X-002}，CF-R={X-005}",
              [x["student_id"] for x in
               call("S-B", "/session-roster?session_id=CF-Q",
                    method="GET")["roster"]] == ["X-2026-002"]
              and [x["student_id"] for x in
                   call("S-B", "/session-roster?session_id=CF-R",
                        method="GET")["roster"]] == ["X-2026-005"])

        print("== 5. 学生撞课在受理时拒绝 ==")
        call("S-B", "/sessions", {"op_id": "op-demo-dsnb",
             "session_id": "DS202-B", "course_code": "DS202",
             "course_name": "数据结构实验",
             "start_at": "2026-09-15T13:00:00+08:00",
             "end_at": "2026-09-15T15:00:00+08:00", "capacity": 4})
        clash = call("S-B", "/transfer-orders", {
            "op_id": "op-demo-clash", "order_id": "TO-CLASH",
            "lines": [{"student_id": "X-2026-001",
                       "from_session_id": "DS202-A",
                       "to_session_id": "DS202-B"}]})
        check("移入与 OS301-C(12-14) 重叠的场次被拒 schedule_clash",
              clash.get("error") == "schedule_clash", clash)

        print("== 6. 原校驳回 / 接收校撤单：整单失效，原排课照常 ==")
        wj = call("S-B", "/transfer-orders", {
            "op_id": "op-demo-wd1", "order_id": "TO-WD-REJ",
            "lines": [{"student_id": "X-2026-004",
                       "from_session_id": "CS101-B",
                       "to_session_id": "CS101-C"}]})
        check("驳回演示单受理", wj["status"] == "PENDING", wj)
        rj = call("S-C", "/order-reject",
                  {"op_id": "op-demo-rej1", "order_id": "TO-WD-REJ",
                   "reason": "该场次与原校安排冲突"})
        check("S-C 驳回 -> REJECTED", rj["status"] == "REJECTED"
              and rj["rejected_by"] == "S-C", rj)
        check("驳回后 CS101-B 仍有 X-004（原排课照常）",
              "X-2026-004" in [x["student_id"] for x in
               call("S-B", "/session-roster?session_id=CS101-B",
                    method="GET")["roster"]])
        wd = call("S-B", "/transfer-orders", {
            "op_id": "op-demo-wd2", "order_id": "TO-WD-WD",
            "lines": [{"student_id": "X-2026-006",
                       "from_session_id": "OS301-B",
                       "to_session_id": "OS301-A"}]})
        check("撤单演示单受理", wd["status"] == "PENDING", wd)
        wdr = call("S-B", "/order-withdraw",
                   {"op_id": "op-demo-wdraw", "order_id": "TO-WD-WD",
                    "reason": "接收校自行调整"})
        check("S-B 撤单 -> WITHDRAWN", wdr["status"] == "WITHDRAWN", wdr)
        check("撤单后 OS301-B 仍是 X-006",
              [x["student_id"] for x in
               call("S-B", "/session-roster?session_id=OS301-B",
                    method="GET")["roster"]] == ["X-2026-006"])

        print("== 7. 学校视角的单子、进度与办理顺序 ==")
        sa_orders = call("S-A", "/orders", method="GET")["orders"]
        sa_ids = {o["order_id"] for o in sa_orders}
        check("S-A 能看到本校参与的全部调班单",
              {"TO-SWAP-1", "TO-CF-FREE", "TO-CF-SWAP"} <= sa_ids, sa_ids)
        swap_detail = call("S-A", "/order?order_id=TO-SWAP-1", method="GET")
        check("单内审批进度与事件顺序完整",
              [e["action"] for e in swap_detail["events"]] ==
              ["CREATE_TRANSFER_ORDER", "APPROVE_ORDER", "APPROVE_ORDER",
               "CONFIRM_ORDER"],
              [e["action"] for e in swap_detail["events"]])
        check("S-D 与任何单无关 -> 空列表",
              call("S-D", "/orders", method="GET")["orders"] == [])
        s5 = call("S-A", "/student-schedule?student_id=X-2026-005",
                  method="GET")["schedule"]
        check("S-A 可查 X-005 兑现后的课表（含 CF-R）",
              any(s["session_id"] == "CF-R" for s in s5), s5)
        audit = call("S-B", "/audit", method="GET")["ops"]
        check("S-B 办理留痕包含全部写动作类型",
              {"REGISTER_SESSION", "REGISTER_ENROLLMENT",
               "CREATE_TRANSFER_ORDER", "SET_CAPACITY",
               "CONFIRM_ORDER", "WITHDRAW_ORDER"} <=
              {o["action"] for o in audit},
              sorted({o["action"] for o in audit}))

        print(f"\n全部本地调用示例检查通过 ✅  （S-B 共 {len(audit)} 个成功办理操作）")
    except AssertionError as exc:
        failures += 1
        print("\n" + str(exc))
        if server.stdout:
            print("--- server log tail ---")
            print("\n".join(server.stdout.read().splitlines()[-20:]))
    finally:
        server.terminate()
        server.wait(timeout=10)
    return failures


if __name__ == "__main__":
    sys.exit(1 if main() else 0)
