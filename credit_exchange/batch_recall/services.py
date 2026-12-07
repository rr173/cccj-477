"""批次召回业务服务：领域规则、事务、幂等、权限与查询全部在这里。

写操作约定（与仓库另两个子包一致）
----------------------------------
* 每个写请求体带按学校签发的 ``op_id``；``op_log`` 以
  ``(school_id, op_id)`` 为幂等键。原样重放返回原回执；同号改内容或换
  办理事项（action 不同）抛 ``op_id_reused``。
* 每个写事务以 ``BEGIN IMMEDIATE`` 开始，SQLite 保留锁把并发办理排成一个
  完整的生效先后；失败抛 :class:`ServiceError`，整笔回滚。
* ``op_log.seq`` 全局单调，重启后仍可逐笔核对并继续办理。

召回判定
--------
召回件数的最小/最大可能值不物化，由 :mod:`batch_recall.flow` 依据全部重装
记录与当前有效盘点实时推导（网络流，全幺模保证整数极值且每个端点都能在某份
相容装包历史中实现）。任意证据（盘点补录/更正/撤销）变化后，下一次读取或
办理时整棵装包历史重算，所有受影响在库包——含其他学校持有者——一并改判。
"""
from __future__ import annotations

import json
import sqlite3

from . import flow, security
from .security import canonical_json, now_iso, sha256_hex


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
    return {k: v for k, v in body.items()
            if not k.startswith(("_", "X-")) and k != "counter_signatures"}


def _begin_write(conn: sqlite3.Connection) -> None:
    conn.execute("BEGIN IMMEDIATE")


def _op_idempotent(conn: sqlite3.Connection, body: dict,
                   school: sqlite3.Row, action: str):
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


def _nonempty_str(value, field: str) -> str:
    if not isinstance(value, str) or not value.strip():
        raise ServiceError(422, "bad_field", f"{field} must be a non-empty string")
    return value.strip()


def _positive_int(value, field: str) -> int:
    if isinstance(value, bool) or not isinstance(value, int) or value <= 0:
        raise ServiceError(422, "bad_field",
                           f"{field} must be a positive integer")
    return value


def _nonneg_int(value, field: str) -> int:
    if isinstance(value, bool) or not isinstance(value, int) or value < 0:
        raise ServiceError(422, "bad_field",
                           f"{field} must be a non-negative integer (0 allowed)")
    return value


# ---------------------------------------------------------------------------
# 装包历史装载与召回范围推导
# ---------------------------------------------------------------------------

def _active_recall(conn: sqlite3.Connection, model_id: str):
    return conn.execute(
        "SELECT * FROM recalls WHERE model_id=?", (model_id,)).fetchone()


def _load_problem(conn: sqlite3.Connection, model_id: str,
                  recalled_batch: str,
                  overrides: dict[str, int | None] | None = None
                  ) -> flow.RecallProblem:
    """把某型号的整棵装包历史装配成纯函数输入。

    ``overrides`` 用于盘点变更闸门：``包号 -> 新盘点值``，值为 ``None`` 表示
    撤销（该包按无有效盘点处理）。
    """
    overrides = overrides or {}
    packages: list[flow.PackageInfo] = []
    rows = conn.execute(
        "SELECT * FROM packages WHERE model_id=? ORDER BY package_id",
        (model_id,)).fetchall()
    for r in rows:
        death = conn.execute(
            "SELECT event_id FROM repack_inputs WHERE package_id=?",
            (r["package_id"],)).fetchone()
        inv_row = conn.execute(
            "SELECT recalled_qty FROM inventory_counts WHERE package_id=? "
            "AND status='ACTIVE'", (r["package_id"],)).fetchone()
        if r["package_id"] in overrides:
            inventory = overrides[r["package_id"]]
        else:
            inventory = inv_row["recalled_qty"] if inv_row else None
        packages.append(flow.PackageInfo(
            package_id=r["package_id"],
            quantity=r["quantity"],
            source_batch=r["source_batch"],
            event_in=r["birth_event_id"],
            event_out=death["event_id"] if death else None,
            inventory=inventory,
        ))
    return flow.RecallProblem(recalled_batch, packages)


