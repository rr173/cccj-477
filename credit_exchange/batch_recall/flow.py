"""纯函数核心：在装包历史 + 有效盘点约束下求每个在库包召回件数的最小/最大可能值。

背景与建模
==========
一次「重装」把若干输入整包拆成若干输出整包，进出总件数相等，但库房只知道
件数、不知道每件具体来自哪个原批次。记 ``x_p`` 为包 ``p`` 中来自召回批次的
件数（非负整数变量），则对每个重装事件 ``e`` 有流量守恒：

    对事件 e 的每个输入包 i：x_i 全部流入 e；
    对事件 e 的每个输出包 o：x_o 全部由 e 流出；
    Σ_{i∈in(e)} x_i = Σ_{o∈out(e)} x_o。

原批次包（从未作为任何重装输出的包）若属于召回批次，则
``x_p = 件数``（常量）；不属于召回批次的原批次包 ``x_p = 0``，无需建变量。
有效盘点给变量加上下界（同时也是上界）：``x_p = 盘点值``。

于是每个在库包召回件数的可能范围，就是该变量在上述线性约束下的取值区间。
约束矩阵是「事件—包」二部图的节点-弧关联矩阵（网络矩阵，全幺模），右端与
容量都是整数，因此可行域若有整数解，线性流算法给出的就是整数极值，每个
端点都能在某一份与全部记录相容的装包历史中实现。

网络构造
========
* 每个重装事件是一个节点；超源 ``S``、超汇 ``T``。
* 召回批次的原批次包：``S -> birth(e_p)``，容量 = 件数（``e_p`` 为消费该包
  的重装事件）。
* 其余作为某事件输入的包：``birth(e_p) -> death(e_p')``，下界 0、上界件数；
  仍在库（没有 death 事件）则连到 ``T``。
* 重装输出包：``birth(e) -> death(e_p')``（在库则到 ``T``），下界 0、上界件数。
* 有效盘点把对应弧的下界与上界都钉成盘点值。

事件节点因「进入弧之和 = 离开弧之和」自动满足重装守恒。带下界可行环流用
标准的 demand 节点 + Dinic 最大流判定；目标弧的最小/最大流量各做一次
可行环流判定即可（见 :meth:`FlowNetwork.arc_min_max`）。

本模块无 IO、无 sqlite 依赖，输入是普通 dataclass，方便随机暴力枚举交叉验证。
"""
from __future__ import annotations

from collections import defaultdict, deque
from dataclasses import dataclass, field


# ---------------------------------------------------------------------------
# 领域输入模型（由 services 从 SQLite 行装配）
# ---------------------------------------------------------------------------

@dataclass(frozen=True)
class PackageInfo:
    """一个包在装包 DAG 里的静态信息。

    ``source_batch`` 仅对原批次包（从未作为重装输出）非空：登记时的原批次号。
    ``event_in`` / ``event_out`` 为重装事件 id：出生事件（输出包）或消费事件
    （输入包）。仍在库的包 ``event_out is None``。
    """

    package_id: str
    quantity: int
    source_batch: str | None = None
    event_in: str | None = None     # 该包作为输出的重装事件
    event_out: str | None = None    # 该包作为输入被拆开的重装事件
    inventory: int | None = None    # 当前有效盘点的召回件数（含 0），无则 None


@dataclass(frozen=True)
class RecallProblem:
    """一次召回范围求解的完整输入（同一型号的整棵装包历史）。"""

    recalled_batch: str
    packages: list[PackageInfo] = field(default_factory=list)


# ---------------------------------------------------------------------------
# Dinic 最大流（整数容量）
# ---------------------------------------------------------------------------

class _Edge:
    __slots__ = ("to", "rev", "cap", "lower")

    def __init__(self, to, rev, cap, lower=0):
        self.to = to
        self.rev = rev
        self.cap = cap          # 残余容量
        self.lower = lower      # 业务弧下界（仅正向边记录，便于回溯流量）


class _Dinic:
    def __init__(self, n: int):
        self.n = n
        self.g = [[] for _ in range(n)]

    def add_edge(self, u: int, v: int, cap: int, lower: int = 0) -> None:
        """加一条残余容量 cap、业务下界 lower 的弧（反向残余边容量 0）。"""
        forward = _Edge(v, len(self.g[v]), cap, lower)
        backward = _Edge(u, len(self.g[u]), 0)
        self.g[u].append(forward)
        self.g[v].append(backward)

    def max_flow(self, s: int, t: int) -> int:
        flow = 0
        n = self.n
        while True:
            level = [-1] * n
            level[s] = 0
            q = deque([s])
            while q:
                u = q.popleft()
                for e in self.g[u]:
                    if e.cap > 0 and level[e.to] < 0:
                        level[e.to] = level[u] + 1
                        q.append(e.to)
            if level[t] < 0:
                return flow
            it = [0] * n

            def dfs(u: int, pushed: int) -> int:
                if u == t:
                    return pushed
                while it[u] < len(self.g[u]):
                    e = self.g[u][it[u]]
                    if e.cap > 0 and level[e.to] == level[u] + 1:
                        d = dfs(e.to, min(pushed, e.cap))
                        if d > 0:
                            e.cap -= d
                            self.g[e.to][e.rev].cap += d
                            return d
                    it[u] += 1
                return 0

            while True:
                f = dfs(s, 1 << 62)
                if f == 0:
                    break
                flow += f
        return flow


