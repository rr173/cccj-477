"""业务服务：校际结算的全部领域规则、事务、幂等与权限都在这里。

写操作约定
----------
* 每个写请求体带全局唯一 ``op_id``（业务操作号）。成功结果连同请求哈希
  写入 ``op_log``：原样重放直接返回原结果；同号改内容拒绝（``op_id_reused``）。
* 每个写事务以 ``BEGIN IMMEDIATE`` 开始，配合 WAL/busy_timeout 串行化
  月结、核销与退汇的并发；失败抛 ``ServiceError``，整笔回滚，不留部分账目。
* ``op_log.seq`` 单调递增，给出一个完整的办理顺序，服务重启后仍可核对。
"""
from __future__ import annotations

import json
import sqlite3

from . import security, settle
from .security import canonical_json, now_iso, sha256_hex


class ServiceError(Exception):
    def __init__(self, status: int, code: str, message: str):
        super().__init__(message)
        self.status = status
        self.code = code
        self.payload = {"error": code, "message": message}


# ---------------------------------------------------------------------------
# 基础辅助
# ---------------------------------------------------------------------------

def _require(conn: sqlite3.Connection, sql: str, params=()):
    row = conn.execute(sql, params).fetchone()
    if row is None:
        raise ServiceError(404, "not_found", f"row not found: {sql}")
    return row


def _school(conn: sqlite3.Connection, school_id: str) -> sqlite3.Row:
    return _require(conn, "SELECT * FROM schools WHERE school_id=?", (school_id,))


def _amount(body: dict, field: str = "amount_cents") -> int:
    value = body.get(field)
    if isinstance(value, bool) or not isinstance(value, int) or value <= 0:
        raise ServiceError(422, "bad_amount",
                           f"{field} must be a positive integer (cents)")
    return value


def _partnership(conn: sqlite3.Connection, partnership_id: str) -> sqlite3.Row:
    return _require(conn,
                    "SELECT * FROM partnerships WHERE partnership_id=?",
                    (partnership_id,))


def _require_party(partnership: sqlite3.Row, school_id: str) -> None:
    if school_id not in (partnership["school_a"], partnership["school_b"]):
        raise ServiceError(403, "forbidden",
                           "school is not a party of this partnership")


def _other_school(partnership: sqlite3.Row, school_id: str) -> str:
    return (partnership["school_b"]
            if school_id == partnership["school_a"]
            else partnership["school_a"])


def _business_body(body: dict) -> dict:
    """剔除传输字段后的业务请求体（用于哈希与留档）。"""
    return {k: v for k, v in body.items()
            if not k.startswith(("_", "X-")) and k != "counter_signatures"}


def _begin_write(conn: sqlite3.Connection) -> None:
    # IMMEDIATE 立刻拿保留锁，把并发写事务排成确定的办理顺序，避免死锁。
    conn.execute("BEGIN IMMEDIATE")


def _op_idempotent(conn: sqlite3.Connection, body: dict, school: sqlite3.Row,
                   action: str, partnership_id: str | None):
    """返回 (op_id, request_hash, 重放结果|None)。

    新操作返回 ``(op_id, hash, None)``；原样重放返回存储的原结果；
    同号改内容抛 409。
    """
    op_id = body.get("op_id")
    if not isinstance(op_id, str) or not op_id:
        raise ServiceError(422, "missing_op_id",
                           "every write request needs a business op_id")
    request_hash = sha256_hex(canonical_json(_business_body(body)))
    prior = conn.execute("SELECT * FROM op_log WHERE op_id=?",
                         (op_id,)).fetchone()
    if prior is not None:
        if prior["request_hash"] != request_hash:
            raise ServiceError(
                409, "op_id_reused",
                f"op_id {op_id} already committed with different content")
        result = json.loads(prior["result_json"])
        result["idempotent_replay"] = True
        result["op_seq"] = prior["seq"]
        return op_id, request_hash, result
    return op_id, request_hash, None


def _op_commit(conn: sqlite3.Connection, op_id: str, request_hash: str,
               body: dict, school: sqlite3.Row, action: str,
               partnership_id: str | None, result: dict) -> dict:
    # op_id/op_seq 并入结果后再入库，保证原样重放返回与首次完全一致的字段。
    result["op_id"] = op_id
    conn.execute(
        """INSERT INTO op_log (op_id, partnership_id, school_id, action,
               request_hash, request_json, result_json, created_at)
           VALUES (?,?,?,?,?,?,?,?)""",
        (op_id, partnership_id, school["school_id"], action, request_hash,
         json.dumps(_business_body(body), ensure_ascii=False,
                    sort_keys=True),
         json.dumps(result, ensure_ascii=False, sort_keys=True), now_iso()),
    )
    row = conn.execute("SELECT seq FROM op_log WHERE op_id=?",
                       (op_id,)).fetchone()
    result["op_seq"] = row["seq"]
    return result