def _model_ranges(conn: sqlite3.Connection, model_id: str
                  ) -> tuple[dict[str, tuple[int, int]] | None, bool, str | None]:
    """返回 ``(ranges, feasible, recalled_batch)``。

    无召回时 ``ranges is None``（所有包召回件数视为 0，不停发）。盘点与历史
    矛盾时 ``feasible=False``——正常办理顺序下不可达，因为每次盘点变更都过
    了可行性闸门；这里仍显式上报，不让脏状态静默。
    """
    recall = _active_recall(conn, model_id)
    if recall is None:
        return None, True, None
    problem = _load_problem(conn, model_id, recall["batch_id"])
    ranges, feasible = flow.recall_ranges(problem)
    return ranges, feasible, recall["batch_id"]


def _assert_packages_releasable(conn: sqlite3.Connection, model_id: str,
                                package_ids: list[str], action: str) -> None:
    """停发（最大可能召回件数 > 0）的包禁止转交或作为重装输入。"""
    ranges, feasible, _batch = _model_ranges(conn, model_id)
    if ranges is None:
        return
    blocked = [pid for pid in package_ids if (ranges.get(pid, (0, 0))[1]) > 0]
    if blocked:
        raise ServiceError(
            409, "package_held",
            f"{action} refused: packages are held from dispatch under the "
            "active recall (maximum possible recalled quantity is positive)",
            {"held_package_ids": sorted(blocked)})
    if not feasible:
        raise ServiceError(
            409, "inventory_inconsistent",
            "active inventories are inconsistent with the repack history")


# ---------------------------------------------------------------------------
# 型号 / 原批次登记
# ---------------------------------------------------------------------------

def register_model(conn: sqlite3.Connection, school: sqlite3.Row,
                   body: dict) -> dict:
    _begin_write(conn)
    op_id, request_hash, replay = _op_idempotent(
        conn, body, school, "REGISTER_MODEL")
    if replay is not None:
        return replay

    model_id = _nonempty_str(body.get("model_id"), "model_id")
    name = body.get("name") or ""
    if not isinstance(name, str):
        raise ServiceError(422, "bad_field", "name must be a string")
    if conn.execute("SELECT 1 FROM models WHERE model_id=?",
                    (model_id,)).fetchone():
        raise ServiceError(409, "model_exists", f"model {model_id} exists")
    now = now_iso()
    conn.execute(
        """INSERT INTO models (model_id, owner_school, name, created_op,
               created_at) VALUES (?,?,?,?,?)""",
        (model_id, school["school_id"], name.strip(), op_id, now))
    result = {"status": "model_registered",
              "model": {"model_id": model_id,
                        "owner_school": school["school_id"], "name": name.strip()}}
    return _op_commit(conn, op_id, request_hash, body, school,
                      "REGISTER_MODEL", model_id, result)


def _require_owned_model(conn: sqlite3.Connection, school: sqlite3.Row,
                         model_id: str) -> sqlite3.Row:
    model = conn.execute("SELECT * FROM models WHERE model_id=?",
                         (model_id,)).fetchone()
    if model is None:
        raise ServiceError(404, "model_not_found", f"model {model_id} not found")
    if model["owner_school"] != school["school_id"]:
        raise ServiceError(403, "forbidden",
                           "only the model's responsible school may do this")
    return model


