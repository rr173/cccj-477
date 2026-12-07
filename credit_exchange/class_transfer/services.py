"""成组调班业务服务：领域规则、事务、幂等、权限与查询全部在这里。

写操作约定（与 school_settlement 一致）
--------------------------------------
* 每个写请求体带按学校签发的 ``op_id``；``op_log`` 以
  ``(school_id, op_id)`` 为幂等键。成功结果连同请求哈希/动作落表：
  原样重放返回原回执；同号改内容或换办理事项（action 不同）抛
  ``op_id_reused``。
* 每个写事务以 ``BEGIN IMMEDIATE`` 开始，SQLite 保留锁把并发办理排成
  一个完整的生效先后；失败抛 :class:`ServiceError`，整笔回滚，
  课表、审批任务与名额承诺都不会被部分修改。
* ``op_log.seq`` 全局单调，重启后仍可逐笔核对并继续办理。

可行性闸门
----------
见 :mod:`class_transfer.schedule`。受理新单 / 登记初始场次 / 修订上限时，
都用当前全部在途单（PENDING、READY）+ 本次拟变更做"任意组合"校验；
整单确认时再对具体物化结果做一次硬校验。
"""
from __future__ import annotations

import json
import sqlite3

from . import schedule, security
from .schedule import Move, SessionInfo, ScheduleError
from .security import canonical_json, now_iso, sha256_hex

ACTIVE_STATUSES = ("PENDING", "READY")


class ServiceError(Exception):
    def __init__(self, status: int, code: str, message: str,
                 details: dict | None = None):
        super().__init__(message)
        self.status = status
        self.code = code
        self.payload = {"error": code, "message": message}
        if details:
            self.payload["details"] = details


# ---------------------------------------------------------------------------
# 基础辅助
# ---------------------------------------------------------------------------

def _require(conn: sqlite3.Connection, sql: str, params=()):
    row = conn.execute(sql, params).fetchone()
    if row is None:
        raise ServiceError(404, "not_found", f"row not found: {sql}")
    return row


def _school(conn: sqlite3.Connection, school_id: str) -> sqlite3.Row:
    return _require(conn, "SELECT * FROM schools WHERE school_id=?",
                    (school_id,))


def _business_body(body: dict) -> dict:
    """剔除传输字段后的业务请求体（用于哈希与留档）。"""
    return {k: v for k, v in body.items()
            if not k.startswith(("_", "X-")) and k != "counter_signatures"}


def _begin_write(conn: sqlite3.Connection) -> None:
    conn.execute("BEGIN IMMEDIATE")


def _op_idempotent(conn: sqlite3.Connection, body: dict,
                   school: sqlite3.Row, action: str):
    """返回 ``(op_id, request_hash, replay_result|None)``。

    新操作返回三元组（replay 为 None）；同校同号原样重放返回存储的原结果；
    同号改内容或换 action 抛 409。
    """
    op_id = body.get("op_id")
    if not isinstance(op_id, str) or not op_id:
        raise ServiceError(422, "missing_op_id",
                           "every write request needs a school-scoped op_id")
    request_hash = sha256_hex(canonical_json(_business_body(body)))
    prior = conn.execute(
        "SELECT * FROM op_log WHERE school_id=? AND op_id=?",
        (school["school_id"], op_id),
    ).fetchone()
    if prior is not None:
        if prior["action"] != action:
            raise ServiceError(
                409, "op_id_reused",
                f"op_id {op_id} already used for action "
                f"{prior['action']!r}; cannot switch handling item",
                {"reason": "action_changed",
                 "prior_action": prior["action"], "action": action})
        if prior["request_hash"] != request_hash:
            raise ServiceError(
                409, "op_id_reused",
                f"op_id {op_id} was committed with different content",
                {"reason": "content_changed"})
        result = json.loads(prior["result_json"])
        result["idempotent_replay"] = True
        result["op_seq"] = prior["seq"]
        return op_id, request_hash, result
    return op_id, request_hash, None


def _op_commit(conn: sqlite3.Connection, op_id: str, request_hash: str,
               body: dict, school: sqlite3.Row, action: str,
               ref_id: str | None, result: dict) -> dict:
    result["op_id"] = op_id
    conn.execute(
        """INSERT INTO op_log (op_id, school_id, action, ref_id,
               request_hash, request_json, result_json, created_at)
           VALUES (?,?,?,?,?,?,?,?)""",
        (op_id, school["school_id"], action, ref_id, request_hash,
         json.dumps(_business_body(body), ensure_ascii=False, sort_keys=True),
         json.dumps(result, ensure_ascii=False, sort_keys=True), now_iso()),
    )
    seq = conn.execute(
        "SELECT seq FROM op_log WHERE school_id=? AND op_id=?",
        (school["school_id"], op_id),
    ).fetchone()["seq"]
    result["op_seq"] = seq
    return result


def _parse_time(value, field: str):
    try:
        return schedule.parse_instant(value, field)
    except ScheduleError as exc:
        raise ServiceError(422, "bad_time", str(exc)) from exc


def _nonneg_int(value, field: str) -> int:
    if isinstance(value, bool) or not isinstance(value, int) or value < 0:
        raise ServiceError(422, "bad_capacity",
                           f"{field} must be a non-negative integer (0 allowed)")
    return value