# ---------------------------------------------------------------------------
# 合作关系（双方会签建立，指定起始月份）
# ---------------------------------------------------------------------------

def create_partnership(conn: sqlite3.Connection, school: sqlite3.Row,
                       body: dict, raw_body: bytes) -> dict:
    _begin_write(conn)
    op_id, request_hash, replay = _op_idempotent(
        conn, body, school, "CREATE_PARTNERSHIP", None)
    if replay is not None:
        return replay

    pid = body["partnership_id"]
    sa, sb = body["school_a"], body["school_b"]
    start_month = body["start_month"]
    settle.validate_month(start_month)
    if sa >= sb:
        raise ServiceError(422, "bad_school_order",
                           "send school_a/school_b in ascending school_id order")
    school_a = _school(conn, sa)
    school_b = _school(conn, sb)
    if school["school_id"] not in (sa, sb):
        raise ServiceError(403, "forbidden",
                           "partnership can only be created by its two schools")
    if conn.execute(
        "SELECT 1 FROM partnerships WHERE school_a=? AND school_b=?",
        (sa, sb),
    ).fetchone():
        raise ServiceError(409, "partnership_exists",
                           f"partnership between {sa} and {sb} exists")

    # 双签：请求方签名覆盖最终信封，对方反签覆盖规范化合作文档。
    counters = body.get("counter_signatures", {})
    other_sid = sb if school["school_id"] == sa else sa
    canonical = canonical_json(_business_body(body))
    required = {
        school["school_id"]: body["_request_signature"],
        other_sid: counters.get(other_sid),
    }
    for sid, sig in required.items():
        if not sig:
            raise ServiceError(403, "missing_signature",
                               f"signature of {sid} required")
        signer = _school(conn, sid)
        if sid == school["school_id"]:
            ok = security.verify_signature(
                signer["hmac_key"], sig, "POST", "/partnerships", sid,
                body["X-Timestamp"], body["X-Nonce"], raw_body)
        else:
            ok = security.verify_signature(
                signer["hmac_key"], sig, "POST", "/partnerships", sid,
                body["X-Timestamp"], body["X-Nonce"], canonical)
        if not ok:
            raise ServiceError(403, "bad_signature",
                               f"signature of {sid} invalid")

    now = now_iso()
    conn.execute(
        """INSERT INTO partnerships (partnership_id, school_a, school_b,
               start_month, open_month, created_at)
           VALUES (?,?,?,?,?,?)""",
        (pid, sa, sb, start_month, start_month, now),
    )
    result = {"status": "partnership_created", "partnership_id": pid,
              "school_a": sa, "school_b": sb, "start_month": start_month,
              "open_month": start_month}
    return _op_commit(conn, op_id, request_hash, body, school,
                      "CREATE_PARTNERSHIP", pid, result)


# ---------------------------------------------------------------------------
# 代收费用登记 / 分次退款
# ---------------------------------------------------------------------------

def register_fee(conn: sqlite3.Connection, school: sqlite3.Row,
                 body: dict) -> dict:
    _begin_write(conn)
    partnership = _partnership(conn, body["partnership_id"])
    _require_party(partnership, school["school_id"])
    op_id, request_hash, replay = _op_idempotent(
        conn, body, school, "REGISTER_FEE", partnership["partnership_id"])
    if replay is not None:
        return replay

    amount = _amount(body)
    student_id = body.get("student_id")
    if not isinstance(student_id, str) or not student_id:
        raise ServiceError(422, "bad_student", "student_id is required")
    fee_id = body.get("fee_id") or security.new_id("FEE")
    if conn.execute("SELECT 1 FROM fees WHERE fee_id=?", (fee_id,)).fetchone():
        raise ServiceError(409, "fee_exists", f"fee_id {fee_id} exists")
    beneficiary = _other_school(partnership, school["school_id"])
    now = now_iso()
    month = partnership["open_month"]
    conn.execute(
        """INSERT INTO fees (fee_id, partnership_id, student_id,
               collector_school, beneficiary_school, amount_cents,
               refunded_cents, month, created_at)
           VALUES (?,?,?,?,?,?,0,?,?)""",
        (fee_id, partnership["partnership_id"], student_id,
         school["school_id"], beneficiary, amount, month, now),
    )
    result = {"status": "fee_registered", "fee_id": fee_id,
              "partnership_id": partnership["partnership_id"],
              "student_id": student_id,
              "collector_school": school["school_id"],
              "beneficiary_school": beneficiary, "amount_cents": amount,
              "refunded_cents": 0, "month": month}
    return _op_commit(conn, op_id, request_hash, body, school,
                      "REGISTER_FEE", partnership["partnership_id"], result)