def register_batch(conn: sqlite3.Connection, school: sqlite3.Row,
                   body: dict) -> dict:
    """负责校登记本校入库的原批次；每个原批次登记为一包（件数正整数）。"""
    _begin_write(conn)
    op_id, request_hash, replay = _op_idempotent(
        conn, body, school, "REGISTER_BATCH")
    if replay is not None:
        return replay

    model_id = _nonempty_str(body.get("model_id"), "model_id")
    model = _require_owned_model(conn, school, model_id)
    batch_id = _nonempty_str(body.get("batch_id"), "batch_id")
    quantity = _positive_int(body.get("quantity"), "quantity")
    package_id = body.get("package_id") or security.new_id("PKG")
    package_id = _nonempty_str(package_id, "package_id")

    if conn.execute("SELECT 1 FROM batches WHERE model_id=? AND batch_id=?",
                    (model_id, batch_id)).fetchone():
        raise ServiceError(409, "batch_exists",
                           f"batch {batch_id} already registered for {model_id}")
    if conn.execute("SELECT 1 FROM packages WHERE package_id=?",
                    (package_id,)).fetchone():
        raise ServiceError(409, "package_exists",
                           f"package_id {package_id} already exists")

    now = now_iso()
    conn.execute(
        """INSERT INTO batches (batch_id, model_id, owner_school, created_op,
               created_at) VALUES (?,?,?,?,?)""",
        (batch_id, model_id, school["school_id"], op_id, now))
    conn.execute(
        """INSERT INTO packages (package_id, model_id, quantity, source_batch,
               birth_event_id, current_holder_school, active, created_op,
               created_at) VALUES (?,?,?,?,NULL,?,1,?,?)""",
        (package_id, model_id, quantity, batch_id,
         school["school_id"], op_id, now))
    result = {
        "status": "batch_registered",
        "batch": {"model_id": model_id, "batch_id": batch_id,
                  "quantity": quantity, "owner_school": school["school_id"]},
        "package": _package_dict(conn, package_id),
    }
    return _op_commit(conn, op_id, request_hash, body, school,
                      "REGISTER_BATCH", package_id, result)


# ---------------------------------------------------------------------------
# 拆开重装 / 整包转交
# ---------------------------------------------------------------------------

