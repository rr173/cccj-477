"""settle 纯函数单测：净额、月结、FIFO 核销、LIFO 退汇倒扣。"""
import os
import sys
import unittest

sys.path.insert(0, os.path.dirname(
    os.path.dirname(os.path.dirname(os.path.abspath(__file__)))))

from school_settlement import settle  # noqa: E402


class MonthTests(unittest.TestCase):
    def test_next_month(self):
        self.assertEqual(settle.next_month("2026-09"), "2026-10")
        self.assertEqual(settle.next_month("2026-12"), "2027-01")

    def test_month_index_ordering(self):
        self.assertLess(settle.month_index("2026-09"),
                        settle.month_index("2026-10"))
        self.assertLess(settle.month_index("2026-12"),
                        settle.month_index("2027-01"))

    def test_validate_month(self):
        settle.validate_month("2026-01")
        for bad in ("2026-1", "2026-13", "26-01", "2026/01"):
            with self.assertRaises(ValueError):
                settle.validate_month(bad)


class NetAndSettleTests(unittest.TestCase):
    def test_school_net_fees_minus_refunds(self):
        entries = [
            {"kind": "FEE", "amount_cents": 1000},
            {"kind": "FEE", "amount_cents": 500},
            {"kind": "REFUND", "amount_cents": 300},
        ]
        self.assertEqual(settle.school_net(entries), 1200)

    def test_school_net_can_be_negative(self):
        entries = [{"kind": "REFUND", "amount_cents": 400},
                   {"kind": "FEE", "amount_cents": 100}]
        self.assertEqual(settle.school_net(entries), -300)

    def test_settle_higher_net_pays(self):
        d = settle.settle(1000, 600, "S-A", "S-B")
        self.assertEqual(d, {"payer_school": "S-A", "payee_school": "S-B",
                             "difference_cents": 400})
        d = settle.settle(600, 1000, "S-A", "S-B")
        self.assertEqual(d["payer_school"], "S-B")
        self.assertEqual(d["difference_cents"], 400)

    def test_settle_zero_difference_has_no_direction(self):
        d = settle.settle(500, 500, "S-A", "S-B")
        self.assertEqual(d, {"payer_school": None, "payee_school": None,
                             "difference_cents": 0})


class FifoTests(unittest.TestCase):
    def debts(self):
        return [
            {"debt_id": "d3", "month": "2026-11", "remaining_cents": 500},
            {"debt_id": "d1", "month": "2026-09", "remaining_cents": 300},
            {"debt_id": "d2", "month": "2026-10", "remaining_cents": 400},
        ]

    def test_allocates_earliest_first_and_crosses_months(self):
        out = settle.allocate_fifo(500, self.debts())
        self.assertEqual(
            [(a["debt_id"], a["amount_cents"]) for a in out],
            [("d1", 300), ("d2", 200)],
        )
        self.assertEqual(sum(a["amount_cents"] for a in out), 500)

    def test_partial_then_another_writeoff_continues(self):
        first = settle.allocate_fifo(200, self.debts())
        self.assertEqual(
            [(a["debt_id"], a["amount_cents"]) for a in first],
            [("d1", 200)],
        )
        # 模拟 d1 还剩 100
        debts = self.debts()
        debts[1]["remaining_cents"] = 100
        second = settle.allocate_fifo(600, debts)
        self.assertEqual(
            [(a["debt_id"], a["amount_cents"]) for a in second],
            [("d1", 100), ("d2", 400), ("d3", 100)],
        )

    def test_exact_total_clears_all(self):
        out = settle.allocate_fifo(1200, self.debts())
        self.assertEqual(sum(a["amount_cents"] for a in out), 1200)

    def test_more_than_debt_rejected(self):
        with self.assertRaises(ValueError):
            settle.allocate_fifo(1201, self.debts())

    def test_non_positive_rejected(self):
        with self.assertRaises(ValueError):
            settle.allocate_fifo(0, self.debts())


class ReturnPlanTests(unittest.TestCase):
    def rem(self, amount=1000, applied=0, reversed_=0, returned=0):
        return {"amount_cents": amount, "applied_cents": applied,
                "reversed_cents": reversed_, "returned_cents": returned}

    def apps(self, *rows):
        return [
            {"application_id": aid, "debt_id": f"d{aid}",
             "month": f"2026-0{9 + i}", "amount_cents": amt,
             "reversed_cents": rev}
            for i, (aid, amt, rev) in enumerate(rows)
        ]

    def test_absorbed_by_available_balance_first(self):
        # 到账 1000，已核销 600（可用 400），退 300 全由可用额吸收
        plan = settle.plan_return(300, self.rem(applied=600),
                                  self.apps((1, 300, 0), (2, 300, 0)))
        self.assertEqual(plan["from_available"], 300)
        self.assertEqual(plan["reversals"], [])

    def test_lifo_reversal_after_available_exhausted(self):
        # 到账 1000 全部核销：app1=300(9月) app2=300(10月) app3=400(11月)
        apps = self.apps((1, 300, 0), (2, 300, 0), (3, 400, 0))
        plan = settle.plan_return(700, self.rem(applied=1000), apps)
        self.assertEqual(plan["from_available"], 0)
        self.assertEqual(
            [(r["application_id"], r["amount_cents"])
             for r in plan["reversals"]],
            [(3, 400), (2, 300)],  # 逆序：最晚抵扣先倒扣
        )

    def test_mixed_available_then_lifo(self):
        # 可用 200，退 600：先吃 200 可用，再逆序倒扣 400
        apps = self.apps((1, 400, 0), (2, 400, 0))  # applied 800, 可用 200
        plan = settle.plan_return(600, self.rem(applied=800), apps)
        self.assertEqual(plan["from_available"], 200)
        self.assertEqual(
            [(r["application_id"], r["amount_cents"])
             for r in plan["reversals"]],
            [(2, 400)],
        )

    def test_partial_reversal_respects_already_reversed(self):
        # app2 已倒扣过 100，有效只剩 200
        apps = self.apps((1, 300, 0), (2, 300, 100))  # applied 600, reversed 100
        rem = self.rem(applied=600, reversed_=100)
        # 可用 = 1000 - 600 + 100 = 500；退 550：先吃 500，再倒扣 app2 有效 200 中的 50
        plan = settle.plan_return(550, rem, apps)
        self.assertEqual(plan["from_available"], 500)
        self.assertEqual(
            [(r["application_id"], r["amount_cents"])
             for r in plan["reversals"]],
            [(2, 50)],
        )

    def test_return_exceeding_effective_balance_rejected(self):
        apps = self.apps((1, 300, 0))
        rem = self.rem(applied=300)  # 有效 300，可用 700 → 总额度 1000
        with self.assertRaises(ValueError):
            settle.plan_return(1001, rem, apps)

    def test_available_formula(self):
        self.assertEqual(
            settle.remittance_available(self.rem(1000, 800, 200, 100)),
            300,
        )


if __name__ == "__main__":
    unittest.main()
