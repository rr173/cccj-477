"""flow 纯函数单测：手工用例 + 随机小世界对整数暴力枚举的交叉验证。

暴力参考实现枚举每个非固定包召回件数的全部整数取值，按重装守恒与盘点等式
过滤可行装包历史，再取每个在库包的最小/最大值；与网络流结果逐一比对。
"""
from __future__ import annotations

import itertools
import os
import random
import sys
import unittest

sys.path.insert(0, os.path.dirname(
    os.path.dirname(os.path.dirname(os.path.abspath(__file__)))))

from batch_recall import flow  # noqa: E402

RECALLED = "R"


def brute_force(problem: flow.RecallProblem):
    """返回 (feasible, {在库包号: (min,max)})，全整数枚举。"""
    fixed: dict[str, int] = {}
    variables: dict[str, tuple[int, int]] = {}
    for p in problem.packages:
        if p.source_batch is not None:
            fixed[p.package_id] = (p.quantity
                                   if p.source_batch == problem.recalled_batch
                                   else 0)
        else:
            lo = hi = p.inventory if p.inventory is not None else None
            if lo is None:
                variables[p.package_id] = (0, p.quantity)
            else:
                fixed[p.package_id] = lo  # 盘点钉死
    # 事件守恒约束
    events = {}
    for p in problem.packages:
        if p.event_out is not None:
            events.setdefault(p.event_out, {"in": [], "out": []})["in"].append(
                p.package_id)
        if p.event_in is not None:
            events.setdefault(p.event_in, {"in": [], "out": []})["out"].append(
                p.package_id)

    names = list(variables)
    domains = [range(variables[n][0], variables[n][1] + 1) for n in names]
    seen_min: dict[str, int] = {}
    seen_max: dict[str, int] = {}
    feasible = False
    for combo in itertools.product(*domains):
        assign = dict(fixed)
        assign.update(dict(zip(names, combo)))
        ok = True
        for ev, io in events.items():
            if sum(assign[i] for i in io["in"]) != \
                    sum(assign[o] for o in io["out"]):
                ok = False
                break
        if not ok:
            continue
        feasible = True
        for p in problem.packages:
            if p.event_out is not None:
                continue  # 只看在库包
            val = assign[p.package_id]
            if p.package_id not in seen_min:
                seen_min[p.package_id] = seen_max[p.package_id] = val
            else:
                seen_min[p.package_id] = min(seen_min[p.package_id], val)
                seen_max[p.package_id] = max(seen_max[p.package_id], val)
    ranges = {k: (seen_min[k], seen_max[k]) for k in seen_min}
    return feasible, ranges


def random_world(rng: random.Random):
    """随机生成一棵合法装包历史 + 随机盘点。"""
    packages = []
    active = []
    n_origin = rng.randint(2, 3)
    for i in range(n_origin):
        batch = RECALLED if i == 0 else rng.choice(["O1", "O2"])
        qty = rng.randint(1, 3)
        pid = f"o{i}"
        packages.append(flow.PackageInfo(pid, qty, source_batch=batch))
        active.append(pid)
    n_events = rng.randint(1, 3)
    for e in range(n_events):
        k = rng.randint(1, min(3, len(active)))
        inputs = rng.sample(active, k)
        total = sum(next(p.quantity for p in packages if p.package_id == pid)
                    for pid in inputs)
        n_out = rng.randint(1, min(3, total))
        # 随机正整数拆分，和为 total
        cuts = sorted(rng.sample(range(1, total), n_out - 1)) if n_out > 1 else []
        bounds = [0] + cuts + [total]
        out_qty = [bounds[j + 1] - bounds[j] for j in range(n_out)]
        ev = f"E{e}"
        for pid in inputs:
            idx = next(i for i, p in enumerate(packages)
                       if p.package_id == pid)
            packages[idx] = flow.PackageInfo(
                pid, packages[idx].quantity, packages[idx].source_batch,
                packages[idx].event_in, ev, packages[idx].inventory)
            active.remove(pid)
        for j, q in enumerate(out_qty):
            pid = f"{ev}-o{j}"
            packages.append(flow.PackageInfo(pid, q, event_in=ev))
            active.append(pid)
    # 随机盘点
    for p in packages:
        if p.source_batch is None and rng.random() < 0.4:
            val = rng.randint(0, p.quantity)
            idx = next(i for i, x in enumerate(packages)
                       if x.package_id == p.package_id)
            packages[idx] = flow.PackageInfo(
                p.package_id, p.quantity, p.source_batch, p.event_in,
                p.event_out, val)
    return flow.RecallProblem(RECALLED, packages)