def repack(conn: sqlite3.Connection, school: sqlite3.Row, body: dict) -> dict:
    """当前持有校把同型号若干整包拆开重装成若干新包，进出总件数相等。"""
    _begin_write(conn)
    op_id, request_hash, replay = _op_idempotent(
        conn, body, school, "REPACK")
    if replay is not None:
        return replay

    model_id = _nonempty_str(body.get("model_id"), "model_id")
    model = conn.execute("SELECT * FROM models WHERE model_id=?",
                         (model_id,)).fetchone()
    if model is None:
        raise ServiceError(404, "model_not_found", f"model {model_id} not found")
    event_id = body.get("event_id") or security.new_id("RP")
    event_id = _nonempty_str(event_id, "event_id")
    if conn.execute("SELECT 1 FROM repack_events WHERE event_id=?",
                    (event_id,)).fetchone():
        raise ServiceError(409, "event_exists", f"event {event_id} exists")

    raw_inputs = body.get("input_package_ids")
    if not isinstance(raw_inputs, list) or not raw_inputs:
        raise ServiceError(422, "bad_inputs",
                           "input_package_ids must be a non-empty list")
    input_ids: list[str] = []
    for item in raw_inputs:
        pid = _nonempty_str(item, "input_package_ids[]")
        if pid in input_ids:
            raise ServiceError(422, "duplicate_input",
                               f"package {pid} listed more than once")
        input_ids.append(pid)

    raw_outputs = body.get("outputs")
    if not isinstance(raw_outputs, list) or not raw_outputs:
        raise ServiceError(422, "bad_outputs", "outputs must be a non-empty list")
    outputs: list[dict] = []
    seen_out: set[str] = set()
    for idx, item in enumerate(raw_outputs, start=1):
        if not isinstance(item, dict):
            raise ServiceError(422, "bad_outputs", f"output {idx} must be object")
        pid = item.get("package_id") or security.new_id("PKG")
        pid = _nonempty_str(pid, f"outputs[{idx}].package_id")
        if pid in seen_out or pid in input_ids:
            raise ServiceError(422, "duplicate_output",
                               f"output package_id {pid} duplicated")
        seen_out.add(pid)
        qty = _positive_int(item.get("quantity"), f"outputs[{idx}].quantity")
        outputs.append({"package_id": pid, "quantity": qty, "line_no": idx})

    # 输入校验：在库、同型号、全部由本校当前持有。
    in_total = 0
    for pid in input_ids:
        pkg = conn.execute("SELECT * FROM packages WHERE package_id=?",
                           (pid,)).fetchone()
        if pkg is None:
            raise ServiceError(404, "package_not_found",
                               f"package {pid} not found")
        if not pkg["active"]:
            raise ServiceError(409, "package_not_active",
                               f"package {pid} already left stock and cannot be "
                               "an input again")
        if pkg["model_id"] != model_id:
            raise ServiceError(422, "model_mismatch",
                               f"package {pid} belongs to another model")
        if pkg["current_holder_school"] != school["school_id"]:
            raise ServiceError(403, "forbidden",
                               f"only the current holder may repack {pid}")
        in_total += pkg["quantity"]
    out_total = sum(o["quantity"] for o in outputs)
    if in_total != out_total:
        raise ServiceError(
            422, "quantity_mismatch",
            "total input and output quantities must be equal",
            {"input_total": in_total, "output_total": out_total})
    for o in outputs:
        if conn.execute("SELECT 1 FROM packages WHERE package_id=?",
                        (o["package_id"],)).fetchone():
            raise ServiceError(409, "package_exists",
                               f"package_id {o['package_id']} already exists")

    # 召回停发闸门：最大可能召回件数 > 0 的输入包禁止重装。
    _assert_packages_releasable(conn, model_id, input_ids, "repack")

    now = now_iso()
    conn.execute(
        """INSERT INTO repack_events (event_id, model_id, school_id, created_op,
               created_at) VALUES (?,?,?,?,?)""",
        (event_id, model_id, school["school_id"], op_id, now))
    for pid in input_ids:
        conn.execute(
            "INSERT INTO repack_inputs (event_id, package_id) VALUES (?,?)",
            (event_id, pid))
        conn.execute("UPDATE packages SET active=0 WHERE package_id=?", (pid,))
    # 先建输出包，再写 repack_outputs 关联（外键要求包已存在）。
    for o in outputs:
        conn.execute(
            """INSERT INTO packages (package_id, model_id, quantity,
                   source_batch, birth_event_id, current_holder_school, active,
                   created_op, created_at)
               VALUES (?,?,?,NULL,?,?,1,?,?)""",
            (o["package_id"], model_id, o["quantity"], event_id,
             school["school_id"], op_id, now))
    for o in outputs:
        conn.execute(
            "INSERT INTO repack_outputs (event_id, package_id, line_no) "
            "VALUES (?,?,?)", (event_id, o["package_id"], o["line_no"]))

    result = {
        "status": "repacked",
        "event_id": event_id,
        "model_id": model_id,
        "input_package_ids": input_ids,
        "outputs": [{"package_id": o["package_id"], "quantity": o["quantity"]}
                    for o in outputs],
        "input_total": in_total,
        "output_total": out_total,
    }
    return _op_commit(conn, op_id, request_hash, body, school,
                      "REPACK", event_id, result)


def transfer_package(conn: sqlite3.Connection, school: sqlite3.Row,
                     body: dict) -> dict:
    """整包转交：只改变保管学校，包号与实际内容不变。"""
    _begin_write(conn)
    op_id, request_hash, replay = _op_idempotent(
        conn, body, school, "TRANSFER_PACKAGE")
    if replay is not None:
        return replay

    package_id = _nonempty_str(body.get("package_id"), "package_id")
    to_school = _nonempty_str(body.get("to_school"), "to_school")
    pkg = conn.execute("SELECT * FROM packages WHERE package_id=?",
                       (package_id,)).fetchone()
    if pkg is None:
        raise ServiceError(404, "package_not_found",
                           f"package {package_id} not found")
    if not pkg["active"]:
        raise ServiceError(409, "package_not_active",
                           "package already left stock and cannot be transferred")
    if pkg["current_holder_school"] != school["school_id"]:
        raise ServiceError(403, "forbidden",
                           "only the current holder school may transfer the package")
    _school(conn, to_school)  # 目标须为已登记学校
    if to_school == school["school_id"]:
        raise ServiceError(422, "bad_transfer",
                           "target school must differ from current holder")
    # 召回停发闸门。
    _assert_packages_releasable(conn, pkg["model_id"], [package_id], "transfer")

    now = now_iso()
    conn.execute(
        """INSERT INTO package_transfers (package_id, from_school, to_school,
               op_id, created_at) VALUES (?,?,?,?,?)""",
        (package_id, school["school_id"], to_school, op_id, now))
    conn.execute(
        "UPDATE packages SET current_holder_school=? WHERE package_id=?",
        (to_school, package_id))
    result = {
        "status": "package_transferred",
        "package_id": package_id,
        "from_school": school["school_id"],
        "to_school": to_school,
        "package": _package_dict(conn, package_id),
    }
    return _op_commit(conn, op_id, request_hash, body, school,
                      "TRANSFER_PACKAGE", package_id, result)


