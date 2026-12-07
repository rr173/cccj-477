"""时间区间与调班可行性的纯函数（无 IO，可独立复算与单测）。

业务不变量
----------
受理调班单、登记初始场次或修订人数上限时，必须保证：在**每张在途调班单
（PENDING/READY）各自生效或不生效的任意组合**下——

1. 每个场次的实际人数不超过当前人数上限（上限可为 0）；
2. 每个学生的不同课程场次时间不重叠（半开区间 ``[start, end)``，
   首尾相接 ``end == next_start`` 合法）。

容量为什么可以线性求最坏值
~~~~~~~~~~~~~~~~~~~~~~~~~~
每个调班动作是一条 ``Move``：把某学生在某门课的当前场次 ``from`` 换成
``to``。对场次 ``q``，一张单 O 的净人数增减为
``d_O(q) = 迁入条数(to=q) - 迁出条数(from=q)``。给定生效单子集 S，
``q`` 的人数恰为 ``base(q) + Σ_{O∈S} d_O(q)``，对所有子集取最大得到

    worst(q) = base(q) + Σ_O max(0, d_O(q))

即每张在途单只把它对该场次的**最坏净增量**计入；它可能腾出的位置
（负增量）绝不预先当成空位——这正是"不把另一张待办单可能腾出的位置
当成已经空出"。满员班互换的单对两场的净增量都是 0，因此只要基表
不超员就一定可受理，不需要任何空位。

撞课为什么按"单"枚举
~~~~~~~~~~~~~~~~~~~~
同一学生在同一门课至多有一个实际场次，且同一 (学生, 课程) 同时只可能
出现在一张在途单上；但一张单可能同时移动同一学生的多门课（整组原子），
所以组合维度是"单"而不是"行"。对每个相关学生枚举其涉及在途单的全部
子集（规模受其课程数约束），逐组合物化课表并做区间相交检查；找到任一
违规组合即拒绝本次办理。
"""
from __future__ import annotations

from dataclasses import dataclass
from datetime import datetime


@dataclass(frozen=True)
class Move:
    student_id: str
    course_code: str
    from_session_id: str
    to_session_id: str


@dataclass(frozen=True)
class SessionInfo:
    session_id: str
    start: datetime
    end: datetime
    capacity: int


def intervals_overlap(a_start: datetime, a_end: datetime,
                      b_start: datetime, b_end: datetime) -> bool:
    """半开区间相交判定；一端恰好相接（首尾相接）不算重叠。"""
    return a_start < b_end and b_start < a_end


def parse_instant(value: str, field: str = "time") -> datetime:
    """解析带时区的 ISO-8601 时间；拒绝朴素时间与非法值。"""
    if not isinstance(value, str) or not value.strip():
        raise ScheduleError(f"{field} must be a non-empty ISO-8601 string")
    text = value.strip()
    if text.endswith("Z"):
        text = text[:-1] + "+00:00"
    try:
        dt = datetime.fromisoformat(text)
    except ValueError as exc:
        raise ScheduleError(f"{field} is not a valid ISO-8601 time: {value!r}") from exc
    if dt.tzinfo is None:
        raise ScheduleError(f"{field} must include a timezone offset: {value!r}")
    return dt


class ScheduleError(ValueError):
    """输入时间/区间不合法（服务层映射为 422）。"""


def capacity_worst_counts(base_counts: dict[str, int],
                          orders: list[tuple[str, list[Move]]],
                          extra_order: list[Move] | None = None,
                          extra_enrollment: tuple[str, str, str] | None = None
                          ) -> dict[str, int]:
    """每个场次在所有在途单任意组合下的最坏人数（见模块文档公式）。"""
    worst = dict(base_counts)
    if extra_enrollment is not None:
        _student, _course, sid = extra_enrollment
        worst[sid] = worst.get(sid, 0) + 1

    all_orders = list(orders)
    if extra_order is not None:
        all_orders.append(("<new-order>", extra_order))

    for _oid, moves in all_orders:
        delta: dict[str, int] = {}
        for m in moves:
            delta[m.from_session_id] = delta.get(m.from_session_id, 0) - 1
            delta[m.to_session_id] = delta.get(m.to_session_id, 0) + 1
        for sid, d in delta.items():
            if d > 0:  # 只计最坏方向；负增量（可能腾出）不提前抵扣
                worst[sid] = worst.get(sid, 0) + d
    return worst


def _capacity_violations(sessions: dict[str, SessionInfo],
                         base_counts: dict[str, int],
                         orders: list[tuple[str, list[Move]]],
                         extra_order: list[Move] | None,
                         extra_enrollment: tuple[str, str, str] | None,
                         cap_override: dict[str, int] | None) -> list[dict]:
    worst = capacity_worst_counts(base_counts, orders, extra_order,
                                 extra_enrollment)
    out: list[dict] = []
    for sid, count in sorted(worst.items()):
        if cap_override is not None and sid in cap_override:
            cap = cap_override[sid]
        else:
            info = sessions.get(sid)
            cap = info.capacity if info is not None else 0
        if count > cap:
            out.append({
                "kind": "capacity",
                "session_id": sid,
                "worst_count": count,
                "capacity": cap,
            })
    return out