def _nonempty_str(value, field: str) -> str:
    if not isinstance(value, str) or not value.strip():
        raise ServiceError(422, "bad_field", f"{field} must be a non-empty string")
    return value.strip()


# ---------------------------------------------------------------------------
# 可行性上下文装载
# ---------------------------------------------------------------------------

def _session_map(conn: sqlite3.Connection) -> dict[str, SessionInfo]:
    out: dict[str, SessionInfo] = {}
    for r in conn.execute("SELECT * FROM lab_sessions").fetchall():
        out[r["session_id"]] = SessionInfo(
            r["session_id"],
            _parse_time(r["start_at"], "start_at"),
            _parse_time(r["end_at"], "end_at"),
            r["capacity"],
        )
    return out


def _base_assign(conn: sqlite3.Connection) -> dict[str, dict[str, str]]:
    assign: dict[str, dict[str, str]] = {}
    for r in conn.execute(
            "SELECT student_id, course_code, session_id FROM enrollments"):
        assign.setdefault(r["student_id"], {})[r["course_code"]] = r["session_id"]
    return assign


def _active_orders(conn: sqlite3.Connection,
                   exclude_order_id: str | None = None
                   ) -> list[tuple[str, list[Move]]]:
    orders: list[tuple[str, list[Move]]] = []
    rows = conn.execute(
        "SELECT order_id FROM transfer_orders WHERE status IN ('PENDING','READY')"
        " ORDER BY created_at, order_id").fetchall()
    for o in rows:
        oid = o["order_id"]
        if oid == exclude_order_id:
            continue
        moves = [
            Move(r["student_id"], r["course_code"],
                 r["from_session_id"], r["to_session_id"])
            for r in conn.execute(
                "SELECT student_id, course_code, from_session_id, to_session_id "
                "FROM order_lines WHERE order_id=? ORDER BY line_no", (oid,))
        ]
        orders.append((oid, moves))
    return orders


def _raise_if_violations(violations: list[dict], context: str) -> None:
    if not violations:
        return
    first = violations[0]
    if first["kind"] == "capacity":
        raise ServiceError(
            409, "capacity_forecast_exceeded",
            f"{context}: session {first['session_id']} worst-case occupancy "
            f"{first['worst_count']} exceeds capacity {first['capacity']} "
            "under some pending-order combination",
            {"violations": violations[:10]})
    raise ServiceError(
        409, "schedule_clash",
        f"{context}: student {first['student_id']} would have overlapping "
        "sessions under some pending-order combination",
        {"violations": violations[:10]})


def feasibility_report(conn: sqlite3.Connection) -> list[dict]:
    """当前库在全部在途单任意组合下的违规列表（测试/运维核对用）。"""
    return schedule.evaluate(_session_map(conn), _base_assign(conn),
                             _active_orders(conn))


# ---------------------------------------------------------------------------
# 场次登记 / 上限修订 / 初始名单
# ---------------------------------------------------------------------------

def register_session(conn: sqlite3.Connection, school: sqlite3.Row,
                     body: dict) -> dict:
    _begin_write(conn)
    op_id, request_hash, replay = _op_idempotent(
        conn, body, school, "REGISTER_SESSION")
    if replay is not None:
        return replay

    session_id = body.get("session_id") or security.new_id("SES")
    if not isinstance(session_id, str) or not session_id.strip():
        raise ServiceError(422, "bad_session_id", "session_id must be a string")
    session_id = session_id.strip()
    course_code = _nonempty_str(body.get("course_code"), "course_code")
    course_name = body.get("course_name") or ""
    if not isinstance(course_name, str):
        raise ServiceError(422, "bad_field", "course_name must be a string")
    start_dt = _parse_time(body.get("start_at"), "start_at")
    end_dt = _parse_time(body.get("end_at"), "end_at")
    if end_dt <= start_dt:
        raise ServiceError(422, "bad_time", "end_at must be later than start_at")
    capacity = _nonneg_int(body.get("capacity"), "capacity")

    if conn.execute("SELECT 1 FROM lab_sessions WHERE session_id=?",
                    (session_id,)).fetchone():
        raise ServiceError(409, "session_exists",
                           f"session_id {session_id} already registered")
    if conn.execute(
            "SELECT 1 FROM lab_sessions WHERE school_id=? AND course_code=? "
            "AND start_at=?",
            (school["school_id"], course_code, start_dt.isoformat())).fetchone():
        raise ServiceError(409, "session_time_exists",
                           "a session of this course already starts at that time")

    now = now_iso()
    conn.execute(
        """INSERT INTO lab_sessions (session_id, school_id, course_code,
               course_name, start_at, end_at, capacity, created_at, updated_at)
           VALUES (?,?,?,?,?,?,?,?,?)""",
        (session_id, school["school_id"], course_code, course_name.strip(),
         start_dt.isoformat(), end_dt.isoformat(), capacity, now, now),
    )
    session = _session_dict(conn, conn.execute(
        "SELECT * FROM lab_sessions WHERE session_id=?", (session_id,)).fetchone())
    result = {"status": "session_registered", "session": session}
    return _op_commit(conn, op_id, request_hash, body, school,
                      "REGISTER_SESSION", session_id, result)