# ---------------------------------------------------------------------------
# 召回发布
# ---------------------------------------------------------------------------

def publish_recall(conn: sqlite3.Connection, school: sqlite3.Row,
                   body: dict) -> dict:
    """型号负责校指定一个已登记批次发布持续生效的召回（每型号一个）。"""
    _begin_write(conn)
    op_id, request_hash, replay = _op_idempotent(
        conn, body, school, "PUBLISH_RECALL")
    if replay is not None:
        return replay

    model_id = _nonempty_str(body.get("model_id"), "model_id")
    model = _require_owned_model(conn, school, model_id)
    batch_id = _nonempty_str(body.get("batch_id"), "batch_id")
    batch = conn.execute(
        "SELECT * FROM batches WHERE model_id=? AND batch_id=?",
        (model_id, batch_id)).fetchone()
    if batch is None:
        raise ServiceError(404, "batch_not_found",
                           f"batch {batch_id} not registered for model {model_id}")
    if _active_recall(conn, model_id) is not None:
        raise ServiceError(409, "recall_exists",
                           "this model already has an active recall batch; "
                           "only one recall batch per model is handled")
    recall_id = body.get("recall_id") or security.new_id("RC")
    recall_id = _nonempty_str(recall_id, "recall_id")
    now = now_iso()
    conn.execute(
        """INSERT INTO recalls (recall_id, model_id, batch_id, school_id,
               created_op, created_at) VALUES (?,?,?,?,?,?)""",
        (recall_id, model_id, batch_id, school["school_id"], op_id, now))

    ranges, feasible, _ = _model_ranges(conn, model_id)
    # 停发清单只列在库包：已被拆开而退出库存的旧包虽仍参与守恒，但不再可流转。
    active_ids = {r["package_id"] for r in conn.execute(
        "SELECT package_id FROM packages WHERE model_id=? AND active=1",
        (model_id,)).fetchall()}
    held = sorted(pid for pid, (_mn, mx) in (ranges or {}).items()
                  if mx > 0 and pid in active_ids)
    result = {
        "status": "recall_published",
        "recall": {"recall_id": recall_id, "model_id": model_id,
                   "batch_id": batch_id, "school_id": school["school_id"],
                   "created_at": now},
        "held_package_ids": held,
        "feasible": feasible,
    }
    return _op_commit(conn, op_id, request_hash, body, school,
                      "PUBLISH_RECALL", recall_id, result)


# ---------------------------------------------------------------------------
# 盘点：补录 / 更正 / 撤销
# ---------------------------------------------------------------------------

def _inventory_gate(conn: sqlite3.Connection, pkg: sqlite3.Row,
                    new_qty: int | None) -> None:
    """拟议盘点（None=撤销）必须能与其余有效盘点和全部历史调配同时成立。"""
    recall = _active_recall(conn, pkg["model_id"])
    if recall is None:
        raise ServiceError(409, "no_active_recall",
                           "the model has no active recall; nothing to count")
    if new_qty is not None and new_qty > pkg["quantity"]:
        raise ServiceError(
            422, "inventory_exceeds_quantity",
            "recalled quantity cannot exceed the package quantity",
            {"recalled_qty": new_qty, "quantity": pkg["quantity"]})
    problem = _load_problem(conn, pkg["model_id"], recall["batch_id"],
                            overrides={pkg["package_id"]: new_qty})
    if not flow.check_feasible(problem):
        raise ServiceError(
            409, "inventory_infeasible",
            "the proposed count cannot hold together with the other active "
            "inventories and the repack/transfer history",
            {"package_id": pkg["package_id"], "proposed_recalled_qty": new_qty})


