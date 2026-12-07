"""服务层测试：完整结算生命周期、幂等、权限、失败回滚、并发与重启。"""
import json
import os
import sys
import tempfile
import threading
import unittest

sys.path.insert(0, os.path.dirname(
    os.path.dirname(os.path.dirname(os.path.abspath(__file__)))))

from school_settlement import db as dbmod, security, services  # noqa: E402
from school_settlement.seed import seed  # noqa: E402


class ServiceTestBase(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.db_path = os.path.join(self.tmp.name, "settle.db")
        seed(self.db_path, reset=True)
        self.conn = dbmod.connect(self.db_path)
        self.sa = self.conn.execute(
            "SELECT * FROM schools WHERE school_id='S-A'").fetchone()
        self.sb = self.conn.execute(
            "SELECT * FROM schools WHERE school_id='S-B'").fetchone()
        self.create_partnership()

    def tearDown(self):
        self.conn.close()
        self.tmp.cleanup()

    def call(self, fn, school, body, raw_body=None):
        try:
            result = (fn(self.conn, school, body, raw_body=raw_body)
                      if raw_body is not None else fn(self.conn, school, body))
            self.conn.execute("COMMIT")
            return result
        except Exception:
            self.conn.execute("ROLLBACK")
            raise

    def expect_error(self, code, fn, school, body, raw_body=None):
        with self.assertRaises(services.ServiceError) as ctx:
            self.call(fn, school, body, raw_body)
        self.assertEqual(ctx.exception.code, code)

    def create_partnership(self, op_id="op-p-1"):
        ts, nonce = security.now_iso(), security.new_nonce()
        body = {"op_id": op_id, "partnership_id": "P-1",
                "school_a": "S-A", "school_b": "S-B",
                "start_month": "2026-09"}
        canonical = security.canonical_json(body)
        counters = {"S-A": security.sign(
            "POST", "/partnerships", "S-A", self.sa["hmac_key"],
            ts, nonce, canonical)}
        raw = json.dumps({**body, "counter_signatures": counters},
                         separators=(",", ":")).encode()
        full = {**body, "counter_signatures": counters,
                "X-Timestamp": ts, "X-Nonce": nonce,
                "_request_signature": security.sign(
                    "POST", "/partnerships", "S-B", self.sb["hmac_key"],
                    ts, nonce, raw)}
        return self.call(services.create_partnership, self.sb, full, raw)

    def fee(self, school, op_id, student, amount, fee_id=None):
        body = {"op_id": op_id, "partnership_id": "P-1",
                "student_id": student, "amount_cents": amount}
        if fee_id:
            body["fee_id"] = fee_id
        return self.call(services.register_fee, school, body)

    def refund(self, school, op_id, fee_id, amount, refund_id=None):
        body = {"op_id": op_id, "partnership_id": "P-1",
                "fee_id": fee_id, "amount_cents": amount}
        if refund_id:
            body["refund_id"] = refund_id
        return self.call(services.register_refund, school, body)

    def close(self, school, op_id, month):
        return self.call(services.close_month, school,
                         {"op_id": op_id, "partnership_id": "P-1",
                          "month": month})

    def remit(self, school, op_id, rm_id, amount):
        return self.call(services.send_remittance, school,
                         {"op_id": op_id, "partnership_id": "P-1",
                          "remittance_id": rm_id, "amount_cents": amount})

    def arrive(self, school, op_id, rm_id):
        return self.call(services.confirm_arrival, school,
                         {"op_id": op_id, "remittance_id": rm_id})

    def writeoff(self, school, op_id, rm_id, amount):
        return self.call(services.write_off, school,
                         {"op_id": op_id, "partnership_id": "P-1",
                          "remittance_id": rm_id, "amount_cents": amount})

    def bank_return(self, school, op_id, rm_id, return_id, amount):
        return self.call(services.bank_return, school,
                         {"op_id": op_id, "partnership_id": "P-1",
                          "remittance_id": rm_id, "return_id": return_id,
                          "amount_cents": amount})

    def debt(self, month):
        return self.conn.execute(
            "SELECT * FROM debts WHERE partnership_id='P-1' AND month=?",
            (month,)).fetchone()


class MonthlyCloseTests(ServiceTestBase):
    def test_higher_net_school_pays_difference(self):
        self.fee(self.sa, "op-f1", "X-1", 1000, fee_id="F-A1")
        self.fee(self.sb, "op-f2", "X-2", 600, fee_id="F-B1")
        st = self.close(self.sa, "op-c1", "2026-09")
        self.assertEqual(st["payer_school"], "S-A")
        self.assertEqual(st["payee_school"], "S-B")
        self.assertEqual(st["difference_cents"], 400)
        self.assertEqual(st["net"], {"S-A": 1000, "S-B": 600})
        debt = self.debt("2026-09")
        self.assertEqual(debt["remaining_cents"], 400)
        self.assertEqual(debt["status"], "OPEN")
        # 开放月推进
        p = self.conn.execute(
            "SELECT open_month FROM partnerships WHERE partnership_id='P-1'"
        ).fetchone()
        self.assertEqual(p["open_month"], "2026-10")
        # 明细快照保留
        self.assertEqual(len(st["entries"]), 2)

    def test_zero_difference_statement_has_no_debt(self):
        self.fee(self.sa, "op-f1", "X-1", 500)
        self.fee(self.sb, "op-f2", "X-2", 500)
        st = self.close(self.sb, "op-c1", "2026-09")
        self.assertIsNone(st["payer_school"])
        self.assertEqual(st["difference_cents"], 0)
        self.assertIsNone(st["debt"])
        self.assertEqual(self.debt("2026-09"), None)

    def test_only_open_month_can_close(self):
        self.fee(self.sa, "op-f1", "X-1", 100)
        self.expect_error("month_not_open", services.close_month, self.sa,
                          {"op_id": "op-bad", "partnership_id": "P-1",
                           "month": "2026-08"})
        self.close(self.sa, "op-c1", "2026-09")
        # 结过账的月份不能再结
        self.expect_error("month_not_open", services.close_month, self.sa,
                          {"op_id": "op-c2", "partnership_id": "P-1",
                           "month": "2026-09"})


class RefundTests(ServiceTestBase):
    def test_refund_caps_at_fee_and_requires_collector(self):
        r = self.fee(self.sa, "op-f1", "X-1", 1000, fee_id="F-A1")
        self.assertEqual(r["refunded_cents"], 0)
        self.refund(self.sa, "op-r1", "F-A1", 400, refund_id="RFD-1")
        again = self.refund(self.sa, "op-r2", "F-A1", 600)
        self.assertEqual(again["fee_refunded_cents"], 1000)
        # 累计不得超过原收金额
        self.expect_error("refund_exceeds_fee", services.register_refund,
                          self.sa, {"op_id": "op-r3",
                                    "partnership_id": "P-1",
                                    "fee_id": "F-A1", "amount_cents": 1})
        # 只有原收款校能退
        self.expect_error("forbidden", services.register_refund, self.sb,
                          {"op_id": "op-r4", "partnership_id": "P-1",
                           "fee_id": "F-A1", "amount_cents": 1})

    def test_refund_after_close_counts_in_new_month_and_can_reverse_direction(self):
        self.fee(self.sa, "op-f1", "X-1", 1000, fee_id="F-A1")
        self.fee(self.sb, "op-f2", "X-2", 600, fee_id="F-B1")
        sep = self.close(self.sa, "op-c1", "2026-09")   # A 付 B 400
        self.assertEqual(sep["difference_cents"], 400)
        # 十月：A 对已结账费用退款 1000（净额 A=-1000），方向反转
        self.refund(self.sa, "op-r1", "F-A1", 1000)
        octo = self.close(self.sb, "op-c2", "2026-10")
        self.assertEqual(octo["payer_school"], "S-B")
        self.assertEqual(octo["payee_school"], "S-A")
        self.assertEqual(octo["difference_cents"], 1000)
        # 原九月单金额与明细仍可查询且不变
        st = services.list_statements(self.conn, self.sa, "P-1")
        sep_row = next(s for s in st["statements"] if s["month"] == "2026-09")
        self.assertEqual(sep_row["difference_cents"], 400)
        self.assertEqual(len(sep_row["entries"]), 2)
        oct_row = next(s for s in st["statements"] if s["month"] == "2026-10")
        self.assertEqual(oct_row["entries"][0]["kind"], "REFUND")


class RemittanceAndWriteOffTests(ServiceTestBase):
    def _two_months_debts(self):
        # 9 月：A 净 1000 vs B 600 → A 付 B 400
        self.fee(self.sa, "op-f1", "X-1", 1000, fee_id="F-A1")
        self.fee(self.sb, "op-f2", "X-2", 600, fee_id="F-B1")
        self.close(self.sa, "op-c1", "2026-09")
        # 10 月：B 净 1500 vs A 500 → B 付 A 1000（反方向）
        self.fee(self.sa, "op-f3", "X-1", 500)
        self.fee(self.sb, "op-f4", "X-2", 1500)
        self.close(self.sb, "op-c2", "2026-10")

    def test_in_transit_cannot_writeoff_and_payee_only_confirms(self):
        self._two_months_debts()
        self.remit(self.sa, "op-rm1", "RM-1", 400)
        # 付款校不能确认到账
        self.expect_error("forbidden", services.confirm_arrival, self.sa,
                          {"op_id": "op-bad", "remittance_id": "RM-1"})
        # 在途不能核销
        self.expect_error("not_arrived", services.write_off, self.sb,
                          {"op_id": "op-bad2", "partnership_id": "P-1",
                           "remittance_id": "RM-1", "amount_cents": 100})
        self.arrive(self.sb, "op-av1", "RM-1")
        # 不能重复确认
        self.expect_error("already_arrived", services.confirm_arrival,
                          self.sb, {"op_id": "op-av2",
                                    "remittance_id": "RM-1"})

    def test_fifo_writeoff_cross_month_partial_and_unused_money_stays(self):
        self._two_months_debts()
        self.remit(self.sa, "op-rm1", "RM-1", 1000)
        self.arrive(self.sb, "op-av1", "RM-1")
        # 分次核销 A→B 的 9 月欠款 400
        w1 = self.writeoff(self.sb, "op-wo1", "RM-1", 300)
        self.assertEqual(w1["applications"][0]["month"], "2026-09")
        self.assertEqual(self.debt("2026-09")["remaining_cents"], 100)
        w2 = self.writeoff(self.sb, "op-wo2", "RM-1", 100)
        self.assertEqual(self.debt("2026-09")["status"], "CLEARED")
        # 同方向已无欠款：再核销被拒
        self.expect_error("amount_exceeds_debt", services.write_off, self.sb,
                          {"op_id": "op-wo3", "partnership_id": "P-1",
                           "remittance_id": "RM-1", "amount_cents": 1})
        # 未用 600 分留在原汇款下
        bal = services.remittance_balances(self.conn, self.sb, "P-1")
        rm = next(r for r in bal["remittances"]
                  if r["remittance_id"] == "RM-1")
        self.assertEqual(rm["available_cents"], 600)

    def test_writeoff_capped_by_available_and_rolls_back_on_failure(self):
        self._two_months_debts()
        self.remit(self.sa, "op-rm1", "RM-1", 100)
        self.arrive(self.sb, "op-av1", "RM-1")
        before = self.conn.execute(
            "SELECT applied_cents FROM remittances WHERE remittance_id='RM-1'"
        ).fetchone()["applied_cents"]
        self.expect_error("amount_exceeds_available", services.write_off,
                          self.sb, {"op_id": "op-bad",
                                    "partnership_id": "P-1",
                                    "remittance_id": "RM-1",
                                    "amount_cents": 101})
        # 失败请求不留部分账目
        self.assertEqual(
            self.conn.execute(
                "SELECT COUNT(*) n FROM write_offs").fetchone()["n"], 0)
        self.assertEqual(
            self.conn.execute(
                "SELECT applied_cents FROM remittances "
                "WHERE remittance_id='RM-1'").fetchone()["applied_cents"],
            before)
        self.assertEqual(self.debt("2026-09")["remaining_cents"], 400)

    def test_opposite_direction_debt_needs_its_own_remittance(self):
        self._two_months_debts()
        # RM-1 是 A→B 方向，不能拿去抵 B→A 的 10 月欠款
        self.remit(self.sa, "op-rm1", "RM-1", 1000)
        self.arrive(self.sb, "op-av1", "RM-1")
        self.writeoff(self.sb, "op-wo1", "RM-1", 400)  # 9 月清掉
        self.expect_error("amount_exceeds_debt", services.write_off, self.sb,
                          {"op_id": "op-wo2", "partnership_id": "P-1",
                           "remittance_id": "RM-1", "amount_cents": 10})
        # 反方向汇款
        self.remit(self.sb, "op-rm2", "RM-2", 1000)
        self.arrive(self.sa, "op-av2", "RM-2")
        self.writeoff(self.sa, "op-wo3", "RM-2", 1000)
        self.assertEqual(self.debt("2026-10")["status"], "CLEARED")


class BankReturnTests(ServiceTestBase):
    def setUp(self):
        super().setUp()
        # 9 月 A→B 欠款 400
        self.fee(self.sa, "op-f1", "X-1", 1000, fee_id="F-A1")
        self.fee(self.sb, "op-f2", "X-2", 600, fee_id="F-B1")
        self.close(self.sa, "op-c1", "2026-09")
        self.remit(self.sa, "op-rm1", "RM-1", 1000)
        self.arrive(self.sb, "op-av1", "RM-1")
        self.writeoff(self.sb, "op-wo1", "RM-1", 300)
        self.writeoff(self.sb, "op-wo2", "RM-1", 100)  # 9 月欠款清零

    def test_return_uses_available_then_lifo_and_reopens_debt(self):
        # 已核销 400，可用 600。退 700：先扣 600 可用，再逆序倒扣最后一笔 100
        ret = self.bank_return(self.sb, "op-rt1", "RM-1", "RT-1", 700)
        self.assertEqual(ret["from_available_cents"], 600)
        self.assertEqual(
            [(r["application_id"], r["amount_cents"])
             for r in ret["reversals"]],
            [(ret["reversals"][0]["application_id"], 100)])
        debt = self.debt("2026-09")
        self.assertEqual(debt["status"], "OPEN")
        self.assertEqual(debt["remaining_cents"], 100)
        rm = self.conn.execute(
            "SELECT * FROM remittances WHERE remittance_id='RM-1'").fetchone()
        self.assertEqual(rm["returned_cents"], 700)
        self.assertEqual(rm["reversed_cents"], 100)
        self.assertEqual(services.remittance_balances(
            self.conn, self.sb, "P-1")["remittances"][0]["available_cents"], 0)

    def test_return_caps_at_arrival_and_other_remittance_stays_effective(self):
        self.bank_return(self.sb, "op-rt1", "RM-1", "RT-1", 700)
        # 累计退汇不得超过原到账额
        self.expect_error("return_exceeds_arrival", services.bank_return,
                          self.sb, {"op_id": "op-rt2",
                                    "partnership_id": "P-1",
                                    "remittance_id": "RM-1",
                                    "return_id": "RT-2", "amount_cents": 400})
        # 独立退汇流水号不能重复（额度内仍被拒）
        self.expect_error("return_exists", services.bank_return, self.sb,
                          {"op_id": "op-rt4", "partnership_id": "P-1",
                           "remittance_id": "RM-1", "return_id": "RT-1",
                           "amount_cents": 100})
        # 再退 300（累计 1000）：逆序倒扣最早那笔 300，欠款恢复到 400 原值
        ret = self.bank_return(self.sb, "op-rt3", "RM-1", "RT-3", 300)
        self.assertEqual(ret["from_available_cents"], 0)
        self.assertEqual(ret["reversals"][0]["amount_cents"], 300)
        self.assertEqual(self.debt("2026-09")["remaining_cents"], 400)

    def test_reopened_debt_can_be_cleared_by_later_arrival(self):
        self.bank_return(self.sb, "op-rt1", "RM-1", "RT-1", 700)  # 恢复 100
        # 后来到账的钱只在办理核销时抵扣
        self.remit(self.sa, "op-rm2", "RM-2", 100)
        in_transit = services.list_in_transit(self.conn, self.sb, "P-1")
        self.assertEqual(len(in_transit["in_transit"]), 1)
        self.assertEqual(self.debt("2026-09")["remaining_cents"], 100)
        self.arrive(self.sb, "op-av2", "RM-2")
        self.writeoff(self.sb, "op-wo3", "RM-2", 100)
        self.assertEqual(self.debt("2026-09")["status"], "CLEARED")
        # 来源可查：欠款的核销与退汇恢复来源
        detail = services.debt_detail(
            self.conn, self.sb, self.debt("2026-09")["debt_id"])
        self.assertTrue(detail["writeoff_sources"])
        self.assertTrue(detail["return_sources"])


class IdempotencyTests(ServiceTestBase):
    def test_replay_returns_original_result(self):
        body = {"op_id": "op-f1", "partnership_id": "P-1",
                "student_id": "X-1", "amount_cents": 1000, "fee_id": "F-X"}
        first = self.call(services.register_fee, self.sa, body)
        again = self.call(services.register_fee, self.sa, dict(body))
        self.assertTrue(again["idempotent_replay"])
        self.assertEqual(again["fee_id"], first["fee_id"])
        self.assertEqual(again["status"], first["status"])
        self.assertEqual(
            self.conn.execute("SELECT COUNT(*) n FROM fees").fetchone()["n"],
            1)

    def test_same_op_id_different_content_rejected(self):
        self.call(services.register_fee, self.sa,
                  {"op_id": "op-f1", "partnership_id": "P-1",
                   "student_id": "X-1", "amount_cents": 1000})
        self.expect_error("op_id_reused", services.register_fee, self.sa,
                          {"op_id": "op-f1", "partnership_id": "P-1",
                           "student_id": "X-1", "amount_cents": 999})

    def test_missing_op_id_rejected(self):
        self.expect_error("missing_op_id", services.register_fee, self.sa,
                          {"partnership_id": "P-1", "student_id": "X-1",
                           "amount_cents": 1000})


class PermissionTests(ServiceTestBase):
    def test_non_party_rejected(self):
        # 预置一所真实存在但不是合作方的第三方学校
        self.conn.execute(
            "INSERT INTO schools (school_id, name, hmac_key, created_at) "
            "VALUES ('S-X','校外','x',?)", (security.now_iso(),))
        self.conn.commit()
        ghost = self.conn.execute(
            "SELECT * FROM schools WHERE school_id='S-X'").fetchone()
        self.expect_error("forbidden", services.register_fee, ghost,
                          {"op_id": "op-x", "partnership_id": "P-1",
                           "student_id": "X-1", "amount_cents": 100})

    def test_writeoff_requires_payee_school(self):
        self.fee(self.sa, "op-f1", "X-1", 1000)
        self.close(self.sa, "op-c1", "2026-09")
        self.remit(self.sa, "op-rm1", "RM-1", 1000)
        self.arrive(self.sb, "op-av1", "RM-1")
        # 付款校不能办理核销
        self.expect_error("forbidden", services.write_off, self.sa,
                          {"op_id": "op-wo", "partnership_id": "P-1",
                           "remittance_id": "RM-1", "amount_cents": 100})

    def test_bad_amount_rejected(self):
        for bad in (0, -5, 1.5, True, "100"):
            self.expect_error("bad_amount", services.register_fee, self.sa,
                              {"op_id": f"op-{bad!r}",
                               "partnership_id": "P-1",
                               "student_id": "X-1", "amount_cents": bad})


class ConcurrencyAndRestartTests(ServiceTestBase):
    def test_concurrent_close_serializes_and_keeps_one_order(self):
        self.fee(self.sa, "op-f1", "X-1", 100)
        errors, results = [], []

        def worker(school, op_id):
            conn = dbmod.connect(self.db_path)
            s = conn.execute("SELECT * FROM schools WHERE school_id=?",
                             (school["school_id"],)).fetchone()
            try:
                r = services.close_month(
                    conn, s, {"op_id": op_id, "partnership_id": "P-1",
                              "month": "2026-09"})
                conn.execute("COMMIT")
                results.append(r)
            except services.ServiceError as exc:
                conn.execute("ROLLBACK")
                errors.append(exc.code)
            finally:
                conn.close()

        t1 = threading.Thread(target=worker, args=(self.sa, "op-t1"))
        t2 = threading.Thread(target=worker, args=(self.sb, "op-t2"))
        t1.start(); t2.start(); t1.join(); t2.join()
        self.assertEqual(len(results), 1)
        self.assertIn("month_not_open", errors)
        # op_log 顺序连续无空洞
        seqs = [r["seq"] for r in self.conn.execute(
            "SELECT seq FROM op_log ORDER BY seq")]
        self.assertEqual(seqs, list(range(1, len(seqs) + 1)))

    def test_audit_trail_survives_restart_and_fifo_order_verifiable(self):
        self.fee(self.sa, "op-f1", "X-1", 1000)
        self.fee(self.sb, "op-f2", "X-2", 400)
        self.close(self.sa, "op-c1", "2026-09")  # A→B 600
        self.remit(self.sa, "op-rm1", "RM-1", 600)
        self.arrive(self.sb, "op-av1", "RM-1")
        self.writeoff(self.sb, "op-wo1", "RM-1", 600)
        # 模拟服务重启：换新连接，办理顺序仍可逐笔核对
        self.conn.close()
        self.conn = dbmod.connect(self.db_path)
        trail = services.audit_trail(self.conn, self.sa, "P-1")
        actions = [o["action"] for o in trail["ops"]]
        self.assertEqual(
            actions,
            ["CREATE_PARTNERSHIP", "REGISTER_FEE", "REGISTER_FEE",
             "CLOSE_MONTH", "SEND_REMITTANCE", "CONFIRM_ARRIVAL",
             "WRITE_OFF"])
        # 每个成功操作都能拿到原始请求与结果哈希
        for op in trail["ops"]:
            self.assertEqual(len(op["request_hash"]), 64)


if __name__ == "__main__":
    unittest.main()