def register_refund(conn: sqlite3.Connection, school: sqlite3.Row,
                    body: dict) -> dict:
    _begin_write(conn)
    partnership = _partnership(conn, body["partnership_id"])
    _require_party(partnership, school["school_id"])
    op_id, request_hash, replay = _op_idempotent(
        conn, body, school, "REGISTER_REFUND", partnership["partnership_id"])
    if replay is not None:
        return replay

    amount = _amount(body)
    fee = _require(conn, "SELECT * FROM fees WHERE fee_id=?",
                   (body["fee_id"],))
    if fee["partnership_id"] != partnership["partnership_id"]:
        raise ServiceError(404, "not_found", "fee belongs to another partnership")
    # 只有原收款学校能退自己代对方收的钱
    if fee["collector_school"] != school["school_id"]:
        raise ServiceError(403, "forbidden",
                           "only the original collecting school may refund")
    if fee["refunded_cents"] + amount > fee["amount_cents"]:
        raise ServiceError(
            422, "refund_exceeds_fee",
            f"cumulative refund {fee['refunded_cents'] + amount} > "
            f"fee {fee['amount_cents']}")
    now = now_iso()
    month = partnership["open_month"]  # 已结账费用的退款计入新月份
    refund_id = body.get("refund_id") or security.new_id("RFD")
    if conn.execute("SELECT 1 FROM fee_refunds WHERE refund_id=?",
                    (refund_id,)).fetchone():
        raise ServiceError(409, "refund_exists", f"refund_id {refund_id} exists")
    conn.execute(
        """INSERT INTO fee_refunds (refund_id, fee_id, partnership_id,
               school_id, amount_cents, month, created_at)
           VALUES (?,?,?,?,?,?,?)""",
        (refund_id, fee["fee_id"], partnership["partnership_id"],
         school["school_id"], amount, month, now),
    )
    conn.execute(
        "UPDATE fees SET refunded_cents=refunded_cents+? WHERE fee_id=?",
        (amount, fee["fee_id"]),
    )
    result = {"status": "refund_registered", "refund_id": refund_id,
              "fee_id": fee["fee_id"], "amount_cents": amount, "month": month,
              "fee_refunded_cents": fee["refunded_cents"] + amount,
              "fee_amount_cents": fee["amount_cents"]}
    return _op_commit(conn, op_id, request_hash, body, school,
                      "REGISTER_REFUND", partnership["partnership_id"], result)


# ---------------------------------------------------------------------------
# 月结
# ---------------------------------------------------------------------------