def set_capacity(conn: sqlite3.Connection, school: sqlite3.Row,
                 body: dict) -> dict:
    _begin_write(conn)
    op_id, request_hash, replay = _op_idempotent(
        conn, body, school, "SET_CAPACITY")
    if replay is not None:
        return replay

    session_id = _nonempty_str(body.get("session_id"), "session_id")
    capacity = _nonneg_int(body.get("capacity"), "capacity")
    sess = conn.execute("SELECT * FROM lab_sessions WHERE session_id=?",
                        (session_id,)).fetchone()
    if sess is None:
        raise ServiceError(404, "session_not_found",
                           f"session {session_id} not found")
    if sess["school_id"] != school["school_id"]:
        raise ServiceError(403, "forbidden",
                           "only the school owning the session may revise it")

    # 上限修订也要过"任意在途组合"闸门：新上限必须兜得住最坏人数。
    violations = schedule.evaluate(
        _session_map(conn), _base_assign(conn), _active_orders(conn),
        cap_override={session_id: capacity}, check_clashes=False)
    _raise_if_violations(violations, "capacity revision")

    conn.execute("UPDATE lab_sessions SET capacity=?, updated_at=? "
                 "WHERE session_id=?", (capacity, now_iso(), session_id))
    row = conn.execute("SELECT * FROM lab_sessions WHERE session_id=?",
                       (session_id,)).fetchone()
    session = _session_dict(conn, row)
    result = {"status": "capacity_updated", "session": session}
    return _op_commit(conn, op_id, request_hash, body, school,
                      "SET_CAPACITY", session_id, result)


def register_enrollment(conn: sqlite3.Connection, school: sqlite3.Row,
                        body: dict) -> dict:
    """为接收校收到的交换生登记某门课的初始场次（实际名单）。"""
    _begin_write(conn)
    op_id, request_hash, replay = _op_idempotent(
        conn, body, school, "REGISTER_ENROLLMENT")
    if replay is not None:
        return replay

    student_id = _nonempty_str(body.get("student_id"), "student_id")
    session_id = _nonempty_str(body.get("session_id"), "session_id")

    student = conn.execute("SELECT * FROM students WHERE student_id=?",
                           (student_id,)).fetchone()
    if student is None:
        raise ServiceError(404, "student_not_found",
                           f"student {student_id} not found")
    if student["receiving_school"] != school["school_id"]:
        raise ServiceError(403, "forbidden",
                           "student is not an exchange student received by "
                           "the authenticated school")
    sess = conn.execute("SELECT * FROM lab_sessions WHERE session_id=?",
                        (session_id,)).fetchone()
    if sess is None:
        raise ServiceError(404, "session_not_found",
                           f"session {session_id} not found")
    if sess["school_id"] != school["school_id"]:
        raise ServiceError(403, "forbidden",
                           "session belongs to another receiving school")

    course_code = sess["course_code"]
    existing = conn.execute(
        "SELECT * FROM enrollments WHERE student_id=? AND course_code=?",
        (student_id, course_code)).fetchone()
    if existing is not None:
        raise ServiceError(
            409, "already_enrolled",
            f"student {student_id} already attends session "
            f"{existing['session_id']} of course {course_code}; "
            "use a transfer order to change sessions")

    # 新初始登记在所有待办组合中都成立（该 (学生,课程) 不可能有在途单：
    # 在途行动作必须从已有登记场次出发），但仍统一过全量闸门。
    violations = schedule.evaluate(
        _session_map(conn), _base_assign(conn), _active_orders(conn),
        extra_enrollment=(student_id, course_code, session_id))
    _raise_if_violations(violations, "initial enrollment")

    now = now_iso()
    conn.execute(
        """INSERT INTO enrollments (student_id, course_code, session_id,
               school_id, enrolled_at) VALUES (?,?,?,?,?)""",
        (student_id, course_code, session_id, school["school_id"], now),
    )
    result = {
        "status": "enrollment_registered",
        "enrollment": {
            "student_id": student_id,
            "course_code": course_code,
            "session_id": session_id,
            "school_id": school["school_id"],
            "enrolled_at": now,
        },
        "schedule": _student_schedule_rows(conn, student),
    }
    return _op_commit(conn, op_id, request_hash, body, school,
                      "REGISTER_ENROLLMENT", session_id, result)


# ---------------------------------------------------------------------------
# 调班单：受理 / 原校批准 / 驳回 / 接收校撤单 / 确认兑现
# ---------------------------------------------------------------------------

def _parse_lines(body: dict) -> list[dict]:
    raw = body.get("lines")
    if not isinstance(raw, list) or not raw:
        raise ServiceError(422, "bad_lines",
                           "transfer order needs a non-empty 'lines' list")
    if len(raw) > 500:
        raise ServiceError(422, "bad_lines", "too many lines (max 500)")
    lines = []
    for idx, item in enumerate(raw, start=1):
        if not isinstance(item, dict):
            raise ServiceError(422, "bad_lines", f"line {idx} must be an object")
        student_id = _nonempty_str(item.get("student_id"),
                                   f"lines[{idx}].student_id")
        from_sid = _nonempty_str(item.get("from_session_id"),
                                  f"lines[{idx}].from_session_id")
        to_sid = _nonempty_str(item.get("to_session_id"),
                               f"lines[{idx}].to_session_id")
        course_hint = item.get("course_code")
        if course_hint is not None:
            course_hint = _nonempty_str(course_hint, f"lines[{idx}].course_code")
        lines.append({
            "line_no": idx, "student_id": student_id,
            "from_session_id": from_sid, "to_session_id": to_sid,
            "course_code_hint": course_hint,
        })
    return lines


