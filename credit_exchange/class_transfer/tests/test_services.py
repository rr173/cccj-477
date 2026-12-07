"""服务层测试：场次/上限/初始登记、成组调班生命周期、任意组合可行性、
幂等（按学校操作号）、权限、失败回滚，以及可行性算法对全局暴力枚举的交叉验证。
"""
from __future__ import annotations

import os
import random
import sys
import tempfile
import unittest
from datetime import datetime, timedelta, timezone

sys.path.insert(0, os.path.dirname(
    os.path.dirname(os.path.dirname(os.path.abspath(__file__)))))

from class_transfer import db as dbmod, schedule, services  # noqa: E402
from class_transfer.seed import seed  # noqa: E402

TZ = timezone(timedelta(hours=8))


def ts(day: int, hour: int, minute: int = 0) -> str:
    return datetime(2026, 12, day, hour, minute, tzinfo=TZ).isoformat()


class ServiceTestBase(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.db_path = os.path.join(self.tmp.name, "ct.db")
        seed(self.db_path, reset=True)
        self.conn = dbmod.connect(self.db_path)
        self.sa = self._school("S-A")
        self.sb = self._school("S-B")
        self.sc = self._school("S-C")
        self.sd = self._school("S-D")
        self._op_seq = 0

    def tearDown(self):
        self.conn.close()
        self.tmp.cleanup()

    def _school(self, sid):
        return self.conn.execute(
            "SELECT * FROM schools WHERE school_id=?", (sid,)).fetchone()

    def op(self, prefix="op"):
        self._op_seq += 1
        return f"{prefix}-{self._op_seq}"

    def call(self, fn, school, body):
        """调用写服务并提交；ServiceError 时回滚（与 HTTP 层行为一致）。"""
        try:
            result = fn(self.conn, school, body)
            self.conn.execute("COMMIT")
            return result
        except Exception:
            self.conn.execute("ROLLBACK")
            raise

    def expect_err(self, code, fn, *args, **kwargs):
        """断言调用抛 ServiceError 且错误码为 code。"""
        with self.assertRaises(services.ServiceError) as ctx:
            fn(*args, **kwargs)
        self.assertEqual(ctx.exception.code, code,
                         f"expected {code}, got {ctx.exception.code}: "
                         f"{ctx.exception.payload}")
        return ctx.exception

    def expect_write_error(self, code, fn, school, body):
        return self.expect_err(code, lambda: self.call(fn, school, body))

    # -- 业务快捷方式（内部已处理事务） ------------------------------------
    def register_session(self, school, sid, course, start, end, cap,
                          op=None, name="实验课"):
        return self.call(services.register_session, school, {
            "op_id": op or self.op("sess"), "session_id": sid,
            "course_code": course, "course_name": name,
            "start_at": start, "end_at": end, "capacity": cap})

    def set_capacity(self, school, sid, cap, op=None):
        return self.call(services.set_capacity, school, {
            "op_id": op or self.op("cap"), "session_id": sid, "capacity": cap})

    def enroll(self, school, student, sid, op=None):
        return self.call(services.register_enrollment, school, {
            "op_id": op or self.op("enr"), "student_id": student,
            "session_id": sid})

    def create_order(self, school, lines, oid=None, op=None, note=""):
        return self.call(services.create_order, school, {
            "op_id": op or self.op("order"),
            "order_id": oid or f"TO-{self._op_seq}",
            "note": note, "lines": lines})

    def line(self, student, frm, to, course=None):
        d = {"student_id": student, "from_session_id": frm,
             "to_session_id": to}
        if course:
            d["course_code"] = course
        return d

    def approve(self, school, oid, op=None):
        return self.call(services.approve_order, school,
                         {"op_id": op or self.op("appr"), "order_id": oid})

    def reject(self, school, oid, reason="test reject", op=None):
        return self.call(services.reject_order, school,
                         {"op_id": op or self.op("rej"), "order_id": oid,
                          "reason": reason})

    def withdraw(self, school, oid, reason="test withdraw", op=None):
        return self.call(services.withdraw_order, school,
                         {"op_id": op or self.op("wd"), "order_id": oid,
                          "reason": reason})

    def confirm(self, school, oid, op=None):
        return self.call(services.confirm_order, school,
                         {"op_id": op or self.op("conf"), "order_id": oid})

    def roster_ids(self, sid):
        r = services.session_roster(self.conn, self.sb, sid)
        return sorted(x["student_id"] for x in r["roster"])


class SessionAndCapacityTests(ServiceTestBase):
    def test_seed_is_feasible_and_full_sessions_are_full(self):
        self.assertEqual(self.roster_ids("CS101-A"),
                         ["X-2026-001", "X-2026-002"])
        self.assertEqual(self.roster_ids("CS101-B"),
                         ["X-2026-003", "X-2026-004"])
        self.assertEqual(services.feasibility_report(self.conn), [])

    def test_register_session_validation(self):
        r = self.register_session(self.sb, "S-NEW", "C9", ts(10, 8),
                                  ts(10, 10), 0)  # 上限 0 合法
        self.assertEqual(r["status"], "session_registered")
        self.assertEqual(r["session"]["capacity"], 0)
        self.expect_write_error("bad_time", services.register_session, self.sb, {
            "op_id": self.op(), "session_id": "S-BAD1", "course_code": "C9",
            "start_at": ts(10, 10), "end_at": ts(10, 8), "capacity": 1})
        self.expect_write_error("bad_time", services.register_session, self.sb, {
            "op_id": self.op(), "session_id": "S-BAD2", "course_code": "C9",
            "start_at": "2026-12-10T08:00:00", "end_at": ts(10, 10),
            "capacity": 1})  # 朴素时间缺时区
        self.expect_write_error("bad_capacity", services.register_session, self.sb, {
            "op_id": self.op(), "session_id": "S-BAD3", "course_code": "C9",
            "start_at": ts(10, 8), "end_at": ts(10, 10), "capacity": -1})
        self.expect_err("session_exists", self.register_session, self.sb,
                       "CS101-A", "C9", ts(10, 8), ts(10, 10), 1)
        # 同校同课同开始时间重复
        self.expect_err("session_time_exists", self.register_session, self.sb,
                        "S-DUP", "CS101",
                        "2026-09-14T08:00:00+08:00",
                        "2026-09-14T09:00:00+08:00", 1)

    def test_only_owner_can_revise_capacity(self):
        self.expect_write_error("forbidden", services.set_capacity, self.sa,
                                {"op_id": self.op(), "session_id": "CS101-A",
                                 "capacity": 5})
        self.expect_write_error("session_not_found", services.set_capacity, self.sb,
                                {"op_id": self.op(), "session_id": "NOPE",
                                 "capacity": 1})

    def test_capacity_revision_must_cover_pending_combinations(self):
        # CS101-A 实际 2 人且满员：直接把上限降到 1 拒绝
        self.expect_err("capacity_forecast_exceeded", self.set_capacity,
                        self.sb, "CS101-A", 1)
        # 提高上限可以
        r = self.set_capacity(self.sb, "CS101-A", 5)
        self.assertEqual(r["session"]["capacity"], 5)
        # CS101-C 实际 1 人：降到 0 拒绝（零上限容不下现有人）
        self.expect_err("capacity_forecast_exceeded", self.set_capacity,
                        self.sb, "CS101-C", 0)
        self.set_capacity(self.sb, "CS101-C", 1)  # 恰好等于实际人数，允许

    def test_capacity_revision_considers_pending_positive_delta(self):
        # Q cap3 现有 X-005/X-006（2 人）；在途单把 X-002 纯迁入 Q，
        # 受理时最坏 3 人恰好等于上限。之后把 Q 上限调到 2 必须拒绝，
        # 调到 3 允许——修订闸门同样要算在途单的最坏增量。
        self.register_session(self.sb, "Q", "CQ", ts(20, 8), ts(20, 10), 3)
        self.register_session(self.sb, "T", "CQ", ts(21, 8), ts(21, 10), 5)
        self.enroll(self.sb, "X-2026-005", "Q")
        self.enroll(self.sb, "X-2026-006", "Q")
        self.enroll(self.sb, "X-2026-002", "T")
        self.create_order(self.sb, [self.line("X-2026-002", "T", "Q")],
                          oid="TO-IN")
        # 查询接口的最坏人数也要计入在途单的正增量（实际名单仍为 2）
        listed = {s["session_id"]: s
                  for s in services.list_sessions(self.conn, self.sb)["sessions"]}
        self.assertEqual(listed["Q"]["actual_count"], 2)
        self.assertEqual(listed["Q"]["worst_case_count"], 3)
        self.expect_err("capacity_forecast_exceeded", self.set_capacity,
                        self.sb, "Q", 2)
        r = self.set_capacity(self.sb, "Q", 3)
        self.assertEqual(r["session"]["capacity"], 3)


class EnrollmentTests(ServiceTestBase):
    def test_initial_enrollment_and_duplicate_course(self):
        self.register_session(self.sb, "NEW1", "C-NEW", ts(11, 8),
                              ts(11, 10), 5)
        r = self.enroll(self.sb, "X-2026-002", "NEW1")
        self.assertEqual(r["status"], "enrollment_registered")
        self.assertTrue(any(s["course_code"] == "C-NEW"
                            for s in r["schedule"]))
        # 同一门课只能有一个场次
        self.register_session(self.sb, "NEW2", "C-NEW", ts(11, 10),
                              ts(11, 12), 5)
        self.expect_err("already_enrolled", self.enroll, self.sb,
                        "X-2026-002", "NEW2")

    def test_enrollment_authorization_and_missing(self):
        # S-A 不是这些学生的接收校
        self.expect_err("forbidden", self.enroll, self.sa,
                        "X-2026-001", "CS101-C")
        self.expect_err("student_not_found", self.enroll, self.sb,
                        "X-NOBODY", "CS101-C")
        self.expect_err("session_not_found", self.enroll, self.sb,
                        "X-2026-001", "GHOST")

    def test_enrollment_into_zero_capacity_rejected(self):
        self.register_session(self.sb, "ZERO", "C-ZERO", ts(12, 8),
                              ts(12, 10), 0)
        self.expect_err("capacity_forecast_exceeded", self.enroll, self.sb,
                        "X-2026-002", "ZERO")

    def test_enrollment_clash_and_back_to_back(self):
        # X-2026-001 已有 OS301-C：09-15 12:00-14:00
        # 新场次 13:00-15:00 与之重叠 -> 拒绝
        self.register_session(self.sb, "CLASH1", "C-CLASH",
                              "2026-09-15T13:00:00+08:00",
                              "2026-09-15T15:00:00+08:00", 5)
        self.expect_err("schedule_clash", self.enroll, self.sb,
                        "X-2026-001", "CLASH1")
        # 14:00 正好相接 -> 允许
        self.register_session(self.sb, "BACK2BACK", "C-B2B",
                              "2026-09-15T14:00:00+08:00",
                              "2026-09-15T16:00:00+08:00", 5)
        r = self.enroll(self.sb, "X-2026-001", "BACK2BACK")
        self.assertEqual(r["status"], "enrollment_registered")


class FullSwapLifecycleTests(ServiceTestBase):
    def setUp(self):
        super().setUp()
        self.swap = [
            self.line("X-2026-001", "CS101-A", "CS101-B"),
            self.line("X-2026-003", "CS101-B", "CS101-A"),
        ]

    def test_full_class_swap_accepted_without_free_seat(self):
        order = self.create_order(self.sb, self.swap, oid="TO-SWAP")
        self.assertEqual(order["status"], "PENDING")
        self.assertEqual(order["required_origin_schools"], ["S-A", "S-C"])
        self.assertEqual({a["school_id"]: a["state"]
                          for a in order["approvals"]},
                         {"S-A": "PENDING", "S-C": "PENDING"})
        # 待办期间实际名单仍是原安排
        self.assertEqual(self.roster_ids("CS101-A"),
                         ["X-2026-001", "X-2026-002"])
        self.assertEqual(self.roster_ids("CS101-B"),
                         ["X-2026-003", "X-2026-004"])

    def test_student_course_cannot_be_in_two_active_orders(self):
        self.create_order(self.sb, self.swap, oid="TO-1")
        # 另一张单再次涉及 X-001 的 CS101
        self.expect_err("student_course_pending", self.create_order, self.sb,
                        [self.line("X-2026-001", "CS101-A", "CS101-C")],
                        oid="TO-2")

    def test_multi_origin_approval_then_confirm_applies_atomically(self):
        self.create_order(self.sb, self.swap, oid="TO-SWAP")
        # 未批完不能确认
        self.expect_err("approvals_incomplete", self.confirm, self.sb, "TO-SWAP")
        # 无关学校不能批准
        self.expect_err("not_involved_origin", self.approve, self.sd, "TO-SWAP")
        a1 = self.approve(self.sa, "TO-SWAP")
        self.assertEqual(a1["status"], "PENDING")
        self.assertEqual({a["school_id"]: a["state"]
                          for a in a1["approvals"]},
                         {"S-A": "APPROVED", "S-C": "PENDING"})
        # 同一原校重复批准（新操作号）拒绝
        self.expect_err("already_approved", self.approve, self.sa, "TO-SWAP")
        a2 = self.approve(self.sc, "TO-SWAP")
        self.assertEqual(a2["status"], "READY")
        conf = self.confirm(self.sb, "TO-SWAP")
        self.assertEqual(conf["status"], "CONFIRMED")
        self.assertEqual(conf["applied_lines"], 2)
        # 名单与课表一起改动
        self.assertEqual(self.roster_ids("CS101-A"),
                         ["X-2026-002", "X-2026-003"])
        self.assertEqual(self.roster_ids("CS101-B"),
                         ["X-2026-001", "X-2026-004"])
        sched = services.student_schedule(self.conn, self.sa, "X-2026-001")
        cs = [s for s in sched["schedule"] if s["course_code"] == "CS101"][0]
        self.assertEqual(cs["session_id"], "CS101-B")
        # 全局不变量仍成立
        self.assertEqual(services.feasibility_report(self.conn), [])

    def test_origin_reject_invalidates_whole_order_and_keeps_schedule(self):
        self.create_order(self.sb, self.swap, oid="TO-REJ")
        self.approve(self.sa, "TO-REJ")
        r = self.reject(self.sc, "TO-REJ", reason="时间冲突")
        self.assertEqual(r["status"], "REJECTED")
        self.assertEqual(r["rejected_by"], "S-C")
        # 原排课照常
        self.assertEqual(self.roster_ids("CS101-A"),
                         ["X-2026-001", "X-2026-002"])
        self.assertEqual(self.roster_ids("CS101-B"),
                         ["X-2026-003", "X-2026-004"])
        # 终态单不能再确认/批准/撤
        self.expect_err("order_not_active", self.confirm, self.sb, "TO-REJ")
        self.expect_err("order_not_active", self.approve, self.sa, "TO-REJ")
        self.expect_err("order_not_active", self.withdraw, self.sb, "TO-REJ")

    def test_receiving_withdraw_keeps_schedule(self):
        self.create_order(self.sb, self.swap, oid="TO-WD")
        # 原校不能替接收校撤单
        self.expect_err("forbidden", self.withdraw, self.sa, "TO-WD")
        r = self.withdraw(self.sb, "TO-WD", reason="教务调整")
        self.assertEqual(r["status"], "WITHDRAWN")
        self.assertEqual(self.roster_ids("CS101-A"),
                         ["X-2026-001", "X-2026-002"])
        # 撤单后同一学生课程可重新建单
        again = self.create_order(self.sb, self.swap, oid="TO-WD2")
        self.assertEqual(again["status"], "PENDING")

    def test_structural_validation(self):
        # 课程不一致
        self.expect_err("course_mismatch", self.create_order, self.sb,
                        [self.line("X-2026-001", "CS101-A", "DS202-A")])
        # 同场次
        self.expect_err("same_session", self.create_order, self.sb,
                        [self.line("X-2026-001", "CS101-A", "CS101-A")])
        # from 不是当前场次（X-002 当前在 CS101-A）
        self.expect_err("from_session_not_current", self.create_order, self.sb,
                        [self.line("X-2026-002", "CS101-B", "CS101-C")])
        # 调用校不是学生接收校
        self.expect_err("forbidden", self.create_order, self.sa,
                        [self.line("X-2026-001", "CS101-A", "CS101-B")])
        # 空 lines
        self.expect_write_error("bad_lines", services.create_order, self.sb,
                                {"op_id": self.op(), "lines": []})
        # 单内同一学生同一课程两行（第二行 from 是第一行的 to，仍属重复课程）
        self.expect_err("duplicate_line", self.create_order, self.sb, [
            self.line("X-2026-001", "CS101-A", "CS101-B"),
            self.line("X-2026-001", "CS101-B", "CS101-C"),
        ])

    def test_failed_order_leaves_no_trace(self):
        # X-002 当前在 CS101-A，却声称从 CS101-B 换出 -> 校验失败
        with self.assertRaises(services.ServiceError):
            self.create_order(self.sb,
                              [self.line("X-2026-002", "CS101-B", "CS101-C")],
                              oid="TO-FAIL", op="op-fail-create")
        self.assertIsNone(self.conn.execute(
            "SELECT 1 FROM transfer_orders WHERE order_id='TO-FAIL'").fetchone())
        self.assertIsNone(self.conn.execute(
            "SELECT 1 FROM op_log WHERE op_id='op-fail-create'").fetchone())
        self.assertEqual(self.conn.execute(
            "SELECT COUNT(*) n FROM order_approvals").fetchone()["n"], 0)
        self.assertEqual(self.conn.execute(
            "SELECT COUNT(*) n FROM order_lines").fetchone()["n"], 0)


class IdempotencyTests(ServiceTestBase):
    def test_same_op_same_body_replays_original_receipt(self):
        body = {"op_id": "OP-SAME-1", "session_id": "IDEM-S",
                "course_code": "C-IDEM", "start_at": ts(30, 8),
                "end_at": ts(30, 10), "capacity": 2}
        first = self.call(services.register_session, self.sb, dict(body))
        second = self.call(services.register_session, self.sb, dict(body))
        self.assertNotIn("idempotent_replay", first)
        self.assertTrue(second["idempotent_replay"])
        self.assertEqual(second["session"]["session_id"],
                         first["session"]["session_id"])
        self.assertEqual(second["op_seq"], first["op_seq"])
        self.assertEqual(self.conn.execute(
            "SELECT COUNT(*) n FROM op_log WHERE op_id='OP-SAME-1'").fetchone()["n"],
            1)

    def test_same_op_changed_content_rejected(self):
        body = {"op_id": "OP-TAMPER", "session_id": "T1", "course_code": "C",
                "start_at": ts(30, 8), "end_at": ts(30, 10), "capacity": 2}
        self.call(services.register_session, self.sb, body)
        tampered = dict(body, capacity=9)
        err = self.expect_write_error("op_id_reused", services.register_session,
                                      self.sb, tampered)
        self.assertEqual(err.payload["details"]["reason"], "content_changed")

    def test_same_op_switching_action_rejected(self):
        self.call(services.set_capacity, self.sb,
                  {"op_id": "OP-ACTION", "session_id": "CS101-A", "capacity": 4})
        err = self.expect_write_error("op_id_reused", services.approve_order,
                                      self.sb, {"op_id": "OP-ACTION",
                                                "order_id": "TO-X"})
        self.assertEqual(err.payload["details"]["reason"], "action_changed")

    def test_op_namespace_is_per_school(self):
        # 同一操作号在 S-B 与 S-A 各自的操作号空间里是两笔不同操作
        r1 = self.call(services.register_session, self.sb, {
            "op_id": "SHARED-OP", "session_id": "SB-OWN", "course_code": "C",
            "start_at": ts(30, 8), "end_at": ts(30, 10), "capacity": 1})
        r2 = self.call(services.register_session, self.sa, {
            "op_id": "SHARED-OP", "session_id": "SA-OWN", "course_code": "C",
            "start_at": ts(30, 8), "end_at": ts(30, 10), "capacity": 1})
        self.assertEqual(r1["session"]["school_id"], "S-B")
        self.assertEqual(r2["session"]["school_id"], "S-A")
        self.assertEqual(self.conn.execute(
            "SELECT COUNT(*) n FROM op_log WHERE op_id='SHARED-OP'").fetchone()["n"],
            2)


class CombinationFeasibilityTests(ServiceTestBase):
    def _world(self):
        self.register_session(self.sb, "Q", "CQ", ts(20, 8), ts(20, 10), 2)
        self.register_session(self.sb, "R", "CQ", ts(20, 10), ts(20, 12), 5)
        self.register_session(self.sb, "T", "CQ", ts(21, 8), ts(21, 10), 5)
        self.enroll(self.sb, "X-2026-005", "Q")
        self.enroll(self.sb, "X-2026-006", "Q")
        self.enroll(self.sb, "X-2026-002", "T")

    def test_pending_possible_free_seat_is_not_counted(self):
        self._world()
        # P1：X-005 从满员 Q 迁出到 R（可能腾出 Q 的一个位置）
        self.create_order(self.sb,
                          [self.line("X-2026-005", "Q", "R")], oid="TO-P1")
        # P2：X-002 从 T 纯迁入 Q；组合 {P1 不生效, P2 生效} 时 Q=3 超员
        self.expect_err(
            "capacity_forecast_exceeded", self.create_order, self.sb,
            [self.line("X-2026-002", "T", "Q")], oid="TO-P2")
        # 被拒单不留痕
        self.assertIsNone(self.conn.execute(
            "SELECT 1 FROM transfer_orders WHERE order_id='TO-P2'").fetchone())

    def test_net_zero_swap_coexists_with_freeing_order_and_executes_independently(self):
        self._world()
        self.create_order(self.sb,
                          [self.line("X-2026-005", "Q", "R")], oid="TO-P1")
        # P2'：X-006 Q→T 与 X-002 T→Q 的互换，对 Q/T 净增减为 0
        p2 = self.create_order(self.sb, [
            self.line("X-2026-006", "Q", "T"),
            self.line("X-2026-002", "T", "Q"),
        ], oid="TO-P2S")
        self.assertEqual(p2["status"], "PENDING")
        self.assertEqual(services.feasibility_report(self.conn), [])
        # 先兑现 P2'（涉及 S-C 的 X-006 与 S-A 的 X-002）
        self.approve(self.sc, "TO-P2S")
        self.approve(self.sa, "TO-P2S")
        self.confirm(self.sb, "TO-P2S")
        self.assertEqual(self.roster_ids("Q"), ["X-2026-002", "X-2026-005"])
        self.assertEqual(self.roster_ids("T"), ["X-2026-006"])
        # P1 仍待办，随后独立批准兑现，不等任何其他单
        self.approve(self.sa, "TO-P1")
        self.confirm(self.sb, "TO-P1")
        self.assertEqual(self.roster_ids("Q"), ["X-2026-002"])
        self.assertEqual(self.roster_ids("R"), ["X-2026-005"])
        self.assertEqual(services.feasibility_report(self.conn), [])

    def test_clash_under_combination_is_rejected_but_single_safe_order_accepted(self):
        # 课程 CL909 / CL910，同一学生 X-2026-005 跨两门课
        self.register_session(self.sb, "CLA", "CL909",
                              "2026-11-02T09:00:00+08:00",
                              "2026-11-02T11:00:00+08:00", 5)
        self.register_session(self.sb, "CLB", "CL909",
                              "2026-11-02T11:00:00+08:00",
                              "2026-11-02T13:00:00+08:00", 5)
        self.register_session(self.sb, "CLC", "CL909",
                              "2026-11-03T09:00:00+08:00",
                              "2026-11-03T11:00:00+08:00", 5)
        self.register_session(self.sb, "DLC", "CL910",
                              "2026-11-03T09:00:00+08:00",
                              "2026-11-03T11:00:00+08:00", 5)
        self.register_session(self.sb, "DLA", "CL910",
                              "2026-11-02T11:00:00+08:00",
                              "2026-11-02T13:00:00+08:00", 5)
        self.enroll(self.sb, "X-2026-005", "CLA")
        self.enroll(self.sb, "X-2026-005", "DLC")
        # K1：CL909 CLA(09-11) -> CLB(11-13)；与基线 CL910 DLC(次日) 不撞
        self.create_order(self.sb,
                          [self.line("X-2026-005", "CLA", "CLB")], oid="TO-K1")
        # K2 单独看：DLC(次日09-11) -> DLA(11-02 11-13)，与基线 CLA(09-11)
        # 首尾相接；但 {K1,K2} 同时生效时 CLB 与 DLA 完全重叠 -> 拒绝
        self.expect_err("schedule_clash", self.create_order, self.sb,
                        [self.line("X-2026-005", "DLC", "DLA")], oid="TO-K2")
        # 撤掉 K1 后，K2 的任意组合只剩自身/不生效 -> 可受理
        self.withdraw(self.sb, "TO-K1")
        k2 = self.create_order(self.sb,
                               [self.line("X-2026-005", "DLC", "DLA")],
                               oid="TO-K2")
        self.assertEqual(k2["status"], "PENDING")

    def test_direct_clash_in_new_order_rejected(self):
        # X-001 基线有 OS301-C 09-15 12-14；把 DS202-A(10-12) 移到
        # 09-15 13-15 的新 DS202 场次 -> 单内即撞
        self.register_session(self.sb, "DS-NEW", "DS202",
                              "2026-09-15T13:00:00+08:00",
                              "2026-09-15T15:00:00+08:00", 4)
        self.expect_err("schedule_clash", self.create_order, self.sb,
                        [self.line("X-2026-001", "DS202-A", "DS-NEW")])


class QueryAuthorizationTests(ServiceTestBase):
    def test_student_schedule_visibility_by_relationship(self):
        ok = services.student_schedule(self.conn, self.sa, "X-2026-001")
        self.assertTrue(any(s["course_code"] == "CS101" for s in ok["schedule"]))
        ok2 = services.student_schedule(self.conn, self.sc, "X-2026-003")
        self.assertTrue(ok2["schedule"])
        # S-A 与 X-003（原校 S-C）无交换关系
        self.expect_err("forbidden", services.student_schedule, self.conn,
                        self.sa, "X-2026-003")
        # S-D 与任何学生都无关系
        self.expect_err("forbidden", services.student_schedule, self.conn,
                        self.sd, "X-2026-001")
        # 接收校 S-B 可查所有本校接收学生
        self.assertEqual(
            len(services.student_schedule(self.conn, self.sb, "X-2026-006")["schedule"]),
            1)

    def test_session_roster_is_receiving_only(self):
        r = services.session_roster(self.conn, self.sb, "CS101-A")
        self.assertEqual([x["student_id"] for x in r["roster"]],
                         ["X-2026-001", "X-2026-002"])
        self.expect_err("forbidden", services.session_roster, self.conn,
                        self.sa, "CS101-A")

    def test_order_visibility_and_progress_listing(self):
        self.create_order(self.sb, [
            self.line("X-2026-001", "CS101-A", "CS101-B"),
            self.line("X-2026-003", "CS101-B", "CS101-A"),
        ], oid="TO-VIS")
        for school in (self.sb, self.sa, self.sc):
            d = services.order_detail(self.conn, school, "TO-VIS")
            self.assertEqual(d["order_id"], "TO-VIS")
        self.expect_err("forbidden", services.order_detail, self.conn,
                        self.sd, "TO-VIS")
        self.expect_err("order_not_found", services.order_detail, self.conn,
                        self.sb, "TO-NOPE")
        sa_orders = services.list_orders(self.conn, self.sa)["orders"]
        self.assertIn("TO-VIS", [o["order_id"] for o in sa_orders])
        sd_orders = services.list_orders(self.conn, self.sd)["orders"]
        self.assertEqual(sd_orders, [])
        pending = services.list_orders(self.conn, self.sb, status="PENDING")["orders"]
        self.assertTrue(all(o["status"] == "PENDING" for o in pending))
        self.expect_err("bad_status", services.list_orders, self.conn, self.sb,
                        status="BOGUS")

    def test_audit_trail_is_per_school_and_order_events(self):
        self.create_order(self.sb,
                          [self.line("X-2026-002", "CS101-A", "CS101-C")],
                          oid="TO-AUD")
        self.approve(self.sa, "TO-AUD")
        audit_b = services.audit_trail(self.conn, self.sb)["ops"]
        self.assertTrue(any(o["action"] == "CREATE_TRANSFER_ORDER"
                            and o["ref_id"] == "TO-AUD" for o in audit_b))
        audit_a = services.audit_trail(self.conn, self.sa)["ops"]
        self.assertTrue(any(o["action"] == "APPROVE_ORDER" for o in audit_a))
        detail = services.order_detail(self.conn, self.sb, "TO-AUD")
        actions = [e["action"] for e in detail["events"]]
        self.assertEqual(actions, ["CREATE_TRANSFER_ORDER", "APPROVE_ORDER"])


class FeasibilityAlgorithmCrossCheck(unittest.TestCase):
    """随机合法小世界：主算法与全局 2^n 暴力枚举的"是否存在违规"必须一致。

    生成的世界遵守领域约束：每张单内 (学生,课程) 至多一行；同一
    (学生,课程) 至多出现在一张在途单上（与服务层受理互斥一致）；
    每条动作的 from 等于该学生该课程的当前场次。
    """

    def test_evaluate_matches_brute_force(self):
        rng = random.Random(20261207)
        for world in range(500):
            n_sessions = rng.randint(1, 6)
            sessions = {}
            for i in range(n_sessions):
                day = rng.randint(1, 5)
                h1 = rng.randint(8, 15)
                start = datetime(2026, 12, day, h1, tzinfo=TZ)
                end = start + timedelta(hours=rng.choice([1, 2]))
                sessions[f"S{i}"] = schedule.SessionInfo(
                    f"S{i}", start, end, rng.randint(0, 3))
            n_students = rng.randint(1, 4)
            base = {f"U{u}": {} for u in range(n_students)}
            pair_owner: dict[tuple[str, str], int] = {}
            for u in range(n_students):
                for c in range(rng.randint(1, 3)):
                    base[f"U{u}"][f"C{c}"] = rng.choice(list(sessions))
            orders = []
            for oi in range(rng.randint(0, 4)):
                moves = []
                used_pairs: set[tuple[str, str]] = set()
                for _ in range(rng.randint(1, 3)):
                    u = rng.choice(list(base))
                    c = rng.choice(list(base[u]))
                    pair = (u, c)
                    if pair in used_pairs or pair in pair_owner:
                        continue
                    frm = base[u][c]
                    to = rng.choice(list(sessions))
                    if to == frm:
                        continue
                    used_pairs.add(pair)
                    pair_owner[pair] = oi
                    moves.append(schedule.Move(u, c, frm, to))
                if moves:
                    orders.append((f"O{oi}", moves))
            ev = schedule.evaluate(sessions, base, orders)
            bf = schedule.brute_force_combo_violations(sessions, base, orders)
            self.assertEqual(bool(ev), bool(bf),
                             f"world {world} mismatch:\n eval={ev[:3]}\n"
                             f" brute={bf[:3]}\n sessions={sessions}\n"
                             f" base={base}\n orders={orders}")


if __name__ == "__main__":
    unittest.main(verbosity=2)