def close_month(conn: sqlite3.Connection, school: sqlite3.Row,
                body: dict) -> dict:
    _begin_write(conn)
    partnership = _partnership(conn, body["partnership_id"])
    _require_party(partnership, school["school_id"])
    op_id, request_hash, replay = _op_idempotent(
        conn, body, school, "CLOSE_MONTH", partnership["partnership_id"])
    if replay is not None:
        return replay

    month = body.get("month")
    settle.validate_month(month)
    if month != partnership["open_month"]:
        raise ServiceError(
            409, "month_not_open",
            f"only the open month {partnership['open_month']} can be closed "
            f"(got {month})")

    # 当月收退明细（费用按收款校、退款按退款校归属）
    fee_rows = conn.execute(
        "SELECT * FROM fees WHERE partnership_id=? AND month=? ORDER BY fee_id",
        (partnership["partnership_id"], month),
    ).fetchall()
    refund_rows = conn.execute(
        "SELECT * FROM fee_refunds WHERE partnership_id=? AND month=? "
        "ORDER BY refund_id",
        (partnership["partnership_id"], month),
    ).fetchall()

    def entries_for(school_id):
        entries = [
            {"kind": "FEE", "amount_cents": r["amount_cents"]}
            for r in fee_rows if r["collector_school"] == school_id
        ]
        entries += [
            {"kind": "REFUND", "amount_cents": r["amount_cents"]}
            for r in refund_rows if r["school_id"] == school_id
        ]
        return entries

    entries_a, entries_b = (
        entries_for(partnership["school_a"]),
        entries_for(partnership["school_b"]),
    )
    net_a = settle.school_net(entries_a)
    net_b = settle.school_net(entries_b)
    decision = settle.settle(net_a, net_b, partnership["school_a"],
                             partnership["school_b"])

    now = now_iso()
    seq = conn.execute(
        "SELECT COUNT(*) n FROM monthly_statements WHERE partnership_id=?",
        (partnership["partnership_id"],),
    ).fetchone()["n"] + 1
    statement_id = security.new_id("STM")
    conn.execute(
        """INSERT INTO monthly_statements (statement_id, partnership_id,
               month, seq, net_a_cents, net_b_cents, payer_school,
               payee_school, difference_cents, closed_at, op_id)
           VALUES (?,?,?,?,?,?,?,?,?,?,?)""",
        (statement_id, partnership["partnership_id"], month, seq, net_a,
         net_b, decision["payer_school"], decision["payee_school"],
         decision["difference_cents"], now, op_id),
    )
    for r in fee_rows:
        conn.execute(
            """INSERT INTO statement_entries (statement_id, kind, ref_id,
                   school_id, student_id, amount_cents, occurred_at)
               VALUES (?,?,?,?,?,?,?)""",
            (statement_id, "FEE", r["fee_id"], r["collector_school"],
             r["student_id"], r["amount_cents"], r["created_at"]),
        )
    for r in refund_rows:
        conn.execute(
            """INSERT INTO statement_entries (statement_id, kind, ref_id,
                   school_id, student_id, amount_cents, occurred_at)
               VALUES (?,?,?,?,?,?,?)""",
            (statement_id, "REFUND", r["refund_id"], r["school_id"],
             _require(conn, "SELECT student_id FROM fees WHERE fee_id=?",
                      (r["fee_id"],))["student_id"],
             r["amount_cents"], r["created_at"]),
        )

    debt = None
    if decision["difference_cents"] > 0:
        debt_id = security.new_id("DBT")
        conn.execute(
            """INSERT INTO debts (debt_id, partnership_id, month,
                   payer_school, payee_school, original_amount_cents,
                   remaining_cents, status, created_at, updated_at)
               VALUES (?,?,?,?,?,?,?, 'OPEN', ?, ?)""",
            (debt_id, partnership["partnership_id"], month,
             decision["payer_school"], decision["payee_school"],
             decision["difference_cents"], decision["difference_cents"],
             now, now),
        )
        debt = {"debt_id": debt_id, "month": month,
                "payer_school": decision["payer_school"],
                "payee_school": decision["payee_school"],
                "remaining_cents": decision["difference_cents"]}

    next_open = settle.next_month(month)
    conn.execute(
        "UPDATE partnerships SET open_month=? WHERE partnership_id=?",
        (next_open, partnership["partnership_id"]),
    )

    result = {
        "status": "month_closed", "statement_id": statement_id,
        "partnership_id": partnership["partnership_id"], "month": month,
        "seq": seq,
        "net": {partnership["school_a"]: net_a, partnership["school_b"]: net_b},
        "payer_school": decision["payer_school"],
        "payee_school": decision["payee_school"],
        "difference_cents": decision["difference_cents"],
        "debt": debt,
        "next_open_month": next_open,
        "entries": [dict(r) for r in conn.execute(
            "SELECT kind, ref_id, school_id, student_id, amount_cents, occurred_at "
            "FROM statement_entries WHERE statement_id=? ORDER BY entry_id",
            (statement_id,))],
    }
    return _op_commit(conn, op_id, request_hash, body, school,
                      "CLOSE_MONTH", partnership["partnership_id"], result)


# ---------------------------------------------------------------------------
# 汇款：登记（在途）→ 收款校确认全额到账 → 核销
# ---------------------------------------------------------------------------

def send_remittance(conn: sqlite3.Connection, school: sqlite3.Row,
                    body: dict) -> dict:
    _begin_write(conn)
    partnership = _partnership(conn, body["partnership_id"])
    _require_party(partnership, school["school_id"])
    op_id, request_hash, replay = _op_idempotent(
        conn, body, school, "SEND_REMITTANCE", partnership["partnership_id"])
    if replay is not None:
        return replay

    amount = _amount(body)
    remittance_id = body.get("remittance_id")
    if not isinstance(remittance_id, str) or not remittance_id:
        raise ServiceError(422, "bad_remittance_id",
                           "unique remittance_id is required")
    if conn.execute("SELECT 1 FROM remittances WHERE remittance_id=?",
                    (remittance_id,)).fetchone():
        raise ServiceError(409, "remittance_exists",
                           f"remittance_id {remittance_id} exists")
    payee = _other_school(partnership, school["school_id"])
    now = now_iso()
    conn.execute(
        """INSERT INTO remittances (remittance_id, partnership_id,
               payer_school, payee_school, amount_cents, applied_cents,
               reversed_cents, returned_cents, status, created_at, op_id)
           VALUES (?,?,?,?,?,0,0,0,'IN_TRANSIT',?,?)""",
        (remittance_id, partnership["partnership_id"], school["school_id"],
         payee, amount, now, op_id),
    )
    result = {"status": "remittance_registered",
              "remittance_id": remittance_id,
              "partnership_id": partnership["partnership_id"],
              "payer_school": school["school_id"], "payee_school": payee,
              "amount_cents": amount, "remittance_status": "IN_TRANSIT",
              "available_cents": 0}
    return _op_commit(conn, op_id, request_hash, body, school,
                      "SEND_REMITTANCE", partnership["partnership_id"], result)


