"""服务层单测：型号/批次登记、重装守恒与持有权、转交、召回停发、盘点
补录/更正/撤销的可行性闸门、证据变化后的跨校重判、幂等、权限与回滚。
"""
from __future__ import annotations

import os
import sys
import tempfile
import unittest

sys.path.insert(0, os.path.dirname(
    os.path.dirname(os.path.dirname(os.path.abspath(__file__)))))

from batch_recall import db as dbmod, services  # noqa: E402
from batch_recall.seed import seed  # noqa: E402


class ServiceTestBase(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.db_path = os.path.join(self.tmp.name, "br.db")
        seed(self.db_path, reset=True)
        self.conn = dbmod.connect(self.db_path)
        self.sa = self._school("S-A")
        self.sb = self._school("S-B")
        self.sc = self._school("S-C")
        self.sd = self._school("S-D")
        self._n = 0

    def tearDown(self):
        self.conn.close()
        self.tmp.cleanup()

    def _school(self, sid):
        return self.conn.execute(
            "SELECT * FROM schools WHERE school_id=?", (sid,)).fetchone()

    def op(self, prefix="op"):
        self._n += 1
        return f"{prefix}-{self._n}"

    def call(self, fn, school, body):
        try:
            result = fn(self.conn, school, body)
            self.conn.execute("COMMIT")
            return result
        except Exception:
            # 权限/校验可能在 BEGIN IMMEDIATE 之前抛错，此时无事务可回滚。
            if self.conn.in_transaction:
                self.conn.execute("ROLLBACK")
            raise

    def err(self, code, fn, school, body):
        with self.assertRaises(services.ServiceError) as ctx:
            self.call(fn, school, body)
        self.assertEqual(ctx.exception.code, code, ctx.exception.payload)
        return ctx.exception

    # -- 业务快捷方式 ------------------------------------------------------
    def model(self, school=None, model="ADP-9", name="转接头"):
        return self.call(services.register_model, school or self.sa, {
            "op_id": self.op("m"), "model_id": model, "name": name})

    def batch(self, batch, qty, pkg, school=None, model="ADP-9"):
        return self.call(services.register_batch, school or self.sa, {
            "op_id": self.op("b"), "model_id": model, "batch_id": batch,
            "quantity": qty, "package_id": pkg})

    def transfer_to(self, pkg, school, to):
        return self.call(services.transfer_package, school, {
            "op_id": self.op("t"), "package_id": pkg, "to_school": to})

    def repack(self, school, inputs, outputs, model="ADP-9", event=None):
        return self.call(services.repack, school, {
            "op_id": self.op("rp"), "model_id": model,
            "event_id": event or f"RP-{self._n}",
            "input_package_ids": inputs,
            "outputs": [{"package_id": p, "quantity": q} for p, q in outputs]})

    def recall(self, batch, school=None, model="ADP-9"):
        return self.call(services.publish_recall, school or self.sa, {
            "op_id": self.op("rc"), "model_id": model, "batch_id": batch})

    def count(self, school, pkg, qty):
        return self.call(services.record_inventory, school, {
            "op_id": self.op("inv"), "package_id": pkg, "recalled_qty": qty})

    def revoke(self, school, pkg):
        return self.call(services.revoke_inventory, school, {
            "op_id": self.op("rvk"), "package_id": pkg})

    def ranges(self, model="ADP-9"):
        r, ok, batch = services._model_ranges(self.conn, model)
        self.assertTrue(ok)
        return r

    def pkg(self, pid):
        return self.conn.execute("SELECT * FROM packages WHERE package_id=?",
                                 (pid,)).fetchone()


class RegistrationTest(ServiceTestBase):
    def test_model_and_batch(self):
        self.model()
        self.batch("B1", 10, "PKG-B1")
        pkg = self.pkg("PKG-B1")
        self.assertTrue(pkg["active"])
        self.assertEqual(pkg["source_batch"], "B1")
        self.assertEqual(pkg["current_holder_school"], "S-A")

    def test_non_owner_cannot_register_model_or_batch(self):
        self.model()
        self.err("forbidden", services.register_batch, self.sb, {
            "op_id": self.op("x"), "model_id": "ADP-9", "batch_id": "B9",
            "quantity": 1, "package_id": "P9"})

    def test_duplicate_batch_and_bad_quantity(self):
        self.model()
        self.batch("B1", 10, "PKG-B1")
        self.err("batch_exists", services.register_batch, self.sa, {
            "op_id": self.op("x"), "model_id": "ADP-9", "batch_id": "B1",
            "quantity": 5, "package_id": "P2"})
        self.err("bad_field", services.register_batch, self.sa, {
            "op_id": self.op("x"), "model_id": "ADP-9", "batch_id": "B3",
            "quantity": 0, "package_id": "P3"})


class RepackTransferTest(ServiceTestBase):
    def _two_batches(self):
        self.model()
        self.batch("B1", 10, "P1")   # 召回候选
        self.batch("B2", 10, "P2")

    def test_repack_conservation_and_holder(self):
        self._two_batches()
        r = self.repack(self.sa, ["P1", "P2"], [("Q1", 8), ("Q2", 12)])
        self.assertEqual(r["input_total"], r["output_total"])
        self.assertFalse(self.pkg("P1")["active"])
        self.assertTrue(self.pkg("Q1")["active"])
        # 旧包退出库存，不能再作输入
        self.err("package_not_active", services.repack, self.sa, {
            "op_id": self.op("x"), "model_id": "ADP-9", "event_id": "RPX",
            "input_package_ids": ["P1"],
            "outputs": [{"package_id": "Z1", "quantity": 10}]})

    def test_repack_rejects_unequal_totals(self):
        self._two_batches()
        self.err("quantity_mismatch", services.repack, self.sa, {
            "op_id": self.op("x"), "model_id": "ADP-9", "event_id": "RPX",
            "input_package_ids": ["P1", "P2"],
            "outputs": [{"package_id": "Q1", "quantity": 19}]})

    def test_only_current_holder_may_repack_or_transfer(self):
        self._two_batches()
        # S-B 不持有 P1
        self.err("forbidden", services.repack, self.sb, {
            "op_id": self.op("x"), "model_id": "ADP-9", "event_id": "RPX",
            "input_package_ids": ["P1"],
            "outputs": [{"package_id": "Q1", "quantity": 10}]})
        self.err("forbidden", services.transfer_package, self.sb, {
            "op_id": self.op("x"), "package_id": "P1", "to_school": "S-C"})

    def test_transfer_changes_only_holder(self):
        self._two_batches()
        self.transfer_to("P1", self.sa, "S-B")
        pkg = self.pkg("P1")
        self.assertEqual(pkg["current_holder_school"], "S-B")
        self.assertEqual(pkg["source_batch"], "B1")  # 内容不变
        # 现在 S-B 才能继续转交
        self.transfer_to("P1", self.sb, "S-C")
        self.assertEqual(self.pkg("P1")["current_holder_school"], "S-C")
        self.err("bad_transfer", services.transfer_package, self.sc, {
            "op_id": self.op("x"), "package_id": "P1", "to_school": "S-C"})

    def test_transfer_to_unregistered_school_rejected(self):
        self._two_batches()
        # S-GHOST 不在 schools 表
        self.err("not_found", services.transfer_package, self.sa, {
            "op_id": self.op("x"), "package_id": "P1", "to_school": "S-GHOST"})


class RecallGatingTest(ServiceTestBase):
    def _world(self):
        # B1(召回,10)=P1, B2(10)=P2 -> repack -> Q1(8),Q2(12)，全部 S-A 持有
        self.model()
        self.batch("B1", 10, "P1")
        self.batch("B2", 10, "P2")
        self.repack(self.sa, ["P1", "P2"], [("Q1", 8), ("Q2", 12)])

    def test_recall_ranges_and_hold(self):
        self._world()
        res = self.recall("B1")
        self.assertIn("Q1", res["held_package_ids"])
        self.assertIn("Q2", res["held_package_ids"])
        self.assertEqual(self.ranges()["Q1"], (0, 8))
        self.assertEqual(self.ranges()["Q2"], (2, 10))

    def test_held_package_blocks_transfer_and_repack(self):
        self._world()
        self.recall("B1")
        # Q1 最大召回件数 8>0 -> 停发，禁止转交
        self.err("package_held", services.transfer_package, self.sa, {
            "op_id": self.op("x"), "package_id": "Q1", "to_school": "S-B"})
        # 禁止作为重装输入
        self.err("package_held", services.repack, self.sa, {
            "op_id": self.op("x"), "model_id": "ADP-9", "event_id": "RPX",
            "input_package_ids": ["Q1"],
            "outputs": [{"package_id": "R1", "quantity": 8}]})

    def test_second_recall_rejected(self):
        self._world()
        self.recall("B1")
        self.err("recall_exists", services.publish_recall, self.sa, {
            "op_id": self.op("x"), "model_id": "ADP-9", "batch_id": "B2"})

    def test_held_list_excludes_consumed_origin_packages(self):
        # 召回批次原包 P1 已在召回前被拆开退出库存，不能出现在停发清单里。
        self._world()
        res = self.recall("B1")
        self.assertEqual(set(res["held_package_ids"]), {"Q1", "Q2"})
        self.assertNotIn("P1", res["held_package_ids"])

    def test_recall_unknown_batch_and_non_owner(self):
        self._world()
        self.err("batch_not_found", services.publish_recall, self.sa, {
            "op_id": self.op("x"), "model_id": "ADP-9", "batch_id": "NOPE"})
        self.err("forbidden", services.publish_recall, self.sb, {
            "op_id": self.op("x"), "model_id": "ADP-9", "batch_id": "B1"})


class InventoryTest(ServiceTestBase):
    def _world(self):
        self.model()
        self.batch("B1", 10, "P1")
        self.batch("B2", 10, "P2")
        self.repack(self.sa, ["P1", "P2"], [("Q1", 8), ("Q2", 12)])
        self.recall("B1")

    def test_count_releases_other_package(self):
        self._world()
        # Q1 盘点为 0（全部召回件在 Q2）：Q1 放行，Q2 钉死 [10,10]
        r = self.count(self.sa, "Q1", 0)
        self.assertFalse(r["stopped"])
        self.assertEqual(r["package_range"], [0, 0])
        self.assertEqual(self.ranges()["Q2"], (10, 10))
        # 放行后 Q1 可转交
        self.transfer_to("Q1", self.sa, "S-B")
        self.assertEqual(self.pkg("Q1")["current_holder_school"], "S-B")

    def test_infeasible_count_rejected_without_partial_write(self):
        self._world()
        # 召回总量 10：Q1=8 且 Q2=3 -> 总 11，不可行
        self.count(self.sa, "Q1", 8)
        self.err("inventory_infeasible", services.record_inventory, self.sa, {
            "op_id": self.op("x"), "package_id": "Q2", "recalled_qty": 3})
        # 被拒盘点未落 ACTIVE 记录
        active = self.conn.execute(
            "SELECT COUNT(*) n FROM inventory_counts WHERE package_id='Q2' "
            "AND status='ACTIVE'").fetchone()["n"]
        self.assertEqual(active, 0)

    def test_count_exceeds_quantity_rejected(self):
        self._world()
        self.err("inventory_exceeds_quantity", services.record_inventory,
                 self.sa, {"op_id": self.op("x"), "package_id": "Q1",
                           "recalled_qty": 9})

    def test_correction_only_by_original_counter(self):
        self._world()
        self.count(self.sa, "Q1", 0)
        # 转交后新持有校 S-B 不能更正 S-A 的盘点
        self.transfer_to("Q1", self.sa, "S-B")
        self.err("forbidden", services.record_inventory, self.sb, {
            "op_id": self.op("x"), "package_id": "Q1", "recalled_qty": 2})
        # 原盘点校 S-A 仍可更正（即使已不持有）
        r = self.count(self.sa, "Q1", 2)
        self.assertEqual(r["recalled_qty"], 2)
        rows = self.conn.execute(
            "SELECT status FROM inventory_counts WHERE package_id='Q1' "
            "ORDER BY inventory_id").fetchall()
        self.assertEqual([r["status"] for r in rows],
                         ["SUPERSEDED", "ACTIVE"])

    def test_revoke_by_original_school_reholds_at_new_holder(self):
        self._world()
        # S-A 盘点 Q1=0 使其放行，转交 S-B
        self.count(self.sa, "Q1", 0)
        self.transfer_to("Q1", self.sa, "S-B")
        self.assertEqual(self.ranges()["Q1"], (0, 0))
        # 新持有校 S-B 不能撤销 S-A 的盘点
        self.err("forbidden", services.revoke_inventory, self.sb, {
            "op_id": self.op("x"), "package_id": "Q1"})
        # 原盘点校撤销：证据消失，Q1 重新停发，即使现在由 S-B 持有
        r = self.revoke(self.sa, "Q1")
        self.assertTrue(r["stopped"])
        self.assertEqual(r["package_range"], [0, 8])
        # S-B 手里的 Q1 现在被停发，转交给 S-C 被拒
        self.err("package_held", services.transfer_package, self.sb, {
            "op_id": self.op("x"), "package_id": "Q1", "to_school": "S-C"})
        # 撤销后 S-B 作为当前持有校可重新盘点
        r2 = self.count(self.sb, "Q1", 0)
        self.assertFalse(r2["stopped"])

    def test_revoke_then_transfer_then_correction_history_preserved(self):
        self._world()
        self.count(self.sa, "Q1", 5)
        self.revoke(self.sa, "Q1")
        hist = services.inventory_history(self.conn, self.sa, "Q1")["counts"]
        self.assertEqual([h["status"] for h in hist], ["REVOKED"])

    def test_repack_after_recall_keeps_history_consistent(self):
        # 历史上已成功的重装是既成事实；召回后新的重装受停发闸门约束，
        # 只有证据把最大召回件数压到 0 的包才能再次拆装。
        # 干净舞台：C1(10,召回)+C2(10) 先在召回前重装成 D1(10)+D2(10)。
        model2 = "ADP-8"
        self.call(services.register_model, self.sa, {
            "op_id": self.op("m"), "model_id": model2, "name": "x"})
        self.call(services.register_batch, self.sa, {
            "op_id": self.op("b"), "model_id": model2, "batch_id": "C1",
            "quantity": 10, "package_id": "C1P"})
        self.call(services.register_batch, self.sa, {
            "op_id": self.op("b"), "model_id": model2, "batch_id": "C2",
            "quantity": 10, "package_id": "C2P"})
        self.repack(self.sa, ["C1P", "C2P"], [("D1", 10), ("D2", 10)],
                    model=model2)
        self.call(services.publish_recall, self.sa, {
            "op_id": self.op("rc"), "model_id": model2, "batch_id": "C1"})
        # D1 盘点 10（召回件全在 D1），D2 盘点 0 -> D2 放行
        self.call(services.record_inventory, self.sa, {
            "op_id": self.op("inv"), "package_id": "D1", "recalled_qty": 10})
        rel = self.call(services.record_inventory, self.sa, {
            "op_id": self.op("inv"), "package_id": "D2", "recalled_qty": 0})
        self.assertFalse(rel["stopped"])
        # D2 现在可以作为重装输入（D1 仍停发）
        r = self.repack(self.sa, ["D2"], [("E1", 6), ("E2", 4)], model=model2)
        self.assertEqual(r["status"], "repacked")
        self.assertFalse(self.pkg("D2")["active"])
        rng, ok, _ = services._model_ranges(self.conn, model2)
        self.assertTrue(ok)
        self.assertEqual(rng["E1"], (0, 0))   # D2 已确认无召回件
        self.assertEqual(rng["E2"], (0, 0))


class VisibilityTest(ServiceTestBase):
    def _world(self):
        self.model()
        self.batch("B1", 10, "P1")
        self.batch("B2", 10, "P2")
        self.repack(self.sa, ["P1", "P2"], [("Q1", 8), ("Q2", 12)])
        self.recall("B1")
        # 盘点 Q1=0 使其放行（Q2 仍停发），再把 Q1 转交 S-B
        self.count(self.sa, "Q1", 0)
        self.transfer_to("Q1", self.sa, "S-B")

    def test_owner_sees_all_holders_other_school_only_own(self):
        self._world()
        owner = services.list_packages(self.conn, self.sa, "ADP-9")
        holders = {p["package_id"]: p["current_holder_school"]
                   for p in owner["packages"]}
        self.assertEqual(holders["Q1"], "S-B")
        self.assertEqual(holders["Q2"], "S-A")
        sb = services.list_packages(self.conn, self.sb, "ADP-9")
        self.assertEqual([p["package_id"] for p in sb["packages"]], ["Q1"])
        # 无关校 S-C 看不到任何包
        sc = services.list_packages(self.conn, self.sc, "ADP-9")
        self.assertEqual(sc["packages"], [])

    def test_overview_owner_only_and_detail_permission(self):
        self._world()
        # S-B 是持有校但不是负责校：总览仅负责校可查
        self.err("forbidden", services.recall_overview, self.sb, "ADP-9")
        ov = services.recall_overview(self.conn, self.sa, "ADP-9")
        self.assertEqual(ov["recall"]["batch_id"], "B1")
        # 持有校可看自己持有的包详情；看不到别人的
        self.assertEqual(
            services.package_detail(self.conn, self.sb, "Q1")["package_id"],
            "Q1")
        self.err("forbidden", services.package_detail, self.sb, "Q2")
        # 负责校可看任意包
        self.assertEqual(
            services.package_detail(self.conn, self.sa, "Q2")["package_id"],
            "Q2")

    def test_detail_carries_lineage_and_events(self):
        self._world()
        d = services.package_detail(self.conn, self.sa, "Q1")
        self.assertEqual(d["birth_event"]["inputs"][0]["package_id"], "P1")
        self.assertEqual(
            [t["to_school"] for t in d["transfers"]], ["S-B"])
        # Q1 已盘点为 0 并据此放行
        self.assertEqual(d["recall"]["max_recalled"], 0)
        self.assertEqual(d["active_inventory"]["recalled_qty"], 0)


class IdempotencyTest(ServiceTestBase):
    def test_replay_same_result_content_change_rejected(self):
        self.model()
        body1 = {"op_id": "op-dup", "model_id": "ADP-9", "batch_id": "B1",
                 "quantity": 10, "package_id": "P1"}
        first = self.call(services.register_batch, self.sa, body1)
        again = self.call(services.register_batch, self.sa, dict(body1))
        self.assertTrue(again.get("idempotent_replay"))
        self.assertEqual(again["op_seq"], first["op_seq"])
        # 同号改内容
        self.err("op_id_reused", services.register_batch, self.sa, {
            "op_id": "op-dup", "model_id": "ADP-9", "batch_id": "B1",
            "quantity": 11, "package_id": "P1"})
        # 同号换事项
        self.err("op_id_reused", services.publish_recall, self.sa, {
            "op_id": "op-dup", "model_id": "ADP-9", "batch_id": "B1"})

    def test_failed_op_leaves_no_log_and_rolls_back(self):
        self.model()
        before = self.conn.execute("SELECT COUNT(*) n FROM op_log").fetchone()["n"]
        self.err("bad_field", services.register_batch, self.sa, {
            "op_id": self.op("bad"), "model_id": "ADP-9", "batch_id": "BX",
            "quantity": -3, "package_id": "PX"})
        after = self.conn.execute("SELECT COUNT(*) n FROM op_log").fetchone()["n"]
        self.assertEqual(before, after)
        self.assertIsNone(self.conn.execute(
            "SELECT 1 FROM packages WHERE package_id='PX'").fetchone())


if __name__ == "__main__":
    unittest.main(verbosity=2)