def record_inventory(conn: sqlite3.Connection, school: sqlite3.Row,
                     body: dict) -> dict:
    """当前持有校补录盘点；已有有效记录时仅原盘点学校可更正。"""
    _begin_write(conn)
    op_id, request_hash, replay = _op_idempotent(
        conn, body, school, "RECORD_INVENTORY")
    if replay is not None:
        return replay

    package_id = _nonempty_str(body.get("package_id"), "package_id")
    recalled_qty = _nonneg_int(body.get("recalled_qty"), "recalled_qty")
    pkg = conn.execute("SELECT * FROM packages WHERE package_id=?",
                       (package_id,)).fetchone()
    if pkg is None:
        raise ServiceError(404, "package_not_found",
                           f"package {package_id} not found")

    active_row = conn.execute(
        "SELECT * FROM inventory_counts WHERE package_id=? AND status='ACTIVE'",
        (package_id,)).fetchone()
    correcting = active_row is not None
    if correcting:
        if active_row["school_id"] != school["school_id"]:
            raise ServiceError(
                403, "forbidden",
                "only the school that made the active count may correct it")
    else:
        # 新盘点：办理时必须是当前持有校，且包仍在库。
        if not pkg["active"]:
            raise ServiceError(409, "package_not_active",
                               "a fresh count requires the package still in stock; "
                               "only correction/revocation of an existing record "
                               "is allowed afterwards")
        if pkg["current_holder_school"] != school["school_id"]:
            raise ServiceError(403, "forbidden",
                               "only the current holder school may count a package")

    _inventory_gate(conn, pkg, recalled_qty)
    now = now_iso()
    if correcting:
        conn.execute(
            "UPDATE inventory_counts SET status='SUPERSEDED' WHERE inventory_id=?",
            (active_row["inventory_id"],))
    conn.execute(
        """INSERT INTO inventory_counts (package_id, model_id, school_id,
               recalled_qty, status, op_id, created_at)
           VALUES (?,?,?,?,'ACTIVE',?,?)""",
        (package_id, pkg["model_id"], school["school_id"],
         recalled_qty, op_id, now))

    ranges, feasible, batch_id = _model_ranges(conn, pkg["model_id"])
    mn, mx = (ranges or {}).get(package_id, (0, 0))
    result = {
        "status": "inventory_corrected" if correcting else "inventory_recorded",
        "package_id": package_id,
        "recalled_qty": recalled_qty,
        "counting_school": school["school_id"],
        "recall_batch": batch_id,
        "package_range": [mn, mx],
        "stopped": mx > 0,
        "feasible": feasible,
    }
    return _op_commit(conn, op_id, request_hash, body, school,
                      "RECORD_INVENTORY", package_id, result)