def create_order(conn: sqlite3.Connection, school: sqlite3.Row,
                 body: dict) -> dict:
    _begin_write(conn)
    op_id, request_hash, replay = _op_idempotent(
        conn, body, school, "CREATE_TRANSFER_ORDER")
    if replay is not None:
        return replay

    order_id = body.get("order_id") or security.new_id("TO")
    if not isinstance(order_id, str) or not order_id.strip():
        raise ServiceError(422, "bad_order_id", "order_id must be a string")
    order_id = order_id.strip()
    note = body.get("note") or ""
    if not isinstance(note, str):
        raise ServiceError(422, "bad_field", "note must be a string")
    if conn.execute("SELECT 1 FROM transfer_orders WHERE order_id=?",
                   (order_id,)).fetchone():
        raise ServiceError(409, "order_exists",
                           f"order {order_id} already exists")

    raw_lines = _parse_lines(body)
    moves: list[Move] = []
    prepared: list[dict] = []
    origin_schools: set[str] = set()
    resolved_seen: set[tuple[str, str]] = set()

    for ln in raw_lines:
        student = conn.execute("SELECT * FROM students WHERE student_id=?",
                               (ln["student_id"],)).fetchone()
        if student is None:
            raise ServiceError(404, "student_not_found",
                                f"student {ln['student_id']} not found")
        if student["receiving_school"] != school["school_id"]:
            raise ServiceError(403, "forbidden",
                               f"student {ln['student_id']} is not received by "
                               f"school {school['school_id']}")
        origin_schools.add(student["origin_school"])

        from_sess = conn.execute(
            "SELECT * FROM lab_sessions WHERE session_id=?",
            (ln["from_session_id"],)).fetchone()
        to_sess = conn.execute(
            "SELECT * FROM lab_sessions WHERE session_id=?",
            (ln["to_session_id"],)).fetchone()
        if from_sess is None:
            raise ServiceError(404, "session_not_found",
                               f"from session {ln['from_session_id']} not found")
        if to_sess is None:
            raise ServiceError(404, "session_not_found",
                               f"to session {ln['to_session_id']} not found")
        if from_sess["school_id"] != school["school_id"] or \
                to_sess["school_id"] != school["school_id"]:
            raise ServiceError(403, "forbidden",
                               "all sessions of an order must belong to the "
                               "proposing receiving school")
        if from_sess["course_code"] != to_sess["course_code"]:
            raise ServiceError(422, "course_mismatch",
                               "from and to sessions must be sessions of the "
                               "same course")
        course_code = from_sess["course_code"]
        if ln["course_code_hint"] is not None and \
                ln["course_code_hint"] != course_code:
            raise ServiceError(422, "course_mismatch",
                               f"line course_code {ln['course_code_hint']} "
                               f"does not match session course {course_code}")
        if from_sess["session_id"] == to_sess["session_id"]:
            raise ServiceError(422, "same_session",
                               "from and to session must differ")

        dup_key = (ln["student_id"], course_code)
        if dup_key in resolved_seen:
            raise ServiceError(422, "duplicate_line",
                               f"duplicate line for student {ln['student_id']} "
                               f"in course {course_code} within one order")
        resolved_seen.add(dup_key)

        enrollment = conn.execute(
            "SELECT * FROM enrollments WHERE student_id=? AND course_code=?",
            (ln["student_id"], course_code)).fetchone()
        if enrollment is None:
            raise ServiceError(409, "from_session_not_current",
                               f"student {ln['student_id']} has no enrollment "
                               f"in course {course_code}")
        if enrollment["session_id"] != from_sess["session_id"]:
            raise ServiceError(409, "from_session_not_current",
                               f"the current session of student "
                               f"{ln['student_id']} in {course_code} is "
                               f"{enrollment['session_id']}, not "
                               f"{from_sess['session_id']}")

        # 同一学生同一门课同时只能出现在一张在途单上。
        blocker = conn.execute(
            """SELECT o.order_id FROM order_lines l
               JOIN transfer_orders o ON o.order_id = l.order_id
               WHERE l.student_id=? AND l.course_code=?
                 AND o.status IN ('PENDING','READY')
               LIMIT 1""",
            (ln["student_id"], course_code)).fetchone()
        if blocker is not None:
            raise ServiceError(409, "student_course_pending",
                               f"student {ln['student_id']} / course {course_code} "
                               f"already appears in active order "
                               f"{blocker['order_id']}")

        moves.append(Move(ln["student_id"], course_code,
                          from_sess["session_id"], to_sess["session_id"]))
        prepared.append({**ln, "course_code": course_code})

    # 核心闸门：把本单当作一张可生效单，与全部在途单一起做任意组合校验。
    violations = schedule.evaluate(
        _session_map(conn), _base_assign(conn), _active_orders(conn),
        extra_order=moves)
    _raise_if_violations(violations, "order acceptance")

    now = now_iso()
    conn.execute(
        """INSERT INTO transfer_orders (order_id, receiving_school, status, note,
               created_op, created_at, updated_at)
           VALUES (?,?, 'PENDING', ?, ?, ?, ?)""",
        (order_id, school["school_id"], note, op_id, now, now),
    )
    for p in prepared:
        conn.execute(
            """INSERT INTO order_lines (line_no, order_id, student_id,
                   course_code, from_session_id, to_session_id)
               VALUES (?,?,?,?,?,?)""",
            (p["line_no"], order_id, p["student_id"], p["course_code"],
             p["from_session_id"], p["to_session_id"]),
        )
    for origin in sorted(origin_schools):
        conn.execute(
            """INSERT INTO order_approvals (order_id, school_id, state)
               VALUES (?,?, 'PENDING')""",
            (order_id, origin),
        )

    order_row = conn.execute("SELECT * FROM transfer_orders WHERE order_id=?",
                             (order_id,)).fetchone()
    result = _order_dict(conn, order_row)
    return _op_commit(conn, op_id, request_hash, body, school,
                      "CREATE_TRANSFER_ORDER", order_id, result)