def confirm_arrival(conn: sqlite3.Connection, school: sqlite3.Row,
                    body: dict) -> dict:
    _begin_write(conn)
    remittance = _require(conn, "SELECT * FROM remittances WHERE remittance_id=?",
                          (body["remittance_id"],))
    partnership = _partnership(conn, remittance["partnership_id"])
    _require_party(partnership, school["school_id"])
    op_id, request_hash, replay = _op_idempotent(
        conn, body, school, "CONFIRM_ARRIVAL", partnership["partnership_id"])
    if replay is not None:
        return replay

    # 只有收款校能核对银行记录、确认到账
    if remittance["payee_school"] != school["school_id"]:
        raise ServiceError(403, "forbidden",
                           "only the payee school confirms arrival")
    if remittance["status"] != "IN_TRANSIT":
        raise ServiceError(409, "already_arrived",
                           f"remittance {remittance['remittance_id']} already ARRIVED")
    now = now_iso()
    arrival_id = security.new_id("ARV")
    conn.execute(
        """INSERT INTO arrivals (arrival_id, remittance_id, amount_cents,
               confirmed_by, created_at, op_id)
           VALUES (?,?,?,?,?,?)""",
        (arrival_id, remittance["remittance_id"], remittance["amount_cents"],
         school["school_id"], now, op_id),
    )
    conn.execute(
        "UPDATE remittances SET status='ARRIVED' WHERE remittance_id=?",
        (remittance["remittance_id"],),
    )
    result = {"status": "arrival_confirmed", "arrival_id": arrival_id,
              "remittance_id": remittance["remittance_id"],
              "amount_cents": remittance["amount_cents"],
              "available_cents": remittance["amount_cents"]}
    return _op_commit(conn, op_id, request_hash, body, school,
                      "CONFIRM_ARRIVAL", partnership["partnership_id"], result)


def write_off(conn: sqlite3.Connection, school: sqlite3.Row,
              body: dict) -> dict:
    _begin_write(conn)
    remittance = _require(conn, "SELECT * FROM remittances WHERE remittance_id=?",
                          (body["remittance_id"],))
    partnership = _partnership(conn, remittance["partnership_id"])
    _require_party(partnership, school["school_id"])
    op_id, request_hash, replay = _op_idempotent(
        conn, body, school, "WRITE_OFF", partnership["partnership_id"])
    if replay is not None:
        return replay

    # 核销由收款校办理；且汇款必须已全额到账
    if remittance["payee_school"] != school["school_id"]:
        raise ServiceError(403, "forbidden",
                           "only the payee school applies write-offs")
    if remittance["status"] != "ARRIVED":
        raise ServiceError(409, "not_arrived",
                           "remittance must be ARRIVED before write-off")
    amount = _amount(body)
    available = settle.remittance_available(remittance)
    if amount > available:
        raise ServiceError(
            422, "amount_exceeds_available",
            f"write-off {amount} > available {available} on remittance "
            f"{remittance['remittance_id']}")

    # 同方向、仍有余额的欠款，FIFO 按最早欠款月
    debt_rows = conn.execute(
        """SELECT * FROM debts
           WHERE partnership_id=? AND payer_school=? AND payee_school=?
                 AND status='OPEN' AND remaining_cents>0
           ORDER BY month""",
        (partnership["partnership_id"], remittance["payer_school"],
         remittance["payee_school"]),
    ).fetchall()
    total_debt = sum(r["remaining_cents"] for r in debt_rows)
    if amount > total_debt:
        raise ServiceError(
            422, "amount_exceeds_debt",
            f"write-off {amount} > total same-direction open debt {total_debt}")
    allocations = settle.allocate_fifo(amount, [dict(r) for r in debt_rows])

    now = now_iso()
    writeoff_id = security.new_id("WOF")
    conn.execute(
        """INSERT INTO write_offs (writeoff_id, remittance_id,
               partnership_id, payer_school, payee_school, amount_cents,
               school_id, created_at, op_id)
           VALUES (?,?,?,?,?,?,?,?,?)""",
        (writeoff_id, remittance["remittance_id"],
         partnership["partnership_id"], remittance["payer_school"],
         remittance["payee_school"], amount, school["school_id"], now, op_id),
    )
    applied = []
    for alloc in allocations:
        cur = _require(conn, "SELECT * FROM debts WHERE debt_id=?",
                       (alloc["debt_id"],))
        new_remaining = cur["remaining_cents"] - alloc["amount_cents"]
        cur_app = conn.execute(
            """INSERT INTO writeoff_applications (writeoff_id, remittance_id,
                   debt_id, amount_cents, reversed_cents, created_at)
               VALUES (?,?,?,?,0,?)""",
            (writeoff_id, remittance["remittance_id"], alloc["debt_id"],
             alloc["amount_cents"], now),
        )
        application_id = cur_app.lastrowid
        conn.execute(
            """UPDATE debts SET remaining_cents=?, status=?, updated_at=?
               WHERE debt_id=?""",
            (new_remaining, settle.debt_status(new_remaining), now,
             alloc["debt_id"]),
        )
        applied.append({"application_id": application_id,
                        "debt_id": alloc["debt_id"], "month": alloc["month"],
                        "amount_cents": alloc["amount_cents"]})
    conn.execute(
        "UPDATE remittances SET applied_cents=applied_cents+? WHERE remittance_id=?",
        (amount, remittance["remittance_id"]),
    )
    updated = _require(conn, "SELECT * FROM remittances WHERE remittance_id=?",
                       (remittance["remittance_id"],))
    result = {"status": "written_off", "writeoff_id": writeoff_id,
              "remittance_id": remittance["remittance_id"],
              "amount_cents": amount,
              "applications": applied,
              "remittance_available_cents": settle.remittance_available(updated)}
    return _op_commit(conn, op_id, request_hash, body, school,
                      "WRITE_OFF", partnership["partnership_id"], result)