def revoke_inventory(conn: sqlite3.Connection, school: sqlite3.Row,
                     body: dict) -> dict:
    """原盘点学校撤销自己的有效记录（包后来转交或拆开也允许）。"""
    _begin_write(conn)
    op_id, request_hash, replay = _op_idempotent(
        conn, body, school, "REVOKE_INVENTORY")
    if replay is not None:
        return replay

    package_id = _nonempty_str(body.get("package_id"), "package_id")
    pkg = conn.execute("SELECT * FROM packages WHERE package_id=?",
                       (package_id,)).fetchone()
    if pkg is None:
        raise ServiceError(404, "package_not_found",
                           f"package {package_id} not found")
    active_row = conn.execute(
        "SELECT * FROM inventory_counts WHERE package_id=? AND status='ACTIVE'",
        (package_id,)).fetchone()
    if active_row is None:
        raise ServiceError(404, "no_active_inventory",
                           f"package {package_id} has no active count to revoke")
    if active_row["school_id"] != school["school_id"]:
        raise ServiceError(
            403, "forbidden",
            "only the school that made the active count may revoke it")

    _inventory_gate(conn, pkg, None)
    conn.execute(
        "UPDATE inventory_counts SET status='REVOKED' WHERE inventory_id=?",
        (active_row["inventory_id"],))

    ranges, feasible, batch_id = _model_ranges(conn, pkg["model_id"])
    mn, mx = (ranges or {}).get(package_id, (0, 0))
    result = {
        "status": "inventory_revoked",
        "package_id": package_id,
        "revoked_by": school["school_id"],
        "recall_batch": batch_id,
        "package_range": [mn, mx],
        "stopped": mx > 0,
        "feasible": feasible,
    }
    return _op_commit(conn, op_id, request_hash, body, school,
                      "REVOKE_INVENTORY", package_id, result)


# ---------------------------------------------------------------------------
# 序列化与查询
# ---------------------------------------------------------------------------

def _package_dict(conn: sqlite3.Connection, package_id: str,
                  ranges: dict | None = None,
                  feasible: bool = True) -> dict:
    r = conn.execute("SELECT * FROM packages WHERE package_id=?",
                     (package_id,)).fetchone()
    item = {k: r[k] for k in r.keys()}
    item["active"] = bool(r["active"])
    inv = conn.execute(
        "SELECT inventory_id, school_id, recalled_qty, status, op_id, created_at "
        "FROM inventory_counts WHERE package_id=? AND status='ACTIVE'",
        (package_id,)).fetchone()
    item["active_inventory"] = dict(inv) if inv else None
    if ranges is not None:
        mn, mx = ranges.get(package_id, (0, 0))
        item["recall"] = {
            "min_recalled": mn,
            "max_recalled": mx,
            "stopped": mx > 0,
            "feasible": feasible,
        }
    else:
        item["recall"] = None
    return item


def list_packages(conn: sqlite3.Connection, school: sqlite3.Row,
                  model_id: str) -> dict:
    """负责校看本型号在各校的全部在库包；其他学校只看自己持有的。"""
    model = conn.execute("SELECT * FROM models WHERE model_id=?",
                         (model_id,)).fetchone()
    if model is None:
        raise ServiceError(404, "model_not_found", f"model {model_id} not found")
    ranges, feasible, batch_id = _model_ranges(conn, model_id)
    is_owner = model["owner_school"] == school["school_id"]
    if is_owner:
        rows = conn.execute(
            "SELECT package_id FROM packages WHERE model_id=? AND active=1 "
            "ORDER BY current_holder_school, package_id", (model_id,)).fetchall()
    else:
        rows = conn.execute(
            "SELECT package_id FROM packages WHERE model_id=? AND active=1 "
            "AND current_holder_school=? ORDER BY package_id",
            (model_id, school["school_id"])).fetchall()
    packages = [_package_dict(conn, r["package_id"], ranges, feasible)
                for r in rows]
    return {
        "model_id": model_id,
        "recall_batch": batch_id,
        "viewer_school": school["school_id"],
        "viewer_is_owner": is_owner,
        "packages": packages,
    }


def recall_overview(conn: sqlite3.Connection, school: sqlite3.Row,
                    model_id: str) -> dict:
    """负责校视角：召回信息 + 各校在库包号/持有校/件数/召回范围/停发状态。"""
    model = _require_owned_model(conn, school, model_id)
    recall = _active_recall(conn, model_id)
    if recall is None:
        raise ServiceError(404, "no_active_recall",
                           f"model {model_id} has no recall yet")
    ranges, feasible, _ = _model_ranges(conn, model_id)
    rows = conn.execute(
        "SELECT package_id FROM packages WHERE model_id=? AND active=1 "
        "ORDER BY current_holder_school, package_id", (model_id,)).fetchall()
    packages = [_package_dict(conn, r["package_id"], ranges, feasible)
                for r in rows]
    return {
        "model_id": model_id,
        "owner_school": model["owner_school"],
        "recall": {"recall_id": recall["recall_id"],
                   "batch_id": recall["batch_id"],
                   "created_at": recall["created_at"]},
        "feasible": feasible,
        "packages": packages,
    }