def _load_active_order(conn: sqlite3.Connection, order_id: str,
                       school: sqlite3.Row, *, require_receiver: bool = False
                       ) -> sqlite3.Row:
    order = conn.execute("SELECT * FROM transfer_orders WHERE order_id=?",
                         (order_id,)).fetchone()
    if order is None:
        raise ServiceError(404, "order_not_found",
                           f"order {order_id} not found")
    if require_receiver:
        if order["receiving_school"] != school["school_id"]:
            raise ServiceError(403, "forbidden",
                               "only the receiving school that proposed the "
                               "order may perform this action")
        return order
    if order["receiving_school"] == school["school_id"]:
        return order
    task = conn.execute(
        "SELECT 1 FROM order_approvals WHERE order_id=? AND school_id=?",
        (order_id, school["school_id"])).fetchone()
    if task is None:
        raise ServiceError(403, "forbidden",
                           "school is not an involved origin school of this order")
    return order


def approve_order(conn: sqlite3.Connection, school: sqlite3.Row,
                  body: dict) -> dict:
    _begin_write(conn)
    op_id, request_hash, replay = _op_idempotent(
        conn, body, school, "APPROVE_ORDER")
    if replay is not None:
        return replay

    order_id = _nonempty_str(body.get("order_id"), "order_id")
    order = conn.execute("SELECT * FROM transfer_orders WHERE order_id=?",
                         (order_id,)).fetchone()
    if order is None:
        raise ServiceError(404, "order_not_found",
                           f"order {order_id} not found")
    if order["status"] not in ACTIVE_STATUSES:
        raise ServiceError(409, "order_not_active",
                           f"order is {order['status']}, approval closed")
    task = conn.execute(
        "SELECT * FROM order_approvals WHERE order_id=? AND school_id=?",
        (order_id, school["school_id"])).fetchone()
    if task is None:
        raise ServiceError(403, "not_involved_origin",
                           "only an involved origin school may approve")
    if task["state"] == "APPROVED":
        raise ServiceError(409, "already_approved",
                           f"school {school['school_id']} already approved order "
                           f"{order_id}")
    if task["state"] == "REJECTED":
        raise ServiceError(409, "order_not_active",
                           "this school already rejected the order")

    conn.execute(
        "UPDATE order_approvals SET state='APPROVED', acted_at=?, op_id=? "
        "WHERE order_id=? AND school_id=?",
        (now_iso(), op_id, order_id, school["school_id"]))

    pending = conn.execute(
        "SELECT COUNT(*) n FROM order_approvals WHERE order_id=? AND state='PENDING'",
        (order_id,)).fetchone()["n"]
    new_status = "READY" if pending == 0 else "PENDING"
    conn.execute("UPDATE transfer_orders SET status=?, updated_at=? WHERE order_id=?",
                (new_status, now_iso(), order_id))

    row = conn.execute("SELECT * FROM transfer_orders WHERE order_id=?",
                       (order_id,)).fetchone()
    result = _order_dict(conn, row)
    return _op_commit(conn, op_id, request_hash, body, school,
                      "APPROVE_ORDER", order_id, result)