class FlowCrossCheck(unittest.TestCase):
    def test_handwritten_ranges(self):
        pkgs = [
            flow.PackageInfo("p1", 10, source_batch="R", event_out="E1"),
            flow.PackageInfo("p2", 10, source_batch="O", event_out="E1"),
            flow.PackageInfo("q1", 8, event_in="E1"),
            flow.PackageInfo("q2", 12, event_in="E1"),
        ]
        ranges, ok = flow.recall_ranges(flow.RecallProblem("R", pkgs))
        self.assertTrue(ok)
        # 召回原包 p1 已退出库存但仍在结果中（恒为整包 10）；在库包 q1/q2 给区间。
        self.assertEqual(ranges, {
            "p1": (10, 10), "q1": (0, 8), "q2": (2, 10)})

    def test_inventory_pins_and_infeasible(self):
        pkgs = [
            flow.PackageInfo("p1", 10, source_batch="R", event_out="E1"),
            flow.PackageInfo("q1", 4, event_in="E1", inventory=4),
            flow.PackageInfo("q2", 6, event_in="E1"),
        ]
        ranges, ok = flow.recall_ranges(flow.RecallProblem("R", pkgs))
        self.assertTrue(ok)
        self.assertEqual(ranges["q1"], (4, 4))
        self.assertEqual(ranges["q2"], (6, 6))
        # 盘点总和超过召回总量 -> 不可行
        pkgs_bad = [
            flow.PackageInfo("p1", 10, source_batch="R", event_out="E1"),
            flow.PackageInfo("q1", 4, event_in="E1", inventory=4),
            flow.PackageInfo("q2", 6, event_in="E1", inventory=7),
        ]
        self.assertFalse(flow.check_feasible(flow.RecallProblem("R", pkgs_bad)))

    def test_endpoints_are_integers_and_achievable(self):
        # 多层网络：每个端点都必须能在某份相容历史中实现（witness 校验）
        rng = random.Random(7)
        for _ in range(50):
            problem = random_world(rng)
            ranges, ok = flow.recall_ranges(problem)
            if not ok:
                continue
            net, idx = flow.build_recall_network(problem)
            for pid, (mn, mx) in ranges.items():
                self.assertIsInstance(mn, int)
                self.assertIsInstance(mx, int)
                self.assertTrue(0 <= mn <= mx)
                for target in (mn, mx):
                    # 用钉值可行环流验证该端点确实可达（且为整数）
                    self.assertTrue(net.feasible({idx[pid]: (target, target)}),
                                    (pid, target, problem))

    def test_random_vs_bruteforce(self):
        rng = random.Random(20261207)
        trials = 800
        for t in range(trials):
            problem = random_world(rng)
            flow_ranges, flow_ok = flow.recall_ranges(problem)
            bf_ok, bf_ranges = brute_force(problem)
            self.assertEqual(flow_ok, bf_ok, f"feasibility mismatch trial {t}")
            if not bf_ok:
                continue
            # 暴力枚举覆盖所有在库包（含固定原包）；流结果对非召回原包可能不建弧
            for pid, bf in bf_ranges.items():
                if pid in flow_ranges:
                    self.assertEqual(flow_ranges[pid], bf,
                                     f"range mismatch {pid} trial {t}: {problem}")
                else:
                    # 未建弧的在库包只能是召回件数恒 0 的非召回原包
                    self.assertEqual(bf, (0, 0), (pid, problem))


if __name__ == "__main__":
    unittest.main(verbosity=2)