# ---------------------------------------------------------------------------
# 银行退汇：先扣未核销余额，再 LIFO 倒扣仍有效的抵扣明细
# ---------------------------------------------------------------------------

def bank_return(conn: sqlite3.Connection, school: sqlite3.Row,
                body: dict) -> dict:
    _begin_write(conn)
    remittance = _require(conn, "SELECT * FROM remittances WHERE remittance_id=?",
                          (body["remittance_id"],))
    partnership = _partnership(conn, remittance["partnership_id"])
    _require_party(partnership, school["school_id"])
    op_id, request_hash, replay = _op_idempotent(
        conn, body, school, "BANK_RETURN", partnership["partnership_id"])
    if replay is not None:
        return replay

    if remittance["payee_school"] != school["school_id"]:
        raise ServiceError(403, "forbidden",
                           "only the payee school registers bank returns")
    if remittance["status"] != "ARRIVED":
        raise ServiceError(409, "not_arrived",
                           "can only return an ARRIVED remittance")
    amount = _amount(body)
    arrived = remittance["amount_cents"]
    if remittance["returned_cents"] + amount > arrived:
        raise ServiceError(
            422, "return_exceeds_arrival",
            f"cumulative return {remittance['returned_cents'] + amount} > "
            f"arrived {arrived}")
    return_id = body.get("return_id")
    if not isinstance(return_id, str) or not return_id:
        raise ServiceError(422, "bad_return_id",
                           "unique return_id (bank serial) is required")
    if conn.execute("SELECT 1 FROM bank_returns WHERE return_id=?",
                    (return_id,)).fetchone():
        raise ServiceError(409, "return_exists", f"return_id {return_id} exists")

    app_rows = conn.execute(
        """SELECT wa.application_id, wa.writeoff_id, wa.remittance_id,
                  wa.debt_id, wa.amount_cents, wa.reversed_cents,
                  wa.created_at, d.month
           FROM writeoff_applications wa
           JOIN debts d ON d.debt_id = wa.debt_id
           WHERE wa.remittance_id=?
                 AND wa.amount_cents - wa.reversed_cents > 0
           ORDER BY wa.application_id""",
        (remittance["remittance_id"],),
    ).fetchall()
    plan = settle.plan_return(amount, dict(remittance),
                              [dict(r) for r in app_rows])

    now = now_iso()
    conn.execute(
        """INSERT INTO bank_returns (return_id, remittance_id,
               partnership_id, amount_cents, school_id, created_at, op_id)
           VALUES (?,?,?,?,?,?,?)""",
        (return_id, remittance["remittance_id"],
         partnership["partnership_id"], amount, school["school_id"], now, op_id),
    )
    reversals = []
    for rev in plan["reversals"]:
        app = _require(conn,
                       "SELECT * FROM writeoff_applications WHERE application_id=?",
                       (rev["application_id"],))
        conn.execute(
            "UPDATE writeoff_applications SET reversed_cents=reversed_cents+? "
            "WHERE application_id=?",
            (rev["amount_cents"], rev["application_id"]),
        )
        debt = _require(conn, "SELECT * FROM debts WHERE debt_id=?",
                        (rev["debt_id"],))
        new_remaining = debt["remaining_cents"] + rev["amount_cents"]
        conn.execute(
            "UPDATE debts SET remaining_cents=?, status='OPEN', updated_at=? "
            "WHERE debt_id=?",
            (new_remaining, now, rev["debt_id"]),
        )
        conn.execute(
            """INSERT INTO return_reversals (return_id, application_id,
                   debt_id, amount_cents, created_at)
               VALUES (?,?,?,?,?)""",
            (return_id, rev["application_id"], rev["debt_id"],
             rev["amount_cents"], now),
        )
        reversals.append({"application_id": rev["application_id"],
                          "debt_id": rev["debt_id"], "month": rev["month"],
                          "amount_cents": rev["amount_cents"],
                          "debt_remaining_cents": new_remaining})

    reversed_total = sum(r["amount_cents"] for r in reversals)
    conn.execute(
        """UPDATE remittances
           SET returned_cents=returned_cents+?,
               reversed_cents=reversed_cents+?
           WHERE remittance_id=?""",
        (amount, reversed_total, remittance["remittance_id"]),
    )
    updated = _require(conn, "SELECT * FROM remittances WHERE remittance_id=?",
                       (remittance["remittance_id"],))
    result = {
        "status": "bank_return_registered", "return_id": return_id,
        "remittance_id": remittance["remittance_id"],
        "amount_cents": amount,
        "from_available_cents": plan["from_available"],
        "reversals": reversals,
        "remittance_available_cents": settle.remittance_available(updated),
    }
    return _op_commit(conn, op_id, request_hash, body, school,
                      "BANK_RETURN", partnership["partnership_id"], result)