def reject_order(conn: sqlite3.Connection, school: sqlite3.Row,
                 body: dict) -> dict:
    _begin_write(conn)
    op_id, request_hash, replay = _op_idempotent(
        conn, body, school, "REJECT_ORDER")
    if replay is not None:
        return replay

    order_id = _nonempty_str(body.get("order_id"), "order_id")
    reason = body.get("reason") or ""
    if not isinstance(reason, str):
        raise ServiceError(422, "bad_field", "reason must be a string")
    order = conn.execute("SELECT * FROM transfer_orders WHERE order_id=?",
                         (order_id,)).fetchone()
    if order is None:
        raise ServiceError(404, "order_not_found",
                           f"order {order_id} not found")
    if order["status"] not in ACTIVE_STATUSES:
        raise ServiceError(409, "order_not_active",
                           f"order is {order['status']}, rejection closed")
    task = conn.execute(
        "SELECT 1 FROM order_approvals WHERE order_id=? AND school_id=?",
        (order_id, school["school_id"])).fetchone()
    if task is None:
        raise ServiceError(403, "not_involved_origin",
                           "only an involved origin school may reject")

    now = now_iso()
    conn.execute(
        "UPDATE order_approvals SET state='REJECTED', acted_at=?, op_id=?, note=? "
        "WHERE order_id=? AND school_id=?",
        (now, op_id, reason.strip(), order_id, school["school_id"]))
    # 整单失效：状态终态；其余审批任务保留历史，不再推进。
    conn.execute(
        """UPDATE transfer_orders SET status='REJECTED', updated_at=?,
               rejected_at=?, rejected_by=?, reject_reason=?
           WHERE order_id=?""",
        (now, now, school["school_id"], reason.strip(), order_id),
    )
    row = conn.execute("SELECT * FROM transfer_orders WHERE order_id=?",
                       (order_id,)).fetchone()
    result = _order_dict(conn, row)
    return _op_commit(conn, op_id, request_hash, body, school,
                      "REJECT_ORDER", order_id, result)


def withdraw_order(conn: sqlite3.Connection, school: sqlite3.Row,
                   body: dict) -> dict:
    _begin_write(conn)
    op_id, request_hash, replay = _op_idempotent(
        conn, body, school, "WITHDRAW_ORDER")
    if replay is not None:
        return replay

    order_id = _nonempty_str(body.get("order_id"), "order_id")
    reason = body.get("reason") or ""
    if not isinstance(reason, str):
        raise ServiceError(422, "bad_field", "reason must be a string")
    order = _load_active_order(conn, order_id, school, require_receiver=True)
    if order["status"] not in ACTIVE_STATUSES:
        raise ServiceError(409, "order_not_active",
                           f"order is {order['status']}, withdrawal closed")

    now = now_iso()
    conn.execute(
        """UPDATE transfer_orders SET status='WITHDRAWN', updated_at=?,
               withdrawn_at=?, withdraw_reason=? WHERE order_id=?""",
        (now, now, reason.strip(), order_id),
    )
    row = conn.execute("SELECT * FROM transfer_orders WHERE order_id=?",
                       (order_id,)).fetchone()
    result = _order_dict(conn, row)
    return _op_commit(conn, op_id, request_hash, body, school,
                      "WITHDRAW_ORDER", order_id, result)


def confirm_order(conn: sqlite3.Connection, school: sqlite3.Row,
                  body: dict) -> dict:
    """接收校确认：全部原校批准后，在一个事务里把整组变更写入实际名单。"""
    _begin_write(conn)
    op_id, request_hash, replay = _op_idempotent(
        conn, body, school, "CONFIRM_ORDER")
    if replay is not None:
        return replay

    order_id = _nonempty_str(body.get("order_id"), "order_id")
    order = _load_active_order(conn, order_id, school, require_receiver=True)
    if order["status"] == "CONFIRMED":
        raise ServiceError(409, "order_not_active", "order already confirmed")
    if order["status"] == "REJECTED" or order["status"] == "WITHDRAWN":
        raise ServiceError(409, "order_not_active",
                           f"order is {order['status']} and cannot be confirmed")
    if order["status"] != "READY":
        pending = [r["school_id"] for r in conn.execute(
            "SELECT school_id FROM order_approvals WHERE order_id=? "
            "AND state='PENDING' ORDER BY school_id", (order_id,))]
        raise ServiceError(409, "approvals_incomplete",
                           "all involved origin schools must approve before "
                           "the receiving school confirms",
                           {"pending_origin_schools": pending})
    not_approved = conn.execute(
        "SELECT COUNT(*) n FROM order_approvals WHERE order_id=? "
        "AND state != 'APPROVED'", (order_id,)).fetchone()["n"]
    if not_approved:
        raise ServiceError(409, "approvals_incomplete",
                           "not every origin approval is APPROVED")

    lines = conn.execute(
        "SELECT * FROM order_lines WHERE order_id=? ORDER BY line_no",
        (order_id,)).fetchall()

    # 兑现前的硬校验 1：每条变更的 from 仍是当前实际场次（批准只适用于
    # 本单列明的变更；在途互斥与事务串行保证这一点，这里再兜底）。
    candidate = _base_assign(conn)
    for ln in lines:
        cur = conn.execute(
            "SELECT session_id FROM enrollments WHERE student_id=? AND course_code=?",
            (ln["student_id"], ln["course_code"])).fetchone()
        if cur is None:
            raise ServiceError(409, "from_session_not_current",
                                f"student {ln['student_id']} has no current "
                                f"enrollment in {ln['course_code']}")
        if cur["session_id"] != ln["from_session_id"]:
            raise ServiceError(409, "from_session_changed",
                               f"the listed change no longer matches the actual "
                               f"roster for student {ln['student_id']}")
        candidate.setdefault(ln["student_id"], {})[ln["course_code"]] = \
            ln["to_session_id"]

    # 兑现前的硬校验 2：物化后的具体课表必须容量不超、学生不撞。
    violations = schedule.concrete_violations(_session_map(conn), candidate)
    _raise_if_violations(violations, "order confirmation")

    # 一起改名单：逐条带旧场次条件更新，全部成功才提交。
    applied = 0
    for ln in lines:
        cur = conn.execute(
            """UPDATE enrollments SET session_id=?
               WHERE student_id=? AND course_code=? AND session_id=?""",
            (ln["to_session_id"], ln["student_id"], ln["course_code"],
             ln["from_session_id"]),
        )
        if cur.rowcount != 1:
            # 理论不可达（上面已校验）；抛出后整事务回滚。
            raise ServiceError(500, "apply_failed",
                               f"failed to apply line {ln['line_no']}")
        applied += 1

    now = now_iso()
    conn.execute(
        "UPDATE transfer_orders SET status='CONFIRMED', updated_at=?, "
        "confirmed_at=? WHERE order_id=?", (now, now, order_id))
    row = conn.execute("SELECT * FROM transfer_orders WHERE order_id=?",
                       (order_id,)).fetchone()
    result = _order_dict(conn, row)
    result["applied_lines"] = applied
    return _op_commit(conn, op_id, request_hash, body, school,
                      "CONFIRM_ORDER", order_id, result)