# ---------------------------------------------------------------------------
# 带下界可行环流
# ---------------------------------------------------------------------------

class InfeasibleError(Exception):
    """当前盘点与装包历史无法同时成立（业务层映射为 inventory_infeasible）。"""


@dataclass
class ArcSpec:
    u: int
    v: int
    lower: int
    upper: int
    key: str           # 包号，便于回溯极值属于哪个包


class FlowNetwork:
    """按业务弧构造的网络，支持可行环流判定与单弧流量极值。

    节点编号：``0..n-2`` 为业务节点（事件 + S + T），``n-1`` 个起为附加
    源/汇。重复构造成本低：每次盘点变更后整网重建，状态不缓存。
    """

    def __init__(self, business_nodes: int):
        self.business_nodes = business_nodes
        # 附加超源 ss、超汇 tt 固定接在业务节点之后
        self.ss = business_nodes
        self.tt = business_nodes + 1
        self.total = business_nodes + 2
        self.specs: list[ArcSpec] = []

    def add_arc(self, u: int, v: int, lower: int, upper: int, key: str) -> None:
        if lower < 0 or upper < lower:
            raise InfeasibleError(f"empty capacity interval for {key}")
        self.specs.append(ArcSpec(u, v, lower, upper, key))

    # -- 内部：把 specs 落成一张 Dinic 图并返回 demand/边索引 --------------
    def _build(self):
        dinic = _Dinic(self.total)
        demand = [0] * self.total
        edge_index: list[tuple[int, int]] = []
        for spec in self.specs:
            # 残余容量 = upper - lower；流量 f = lower + 残余已用量
            dinic.add_edge(spec.u, spec.v, spec.upper - spec.lower,
                           lower=spec.lower)
            edge_index.append((spec.u, len(dinic.g[spec.u]) - 1))
            demand[spec.u] -= spec.lower
            demand[spec.v] += spec.lower
        # T -> S 的零下界回流弧，把 S->...->T 的问题变成环流
        if self.business_nodes >= 2:
            s_node, t_node = 0, 1  # 约定见 build_recall_network
            dinic.add_edge(t_node, s_node, 1 << 62, lower=0)
        total_demand = 0
        for node, d in enumerate(demand):
            if d > 0:
                dinic.add_edge(self.ss, node, d, lower=0)
                total_demand += d
            elif d < 0:
                dinic.add_edge(node, self.tt, -d, lower=0)
        return dinic, edge_index, total_demand

    def feasible(self, overrides: dict[int, tuple[int, int]] | None = None
                 ) -> bool:
        """``overrides`` 把某条 spec（按 specs 下标）的 (lower, upper) 钉死。"""
        saved = None
        if overrides:
            saved = {i: (self.specs[i].lower, self.specs[i].upper)
                     for i in overrides}
            for i, (lo, hi) in overrides.items():
                self.specs[i] = ArcSpec(
                    self.specs[i].u, self.specs[i].v, lo, hi,
                    self.specs[i].key)
        try:
            dinic, _idx, total_demand = self._build()
            if total_demand == 0:
                ok = True
            else:
                got = dinic.max_flow(self.ss, self.tt)
                ok = got == total_demand
            return ok
        finally:
            if saved:
                for i, (lo, hi) in saved.items():
                    self.specs[i] = ArcSpec(
                        self.specs[i].u, self.specs[i].v, lo, hi,
                        self.specs[i].key)

    def _witness_value(self, spec_index: int) -> int:
        """取一个可行环流，返回目标弧的实际流量（必为可行值）。"""
        return self.witness_flows()[self.specs[spec_index].key]

    def arc_flow_bounds(self, spec_index: int) -> tuple[int, int]:
        """返回某业务弧在可行域内可达到的 (最小流量, 最大流量)。

        可行流量集合是整数区间（网络矩阵全幺模）。先取一个可行环流得到
        可达基点，再向两侧二分，保证返回的极值本身可达。
        """
        spec = self.specs[spec_index]
        anchor = self._witness_value(spec_index)
        max_v = self._largest_feasible(spec_index, anchor, spec.upper)
        min_v = self._smallest_feasible(spec_index, spec.lower, anchor)
        return min_v, max_v

    def _largest_feasible(self, idx: int, anchor: int, hi: int) -> int:
        best = anchor
        left, right = anchor, hi
        while left <= right:
            mid = (left + right) // 2
            if self.feasible({idx: (mid, mid)}):
                best = mid
                left = mid + 1
            else:
                right = mid - 1
        return best

    def _smallest_feasible(self, idx: int, lo: int, anchor: int) -> int:
        best = anchor
        left, right = lo, anchor
        while left <= right:
            mid = (left + right) // 2
            if self.feasible({idx: (mid, mid)}):
                best = mid
                right = mid - 1
            else:
                left = mid + 1
        return best

    def witness_flows(self) -> dict[str, int]:
        """取任一可行环流，返回每条业务弧的实际流量（按 key=包号）。"""
        dinic, edge_index, total_demand = self._build()
        if total_demand:
            got = dinic.max_flow(self.ss, self.tt)
            if got != total_demand:
                raise InfeasibleError("no feasible circulation for witness")
        flows: dict[str, int] = {}
        for spec, (u, pos) in zip(self.specs, edge_index):
            edge = dinic.g[u][pos]
            used = (spec.upper - spec.lower) - edge.cap
            flows[spec.key] = spec.lower + used
        return flows