# ---------------------------------------------------------------------------
# 查询
# ---------------------------------------------------------------------------

def _visible_partnership(conn: sqlite3.Connection, school: sqlite3.Row,
                         partnership_id: str) -> sqlite3.Row:
    partnership = _partnership(conn, partnership_id)
    _require_party(partnership, school["school_id"])
    return partnership


def list_partnerships(conn: sqlite3.Connection,
                      school: sqlite3.Row) -> dict:
    rows = conn.execute(
        """SELECT * FROM partnerships
           WHERE school_a=? OR school_b=? ORDER BY partnership_id""",
        (school["school_id"], school["school_id"]),
    ).fetchall()
    return {"partnerships": [dict(r) for r in rows]}


def list_statements(conn: sqlite3.Connection, school: sqlite3.Row,
                    partnership_id: str) -> dict:
    partnership = _visible_partnership(conn, school, partnership_id)
    out = []
    for st in conn.execute(
        "SELECT * FROM monthly_statements WHERE partnership_id=? ORDER BY seq",
        (partnership_id,),
    ).fetchall():
        entries = [dict(r) for r in conn.execute(
            "SELECT kind, ref_id, school_id, student_id, amount_cents, occurred_at "
            "FROM statement_entries WHERE statement_id=? ORDER BY entry_id",
            (st["statement_id"],))]
        item = {k: st[k] for k in st.keys()}
        item["entries"] = entries
        out.append(item)
    return {"partnership_id": partnership_id,
            "open_month": partnership["open_month"], "statements": out}


def list_debts(conn: sqlite3.Connection, school: sqlite3.Row,
               partnership_id: str) -> dict:
    _visible_partnership(conn, school, partnership_id)
    rows = conn.execute(
        "SELECT * FROM debts WHERE partnership_id=? ORDER BY month",
        (partnership_id,),
    ).fetchall()
    return {"partnership_id": partnership_id, "debts": [dict(r) for r in rows]}


def list_in_transit(conn: sqlite3.Connection, school: sqlite3.Row,
                    partnership_id: str) -> dict:
    _visible_partnership(conn, school, partnership_id)
    rows = conn.execute(
        """SELECT * FROM remittances
           WHERE partnership_id=? AND status='IN_TRANSIT'
           ORDER BY created_at""",
        (partnership_id,),
    ).fetchall()
    return {"partnership_id": partnership_id,
            "in_transit": [dict(r) for r in rows]}


