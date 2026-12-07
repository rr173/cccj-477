"""纯函数结算逻辑：月份运算、净额、月结、FIFO 核销与 LIFO 退汇倒扣。

本模块不做任何 IO，输入都是普通 dict/list，输出确定，可独立复算核验，
与持久化层完全解耦（服务层负责把数据库行映射成这里的输入）。
"""
from __future__ import annotations

from typing import Any


# ---------------------------------------------------------------------------
# 月份（'YYYY-MM'）运算
# ---------------------------------------------------------------------------

def next_month(month: str) -> str:
    year, mon = (int(x) for x in month.split("-"))
    if mon == 12:
        return f"{year + 1}-01"
    return f"{year:04d}-{mon + 1:02d}"


def month_index(month: str) -> int:
    """单调递增的月份序号，便于按欠款月排序。"""
    year, mon = (int(x) for x in month.split("-"))
    return year * 12 + (mon - 1)


def validate_month(month: str) -> None:
    parts = month.split("-")
    if len(parts) != 2 or len(parts[0]) != 4 or len(parts[1]) != 2:
        raise ValueError(f"bad month format: {month!r} (want 'YYYY-MM')")
    year, mon = int(parts[0]), int(parts[1])
    if not (1 <= mon <= 12) or year < 1970:
        raise ValueError(f"bad month value: {month!r}")


# ---------------------------------------------------------------------------
# 月结
# ---------------------------------------------------------------------------

def school_net(entries: list[dict]) -> int:
    """某校当月代收净额 = 实收费用合计 - 实退退款合计。

    每项形如 ``{"kind": "FEE"|"REFUND", "amount_cents": int}``。
    退款多于当月新收时净额可以为负（已结账费用在本月退款）。
    """
    total = 0
    for e in entries:
        amount = int(e["amount_cents"])
        if e["kind"] == "FEE":
            total += amount
        elif e["kind"] == "REFUND":
            total -= amount
        else:  # pragma: no cover - 调用方保证
            raise ValueError(f"unknown entry kind: {e['kind']!r}")
    return total


def settle(net_a: int, net_b: int, school_a: str,
           school_b: str) -> dict:
    """两校代收净额高的一方付差额；相等为零差额单（无付款方向）。"""
    if net_a == net_b:
        return {"payer_school": None, "payee_school": None,
                "difference_cents": 0}
    if net_a > net_b:
        return {"payer_school": school_a, "payee_school": school_b,
                "difference_cents": net_a - net_b}
    return {"payer_school": school_b, "payee_school": school_a,
            "difference_cents": net_b - net_a}


# ---------------------------------------------------------------------------
# FIFO 核销：按最早欠款月依次抵扣，可跨月、分次
# ---------------------------------------------------------------------------

def allocate_fifo(amount_cents: int,
                  open_debts: list[dict]) -> list[dict]:
    """把 ``amount_cents`` 按欠款月从早到晚分配到各月欠款。

    ``open_debts`` 每项含 ``debt_id``、``month``、``remaining_cents``；
    调用方保证总额（sum remaining）>= amount。返回
    ``[{"debt_id", "month", "amount_cents"}]``，每项 > 0，合计 == amount。
    """
    if amount_cents <= 0:
        raise ValueError("write-off amount must be positive")
    ordered = sorted(open_debts, key=lambda d: month_index(d["month"]))
    budget = amount_cents
    allocations: list[dict] = []
    for debt in ordered:
        if budget == 0:
            break
        remaining = int(debt["remaining_cents"])
        if remaining <= 0:
            continue
        take = min(budget, remaining)
        allocations.append(
            {"debt_id": debt["debt_id"], "month": debt["month"],
             "amount_cents": take})
        budget -= take
    if budget != 0:
        raise ValueError(
            f"not enough open debt: {amount_cents} requested, "
            f"{amount_cents - budget} covered")
    return allocations


# ---------------------------------------------------------------------------
# LIFO 退汇倒扣：先扣未核销余额，再按实际抵扣先后次序的逆序倒扣
# ---------------------------------------------------------------------------

def plan_return(return_amount: int, remittance: dict,
                active_applications: list[dict]) -> dict:
    """规划一笔退汇怎样恢复账目。

    先扣这笔汇款「尚未核销」的可用钱；不够再按抵扣明细的**逆序**
    （application_id 大者先，即最后发生的抵扣先倒扣）恢复对应月份欠款。

    ``remittance`` 需含 ``amount_cents``、``applied_cents``、
    ``reversed_cents``、``returned_cents``；``active_applications`` 每项含
    ``application_id``、``debt_id``、``month``、``amount_cents``、
    ``reversed_cents``，只传这笔汇款仍有效（未被完全倒扣）的明细。

    返回 ``{"from_available": int, "reversals": [{application_id, debt_id,
    month, amount_cents}]}``。
    """
    if return_amount <= 0:
        raise ValueError("return amount must be positive")
    available = (
        int(remittance["amount_cents"])
        - int(remittance["applied_cents"])
        + int(remittance["reversed_cents"])
        - int(remittance["returned_cents"])
    )
    # 同一时刻可用额也等于 未核销 + 各明细有效余额；先由可用额吸收。
    from_available = min(return_amount, available)
    need = return_amount - from_available

    ordered = sorted(active_applications,
                     key=lambda a: int(a["application_id"]), reverse=True)
    reversals: list[dict] = []
    for app in ordered:
        if need == 0:
            break
        effective = int(app["amount_cents"]) - int(app["reversed_cents"])
        if effective <= 0:
            continue
        take = min(need, effective)
        reversals.append(
            {"application_id": int(app["application_id"]),
             "debt_id": app["debt_id"], "month": app["month"],
             "amount_cents": take})
        need -= take
    if need != 0:
        raise ValueError(
            f"return exceeds effective remittance balance by {need}")
    return {"from_available": from_available, "reversals": reversals}


def remittance_available(remittance: dict) -> int:
    """汇款当前可用余额 = 到账额 - 仍有效抵扣 - 已退汇。"""
    return (
        int(remittance["amount_cents"])
        - int(remittance["applied_cents"])
        + int(remittance["reversed_cents"])
        - int(remittance["returned_cents"])
    )


def debt_status(remaining_cents: int) -> str:
    return "CLEARED" if int(remaining_cents) == 0 else "OPEN"


def as_dict(obj: Any) -> Any:
    """把 sqlite3.Row / 嵌套结构转成普通 JSON 可序列化对象。"""
    if hasattr(obj, "keys"):
        return {k: obj[k] for k in obj.keys()}
    if isinstance(obj, (list, tuple)):
        return [as_dict(x) for x in obj]
    if isinstance(obj, dict):
        return {k: as_dict(v) for k, v in obj.items()}
    return obj