def package_detail(conn: sqlite3.Connection, school: sqlite3.Row,
                   package_id: str) -> dict:
    pkg = conn.execute("SELECT * FROM packages WHERE package_id=?",
                       (package_id,)).fetchone()
    if pkg is None:
        raise ServiceError(404, "package_not_found",
                           f"package {package_id} not found")
    model = conn.execute("SELECT * FROM models WHERE model_id=?",
                         (pkg["model_id"],)).fetchone()
    is_owner = model["owner_school"] == school["school_id"]
    is_holder = pkg["current_holder_school"] == school["school_id"]
    if not (is_owner or is_holder):
        raise ServiceError(403, "forbidden",
                           "only the model owner or current holder may view it")
    ranges, feasible, batch_id = _model_ranges(conn, pkg["model_id"])
    item = _package_dict(conn, package_id, ranges, feasible)

    birth = None
    if pkg["birth_event_id"]:
        birth = _event_dict(conn, pkg["birth_event_id"])
    consumed = conn.execute(
        "SELECT event_id FROM repack_inputs WHERE package_id=?",
        (package_id,)).fetchone()
    death = _event_dict(conn, consumed["event_id"]) if consumed else None
    transfers = [dict(r) for r in conn.execute(
        "SELECT transfer_seq, from_school, to_school, op_id, created_at "
        "FROM package_transfers WHERE package_id=? ORDER BY transfer_seq",
        (package_id,))]
    inventories = [dict(r) for r in conn.execute(
        "SELECT inventory_id, school_id, recalled_qty, status, op_id, created_at "
        "FROM inventory_counts WHERE package_id=? ORDER BY inventory_id",
        (package_id,))]
    item.update({
        "viewer_is_owner": is_owner,
        "recall_batch": batch_id,
        "birth_event": birth,
        "consumed_by_event": death,
        "transfers": transfers,
        "inventory_history": inventories,
    })
    return item


def _event_dict(conn: sqlite3.Connection, event_id: str) -> dict:
    ev = conn.execute("SELECT * FROM repack_events WHERE event_id=?",
                      (event_id,)).fetchone()
    if ev is None:
        return None
    inputs = [dict(r) for r in conn.execute(
        """SELECT i.package_id, p.quantity, p.source_batch
           FROM repack_inputs i JOIN packages p ON p.package_id=i.package_id
           WHERE i.event_id=? ORDER BY i.package_id""", (event_id,))]
    outputs = [dict(r) for r in conn.execute(
        """SELECT o.package_id, o.line_no, p.quantity
           FROM repack_outputs o JOIN packages p ON p.package_id=o.package_id
           WHERE o.event_id=? ORDER BY o.line_no""", (event_id,))]
    return {"event_id": ev["event_id"], "model_id": ev["model_id"],
            "school_id": ev["school_id"], "created_op": ev["created_op"],
            "created_at": ev["created_at"],
            "inputs": inputs, "outputs": outputs}


def inventory_history(conn: sqlite3.Connection, school: sqlite3.Row,
                      package_id: str) -> dict:
    pkg = conn.execute("SELECT * FROM packages WHERE package_id=?",
                       (package_id,)).fetchone()
    if pkg is None:
        raise ServiceError(404, "package_not_found",
                           f"package {package_id} not found")
    model = conn.execute("SELECT * FROM models WHERE model_id=?",
                         (pkg["model_id"],)).fetchone()
    if model["owner_school"] != school["school_id"] and \
            pkg["current_holder_school"] != school["school_id"]:
        raise ServiceError(403, "forbidden",
                           "only the model owner or current holder may view it")
    rows = [dict(r) for r in conn.execute(
        "SELECT * FROM inventory_counts WHERE package_id=? ORDER BY inventory_id",
        (package_id,))]
    return {"package_id": package_id, "counts": rows}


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