def _clash_violations(sessions: dict[str, SessionInfo],
                      base_assign: dict[str, dict[str, str]],
                      orders: list[tuple[str, list[Move]]],
                      extra_order: list[Move] | None,
                      extra_enrollment: tuple[str, str, str] | None,
                      limit: int = 20) -> list[dict]:
    # 每个学生的基线课表（课程 -> 场次），加上拟新增的恒在初始登记。
    assign0: dict[str, dict[str, str]] = {
        s: dict(courses) for s, courses in base_assign.items()
    }
    if extra_enrollment is not None:
        student, course, sid = extra_enrollment
        assign0.setdefault(student, {})[course] = sid

    # 学生 -> 该生涉及的 (单ID -> 该单中属于该生的动作)。
    per_student: dict[str, dict[str, list[Move]]] = {}
    all_orders = list(orders)
    if extra_order is not None:
        all_orders.append(("<new-order>", extra_order))
    for oid, moves in all_orders:
        for m in moves:
            per_student.setdefault(m.student_id, {}).setdefault(oid, []).append(m)

    out: list[dict] = []
    for student in sorted(set(assign0) | set(per_student)):
        order_map = per_student.get(student, {})
        oids = list(order_map.keys())
        base_courses = assign0.get(student, {})
        k = len(oids)
        for mask in range(1 << k):
            assign = dict(base_courses)
            combo: list[str] = []
            for i, oid in enumerate(oids):
                if mask & (1 << i):
                    combo.append(oid)
                    for m in order_map[oid]:
                        assign[m.course_code] = m.to_session_id
            intervals = []
            for course, sid in assign.items():
                info = sessions.get(sid)
                if info is None:
                    # 引用了不存在的场次属于数据完整性错误，交给上层处理。
                    raise ScheduleError(f"session {sid!r} missing from session map")
                intervals.append((info.start, info.end, course, sid))
            for i in range(len(intervals)):
                for j in range(i + 1, len(intervals)):
                    a = intervals[i]
                    b = intervals[j]
                    if intervals_overlap(a[0], a[1], b[0], b[1]):
                        out.append({
                            "kind": "clash",
                            "student_id": student,
                            "order_combo": combo,
                            "sessions": [
                                {"course_code": a[2], "session_id": a[3],
                                 "start_at": a[0].isoformat(), "end_at": a[1].isoformat()},
                                {"course_code": b[2], "session_id": b[3],
                                 "start_at": b[0].isoformat(), "end_at": b[1].isoformat()},
                            ],
                        })
                        if len(out) >= limit:
                            return out
    return out


def evaluate(sessions: dict[str, SessionInfo],
             base_assign: dict[str, dict[str, str]],
             orders: list[tuple[str, list[Move]]],
             *,
             extra_order: list[Move] | None = None,
             extra_enrollment: tuple[str, str, str] | None = None,
             cap_override: dict[str, int] | None = None,
             check_clashes: bool = True) -> list[dict]:
    """返回全部违规描述；空列表表示任意组合下都满足容量与不撞课。

    参数含义见模块文档。``base_assign`` 是当前实际名单（enrollments），
    ``orders`` 是当前全部在途单（不含拟操作的新单/已确认单）。
    """
    base_counts: dict[str, int] = {}
    for courses in base_assign.values():
        for sid in courses.values():
            base_counts[sid] = base_counts.get(sid, 0) + 1

    violations = _capacity_violations(
        sessions, base_counts, orders, extra_order,
        extra_enrollment, cap_override)
    if check_clashes:
        violations.extend(_clash_violations(
            sessions, base_assign, orders, extra_order, extra_enrollment))
    return violations


def concrete_violations(sessions: dict[str, SessionInfo],
                       assignment: dict[str, dict[str, str]],
                       cap_override: dict[str, int] | None = None) -> list[dict]:
    """检查一个具体物化课表（如整单确认后的名单）是否合规。"""
    return evaluate(sessions, assignment, [], cap_override=cap_override)


def brute_force_combo_violations(sessions: dict[str, SessionInfo],
                                  base_assign: dict[str, dict[str, str]],
                                  orders: list[tuple[str, list[Move]]]) -> list[dict]:
    """独立的全局 2^n 枚举参考实现，仅供单测交叉验证主算法。

    与 :func:`evaluate` 不同，这里按**全局单子集**物化整张课表后再检查，
    不使用容量线性最坏公式、也不按学生拆枚举。
    """
    violations: list[dict] = []
    n = len(orders)
    for mask in range(1 << n):
        assign = {s: dict(c) for s, c in base_assign.items()}
        for i, (oid, moves) in enumerate(orders):
            if mask & (1 << i):
                for m in moves:
                    assign.setdefault(m.student_id, {})[m.course_code] = m.to_session_id
        combo = [orders[i][0] for i in range(n) if mask & (1 << i)]
        counts: dict[str, int] = {}
        for courses in assign.values():
            for sid in courses.values():
                counts[sid] = counts.get(sid, 0) + 1
        for sid, count in counts.items():
            cap = sessions[sid].capacity
            if count > cap:
                violations.append({"kind": "capacity", "combo": combo,
                                   "session_id": sid, "worst_count": count,
                                   "capacity": cap})
        for student, courses in assign.items():
            iv = [(sessions[sid].start, sessions[sid].end, c, sid)
                  for c, sid in courses.items()]
            for i in range(len(iv)):
                for j in range(i + 1, len(iv)):
                    a, b = iv[i], iv[j]
                    if intervals_overlap(a[0], a[1], b[0], b[1]):
                        violations.append({"kind": "clash", "combo": combo,
                                           "student_id": student,
                                           "sessions": [a[3], b[3]]})
    return violations