# ---------------------------------------------------------------------------
# 序列化与查询
# ---------------------------------------------------------------------------

def _session_dict(conn: sqlite3.Connection, row: sqlite3.Row) -> dict:
    item = {k: row[k] for k in row.keys()}
    item["actual_count"] = conn.execute(
        "SELECT COUNT(*) n FROM enrollments WHERE session_id=?",
        (row["session_id"],)).fetchone()["n"]
    return item


def _student_schedule_rows(conn: sqlite3.Connection,
                            student: sqlite3.Row) -> list[dict]:
    rows = conn.execute(
        """SELECT e.course_code, e.session_id, e.enrolled_at,
                  s.course_name, s.start_at, s.end_at, s.capacity, s.school_id
           FROM enrollments e JOIN lab_sessions s ON s.session_id=e.session_id
           WHERE e.student_id=? ORDER BY s.start_at, e.course_code""",
        (student["student_id"],)).fetchall()
    return [dict(r) for r in rows]


def _order_dict(conn: sqlite3.Connection, row: sqlite3.Row) -> dict:
    oid = row["order_id"]
    lines = []
    for ln in conn.execute(
            "SELECT * FROM order_lines WHERE order_id=? ORDER BY line_no",
            (oid,)).fetchall():
        fs = conn.execute(
            "SELECT course_code, course_name, start_at, end_at FROM lab_sessions "
            "WHERE session_id=?", (ln["from_session_id"],)).fetchone()
        ts = conn.execute(
            "SELECT course_code, course_name, start_at, end_at FROM lab_sessions "
            "WHERE session_id=?", (ln["to_session_id"],)).fetchone()
        stu = conn.execute(
            "SELECT display_name, origin_school FROM students WHERE student_id=?",
            (ln["student_id"],)).fetchone()
        lines.append({
            "line_no": ln["line_no"],
            "student_id": ln["student_id"],
            "student_name": stu["display_name"] if stu else "",
            "origin_school": stu["origin_school"] if stu else None,
            "course_code": ln["course_code"],
            "from_session_id": ln["from_session_id"],
            "from_session": dict(fs) if fs else None,
            "to_session_id": ln["to_session_id"],
            "to_session": dict(ts) if ts else None,
        })
    approvals = [dict(r) for r in conn.execute(
        "SELECT school_id, state, acted_at, op_id, note "
        "FROM order_approvals WHERE order_id=? ORDER BY school_id", (oid,))]
    events = []
    for ev in conn.execute(
            "SELECT seq, school_id, action, created_at, result_json "
            "FROM op_log WHERE ref_id=? ORDER BY seq", (oid,)).fetchall():
        try:
            result_status = json.loads(ev["result_json"]).get("status")
        except (json.JSONDecodeError, TypeError):
            result_status = None
        events.append({"seq": ev["seq"], "school_id": ev["school_id"],
                      "action": ev["action"], "created_at": ev["created_at"],
                      "result_status": result_status})
    item = {k: row[k] for k in row.keys()}
    item["lines"] = lines
    item["approvals"] = approvals
    item["required_origin_schools"] = [a["school_id"] for a in approvals]
    item["events"] = events
    return item


def list_sessions(conn: sqlite3.Connection, school: sqlite3.Row) -> dict:
    rows = conn.execute(
        "SELECT * FROM lab_sessions WHERE school_id=? ORDER BY start_at, session_id",
        (school["school_id"],)).fetchall()
    # 每个场次在任意在途组合下的最坏人数，便于接收校核对名额承诺。
    base_counts: dict[str, int] = {}
    for courses in _base_assign(conn).values():
        for sid in courses.values():
            base_counts[sid] = base_counts.get(sid, 0) + 1
    worst = schedule.capacity_worst_counts(base_counts, _active_orders(conn))
    sessions = []
    for r in rows:
        item = _session_dict(conn, r)
        item["worst_case_count"] = worst.get(r["session_id"],
                                             item["actual_count"])
        sessions.append(item)
    return {"school_id": school["school_id"], "sessions": sessions}