def remittance_balances(conn: sqlite3.Connection, school: sqlite3.Row,
                        partnership_id: str) -> dict:
    """每笔已到账汇款的可用余额（未用金额留在原汇款下）。"""
    _visible_partnership(conn, school, partnership_id)
    rows = conn.execute(
        "SELECT * FROM remittances WHERE partnership_id=? AND status='ARRIVED' "
        "ORDER BY created_at",
        (partnership_id,),
    ).fetchall()
    out = []
    for r in rows:
        item = {k: r[k] for k in r.keys()}
        item["available_cents"] = settle.remittance_available(r)
        out.append(item)
    return {"partnership_id": partnership_id, "remittances": out}


def remittance_detail(conn: sqlite3.Connection, school: sqlite3.Row,
                      remittance_id: str) -> dict:
    """单笔汇款的到账、每次核销/抵扣来源与每次退汇/倒扣来源。"""
    remittance = _require(conn, "SELECT * FROM remittances WHERE remittance_id=?",
                          (remittance_id,))
    _visible_partnership(conn, school, remittance["partnership_id"])
    item = {k: remittance[k] for k in remittance.keys()}
    item["available_cents"] = settle.remittance_available(remittance)
    item["arrival"] = None
    arv = conn.execute("SELECT * FROM arrivals WHERE remittance_id=?",
                       (remittance_id,)).fetchone()
    if arv is not None:
        item["arrival"] = dict(arv)
    item["write_offs"] = []
    for wof in conn.execute(
        "SELECT * FROM write_offs WHERE remittance_id=? ORDER BY created_at",
        (remittance_id,)).fetchall():
        w = {k: wof[k] for k in wof.keys()}
        w["applications"] = [dict(a) for a in conn.execute(
            "SELECT * FROM writeoff_applications WHERE writeoff_id=? "
            "ORDER BY application_id", (wof["writeoff_id"],))]
        item["write_offs"].append(w)
    item["bank_returns"] = []
    for ret in conn.execute(
        "SELECT * FROM bank_returns WHERE remittance_id=? ORDER BY created_at",
        (remittance_id,)).fetchall():
        r = {k: ret[k] for k in ret.keys()}
        r["reversals"] = [dict(x) for x in conn.execute(
            "SELECT * FROM return_reversals WHERE return_id=? ORDER BY reversal_id",
            (ret["return_id"],))]
        item["bank_returns"].append(r)
    return item


def debt_detail(conn: sqlite3.Connection, school: sqlite3.Row,
                debt_id: str) -> dict:
    """单月欠款的核销与退汇恢复来源。"""
    debt = _require(conn, "SELECT * FROM debts WHERE debt_id=?", (debt_id,))
    _visible_partnership(conn, school, debt["partnership_id"])
    item = {k: debt[k] for k in debt.keys()}
    item["writeoff_sources"] = [dict(r) for r in conn.execute(
        """SELECT wa.application_id, wa.writeoff_id, wa.remittance_id,
                  wa.amount_cents, wa.reversed_cents, wa.created_at,
                  wo.op_id
           FROM writeoff_applications wa
           JOIN write_offs wo ON wo.writeoff_id=wa.writeoff_id
           WHERE wa.debt_id=? ORDER BY wa.application_id""",
        (debt_id,))]
    item["return_sources"] = [dict(r) for r in conn.execute(
        """SELECT rr.reversal_id, rr.return_id, rr.application_id,
                  rr.amount_cents, rr.created_at, br.op_id
           FROM return_reversals rr
           JOIN bank_returns br ON br.return_id=rr.return_id
           WHERE rr.debt_id=? ORDER BY rr.reversal_id""",
        (debt_id,))]
    return item


def audit_trail(conn: sqlite3.Connection, school: sqlite3.Row,
                partnership_id: str | None = None) -> dict:
    """按全局办理顺序返回成功操作（重启后仍可逐笔核对）。

    带 ``partnership_id`` 时返回该合作对内的操作；否则返回本校参与的全部。
    """
    if partnership_id:
        _visible_partnership(conn, school, partnership_id)
        rows = conn.execute(
            "SELECT * FROM op_log WHERE partnership_id=? ORDER BY seq",
            (partnership_id,)).fetchall()
    else:
        rows = conn.execute(
            "SELECT * FROM op_log WHERE school_id=? ORDER BY seq",
            (school["school_id"],)).fetchall()
    return {"ops": [
        {"seq": r["seq"], "op_id": r["op_id"],
         "partnership_id": r["partnership_id"], "school_id": r["school_id"],
         "action": r["action"], "request_hash": r["request_hash"],
         "request": json.loads(r["request_json"]),
         "result": json.loads(r["result_json"]), "created_at": r["created_at"]}
        for r in rows]}