# ---------------------------------------------------------------------------
# 从 RecallProblem 装配网络并求解
# ---------------------------------------------------------------------------

def build_recall_network(problem: RecallProblem) -> tuple[FlowNetwork, dict[str, int]]:
    """把装包历史翻译成 :class:`FlowNetwork`。

    节点约定：``0 = S``（召回批次来源），``1 = T``（在库包汇），
    其余每个重装事件一个节点（``2 + 事件序号``）。

    返回 ``(network, arc_index_by_package)``：在库包号 -> specs 下标，
    供逐包求极值。注意：被拆开而退出库存的包也在索引里——它们的弧仍参与守恒，
    且业务侧可能在包退出后才更正/撤销当年的盘点，需要据此重判并返回其范围。
    非召回批次的原批次包召回件数恒为 0，不建弧（按 0 处理），故不在索引中。
    """
    events = sorted({
        ev for p in problem.packages
        for ev in (p.event_in, p.event_out) if ev is not None
    })
    event_node = {ev: 2 + i for i, ev in enumerate(events)}
    s_node, t_node = 0, 1
    net = FlowNetwork(2 + len(events))

    def node_of_in(event_id: str | None) -> int:
        return s_node if event_id is None else event_node[event_id]

    def node_of_out(event_id: str | None) -> int:
        return t_node if event_id is None else event_node[event_id]

    arc_index: dict[str, int] = {}
    for p in problem.packages:
        inv_lo = p.inventory if p.inventory is not None else 0
        if p.source_batch is not None and p.source_batch == problem.recalled_batch:
            # 召回批次原包：召回件数恒为整包件数。
            lower = upper = p.quantity
        elif p.source_batch is not None:
            # 非召回批次原包：召回件数恒为 0，不建弧（守恒里按 0 处理）。
            continue
        else:
            lower = inv_lo
            upper = p.inventory if p.inventory is not None else p.quantity
        if lower > upper:
            raise InfeasibleError(
                f"inventory {lower} exceeds package quantity {p.quantity} "
                f"for {p.package_id}")
        u = node_of_in(p.event_in)
        v = node_of_out(p.event_out)
        idx = len(net.specs)
        net.add_arc(u, v, lower, upper, p.package_id)
        arc_index[p.package_id] = idx   # 在库与已退出库存的包都可求范围
    return net, arc_index


def recall_ranges(problem: RecallProblem
                  ) -> tuple[dict[str, tuple[int, int]], bool]:
    """求每个有变量弧的包（在库或已退出库存）召回件数的 (最小, 最大) 可能值。

    返回 ``(ranges, feasible)``。``feasible=False`` 表示当前有效盘点与装包
    历史互相矛盾（业务层应拒绝这次盘点变更）；此时 ranges 为空。非召回批次
    原包召回件数恒 0，不出现在 ranges 中（调用方按缺省 0 处理）。
    """
    net, arc_index = build_recall_network(problem)
    if not net.feasible():
        return {}, False
    ranges: dict[str, tuple[int, int]] = {}
    for package_id, idx in arc_index.items():
        mn, mx = net.arc_flow_bounds(idx)
        ranges[package_id] = (mn, mx)
    return ranges, True


def check_feasible(problem: RecallProblem) -> bool:
    """仅判定一组盘点能否与装包历史同时成立（盘点补录/更正/撤销闸门）。"""
    net, _idx = build_recall_network(problem)
    return net.feasible()