def session_roster(conn: sqlite3.Connection, school: sqlite3.Row,
                    session_id: str) -> dict:
    sess = conn.execute("SELECT * FROM lab_sessions WHERE session_id=?",
                        (session_id,)).fetchone()
    if sess is None:
        raise ServiceError(404, "session_not_found",
                           f"session {session_id} not found")
    if sess["school_id"] != school["school_id"]:
        raise ServiceError(403, "forbidden",
                           "only the owning receiving school may view the roster")
    roster = [dict(r) for r in conn.execute(
        """SELECT e.student_id, s.display_name AS student_name,
                  s.origin_school, e.enrolled_at
           FROM enrollments e JOIN students s ON s.student_id=e.student_id
           WHERE e.session_id=? ORDER BY e.student_id""", (session_id,))]
    pending = [dict(r) for r in conn.execute(
        """SELECT l.order_id, o.status AS order_status, l.student_id,
                  l.course_code, l.from_session_id, l.to_session_id
           FROM order_lines l JOIN transfer_orders o ON o.order_id=l.order_id
           WHERE (l.from_session_id=? OR l.to_session_id=?)
             AND o.status IN ('PENDING','READY')
           ORDER BY l.order_id, l.line_no""",
        (session_id, session_id))]
    return {"session": _session_dict(conn, sess),
            "roster": roster,
            "pending_changes_touching_session": pending}


def student_schedule(conn: sqlite3.Connection, school: sqlite3.Row,
                     student_id: str) -> dict:
    student = conn.execute("SELECT * FROM students WHERE student_id=?",
                           (student_id,)).fetchone()
    if student is None:
        raise ServiceError(404, "student_not_found",
                           f"student {student_id} not found")
    if school["school_id"] not in (student["origin_school"],
                                    student["receiving_school"]):
        raise ServiceError(403, "forbidden",
                           "school has no exchange relationship with this student")
    pending = [dict(r) for r in conn.execute(
        """SELECT l.order_id, o.status AS order_status, l.course_code,
                  l.from_session_id, l.to_session_id
           FROM order_lines l JOIN transfer_orders o ON o.order_id=l.order_id
           WHERE l.student_id=? AND o.status IN ('PENDING','READY')
           ORDER BY l.order_id, l.line_no""", (student_id,))]
    return {"student": {k: student[k] for k in student.keys()},
            "schedule": _student_schedule_rows(conn, student),
            "pending_moves": pending}


def list_students(conn: sqlite3.Connection, school: sqlite3.Row) -> dict:
    rows = conn.execute(
        """SELECT * FROM students
           WHERE origin_school=? OR receiving_school=?
           ORDER BY student_id""",
        (school["school_id"], school["school_id"])).fetchall()
    return {"school_id": school["school_id"],
            "students": [{k: r[k] for k in r.keys()} for r in rows]}


def list_orders(conn: sqlite3.Connection, school: sqlite3.Row,
                status: str | None = None) -> dict:
    if status is not None and status not in ACTIVE_STATUSES + \
            ("CONFIRMED", "WITHDRAWN", "REJECTED"):
        raise ServiceError(422, "bad_status", f"unknown order status {status}")
    sql = """SELECT DISTINCT o.* FROM transfer_orders o
             LEFT JOIN order_approvals a ON a.order_id=o.order_id
             WHERE o.receiving_school=? OR a.school_id=?"""
    params: list = [school["school_id"], school["school_id"]]
    if status:
        sql += " AND o.status=?"
        params.append(status)
    sql += " ORDER BY o.created_at DESC, o.order_id"
    rows = conn.execute(sql, params).fetchall()
    return {"school_id": school["school_id"],
            "orders": [_order_dict(conn, r) for r in rows]}


def order_detail(conn: sqlite3.Connection, school: sqlite3.Row,
                 order_id: str) -> dict:
    order = _visible_order(conn, school, order_id)
    return _order_dict(conn, order)


def _visible_order(conn: sqlite3.Connection, school: sqlite3.Row,
                   order_id: str) -> sqlite3.Row:
    order = conn.execute("SELECT * FROM transfer_orders WHERE order_id=?",
                         (order_id,)).fetchone()
    if order is None:
        raise ServiceError(404, "order_not_found",
                           f"order {order_id} not found")
    if order["receiving_school"] == school["school_id"]:
        return order
    task = conn.execute(
        "SELECT 1 FROM order_approvals WHERE order_id=? AND school_id=?",
        (order_id, school["school_id"])).fetchone()
    if task is None:
        raise ServiceError(403, "forbidden",
                           "school is not involved in this transfer order")
    return order


def audit_trail(conn: sqlite3.Connection, school: sqlite3.Row,
                ref_id: str | None = None) -> dict:
    if ref_id:
        rows = conn.execute(
            "SELECT * FROM op_log WHERE school_id=? AND ref_id=? ORDER BY seq",
            (school["school_id"], ref_id)).fetchall()
    else:
        rows = conn.execute(
            "SELECT * FROM op_log WHERE school_id=? ORDER BY seq",
            (school["school_id"],)).fetchall()
    return {"school_id": school["school_id"], "ops": [
        {"seq": r["seq"], "op_id": r["op_id"], "action": r["action"],
         "ref_id": r["ref_id"], "request_hash": r["request_hash"],
         "request": json.loads(r["request_json"]),
         "result": json.loads(r["result_json"]),
         "created_at": r["created_at"]}
        for r in rows]}
