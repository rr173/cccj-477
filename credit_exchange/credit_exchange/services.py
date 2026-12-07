"""Business services: all domain rules live here, the HTTP layer is thin."""
from __future__ import annotations

import json
import sqlite3
from typing import Any

from . import engine, security
from .security import canonical_json, now_iso, sha256_hex


class ServiceError(Exception):
    def __init__(self, status: int, code: str, message: str):
        super().__init__(message)
        self.status = status
        self.code = code
        self.payload = {"error": code, "message": message}


# ---------------------------------------------------------------------------
# helpers
# ---------------------------------------------------------------------------

def _require(conn: sqlite3.Connection, sql: str, params=()):
    row = conn.execute(sql, params).fetchone()
    if row is None:
        raise ServiceError(404, "not_found", f"row not found: {sql}")
    return row


def _school(conn: sqlite3.Connection, school_id: str) -> sqlite3.Row:
    return _require(conn, "SELECT * FROM schools WHERE school_id=?", (school_id,))


def _student(conn: sqlite3.Connection, student_id: str) -> sqlite3.Row:
    return _require(conn,
                    "SELECT * FROM students WHERE student_id=?", (student_id,))


def latest_rule(conn: sqlite3.Connection, receiving_school: str,
                direction: str, at: str | None = None) -> sqlite3.Row:
    at = at or now_iso()
    row = conn.execute(
        """SELECT * FROM rule_versions
           WHERE school_id=? AND direction=? AND effective_at<=?
           ORDER BY rule_version DESC LIMIT 1""",
        (receiving_school, direction, at),
    ).fetchone()
    if row is None:
        raise ServiceError(409, "no_active_rule",
                           "no mutually-signed rule is effective yet")
    return row


def _conditions(conn: sqlite3.Connection, rv: int) -> list[sqlite3.Row]:
    return conn.execute(
        "SELECT * FROM conditions WHERE rule_version=? ORDER BY cond_seq",
        (rv,),
    ).fetchall()


def _allowed(conn: sqlite3.Connection, rv: int) -> list[sqlite3.Row]:
    return conn.execute(
        "SELECT * FROM condition_allowed_schools WHERE rule_version=?", (rv,)
    ).fetchall()


def _certified(conn: sqlite3.Connection, student_id: str) -> bool:
    return conn.execute(
        "SELECT 1 FROM certifications WHERE student_id=?", (student_id,)
    ).fetchone() is not None


def _origin_fact_hash(conn: sqlite3.Connection, student_id: str) -> str:
    """Locks actual grades and competency facts (the origin side of truth)."""
    items = [
        dict(r) for r in conn.execute(
            """SELECT student_id, course_id, item_code, grade, passed
               FROM student_item_results WHERE student_id=?
               ORDER BY course_id, item_code""",
            (student_id,),
        )
    ]
    facts = [
        dict(r) for r in conn.execute(
            """SELECT student_id, course_id, competency, half_units, active
               FROM competency_facts WHERE student_id=?
               ORDER BY course_id, competency""",
            (student_id,),
        )
    ]
    proofs = [
        dict(r) for r in conn.execute(
            """SELECT student_id, course_id, competency, whole_course,
                      half_units, active
               FROM course_proofs WHERE student_id=?
               ORDER BY course_id, competency""",
            (student_id,),
        )
    ]
    return sha256_hex(
        canonical_json({"items": items, "facts": facts, "proofs": proofs})
    )


def _receiving_fact_hash(conn: sqlite3.Connection, student_id: str,
                         rule_version: int) -> str:
    """Locks the source->target offset picture at receiving attestation."""
    offsets = [
        dict(r) for r in conn.execute(
            """SELECT offset_id, rule_version, cond_seq, kind,
                      source_course_id, competency, half_units, status
               FROM offsets WHERE student_id=? AND rule_version=?
               ORDER BY offset_id""",
            (student_id, rule_version),
        )
    ]
    units = [
        dict(r) for r in conn.execute(
            """SELECT u.unit_id, u.course_id, u.seq_in_course, u.competency,
                      u.status, ou.offset_id
               FROM quota_units u
               LEFT JOIN offset_units ou ON u.unit_id=ou.unit_id
               WHERE u.student_id=?
               ORDER BY u.unit_id""",
            (student_id,),
        )
    ]
    return sha256_hex(canonical_json({"offsets": offsets, "units": units}))


# ---------------------------------------------------------------------------
# allocation / re-check
# ---------------------------------------------------------------------------

def _free_unit_rows(conn: sqlite3.Connection, student_id: str) -> list[dict]:
    rows = conn.execute(
        """SELECT u.unit_id, u.course_id, u.seq_in_course, u.competency,
                  c.school_id
           FROM quota_units u
           JOIN courses c ON c.course_id=u.course_id
           JOIN competency_facts cf ON cf.fact_id=u.fact_id
           WHERE u.student_id=? AND u.status='FREE' AND cf.active=1
           ORDER BY u.course_id, u.seq_in_course""",
        (student_id,),
    ).fetchall()
    return [dict(r) for r in rows]


def _pinned_offsets(conn: sqlite3.Connection, student_id: str) -> list[engine.PinnedOffset]:
    rows = conn.execute(
        """SELECT offset_id, cond_seq, kind, half_units FROM offsets
           WHERE student_id=? AND status='CONFIRMED'""",
        (student_id,),
    ).fetchall()
    return [
        engine.PinnedOffset(r["offset_id"], r["cond_seq"], r["kind"],
                            r["half_units"])
        for r in rows
    ]


def _whole_course_proof_rows(conn: sqlite3.Connection, student_id: str,
                             rule_version: int) -> list[dict]:
    conds = {r["cond_seq"]: dict(r) for r in _conditions(conn, rule_version)}
    rows = conn.execute(
        """SELECT p.course_id, p.competency, c.school_id,
                  c.total_half_units
           FROM course_proofs p JOIN courses c ON c.course_id=p.course_id
           WHERE p.student_id=? AND p.active=1 AND p.attested=1
                 AND p.whole_course=1""",
        (student_id,),
    ).fetchall()
    out = []
    for r in rows:
        for seq, cond in conds.items():
            if cond["competency"] != r["competency"]:
                continue
            out.append(
                {
                    "cond_seq": seq,
                    "course_id": r["course_id"],
                    "school_id": r["school_id"],
                    "competency": r["competency"],
                    "course_total_half_units": r["total_half_units"],
                }
            )
    return out


def run_allocation(conn: sqlite3.Connection, student_id: str,
                   rule_row: sqlite3.Row | None = None) -> dict:
    """Recompute the allocation. Reads state; persists PROPOSED offsets.

    CONFIRMED offsets that still satisfy the current rule are pinned and
    their quota stays consumed. Stale ones are revoked (unless FROZEN).
    """
    student = _student(conn, student_id)
    rule = rule_row or latest_rule(conn, student["receiving_school"],
                                   student["direction"])
    rv = rule["rule_version"]

    # 1. validate existing offsets against the rule currently in force.
    cond_map = {r["cond_seq"]: dict(r) for r in _conditions(conn, rv)}
    allowed = {}
    for r in _allowed(conn, rv):
        allowed.setdefault(r["cond_seq"], set()).add(r["school_id"])
    for off in conn.execute(
        "SELECT * FROM offsets WHERE student_id=? AND status!='REVOKED'",
        (student_id,),
    ).fetchall():
        if off["status"] == "FROZEN":
            continue  # certified actual usage is never released
        cond = cond_map.get(off["cond_seq"])
        source_school = conn.execute(
            "SELECT school_id FROM courses WHERE course_id=?",
            (off["source_course_id"],),
        ).fetchone()["school_id"]
        # every unit behind the offset must still be backed by an active,
        # attested competency fact (appeals can withdraw false facts)
        dead_unit = conn.execute(
            """SELECT 1 FROM offset_units ou
               JOIN quota_units qu ON qu.unit_id=ou.unit_id
               JOIN competency_facts cf ON cf.fact_id=qu.fact_id
               WHERE ou.offset_id=? AND (cf.active=0 OR cf.attested=0)
               LIMIT 1""",
            (off["offset_id"],),
        ).fetchone()
        still_ok = (
            cond is not None
            and cond["competency"] == off["competency"]
            and source_school in allowed.get(off["cond_seq"], set())
            and dead_unit is None
        )
        if not still_ok:
            if off["status"] == "CONFIRMED":
                conn.execute(
                    "UPDATE offsets SET status='REVOKED' WHERE offset_id=?",
                    (off["offset_id"],),
                )
                conn.execute(
                    """UPDATE quota_units SET status='FREE'
                       WHERE unit_id IN (
                           SELECT unit_id FROM offset_units WHERE offset_id=?)""",
                    (off["offset_id"],),
                )
        # PROPOSED offsets are always recomputed in the cleanup below.

    # 2. drop every PROPOSED/REVOKED row: fixed offset IDs identify the
    #    *current* offset; historical states are preserved in attestation
    #    hashes and the appeal/certification records.
    stale = [
        r["offset_id"]
        for r in conn.execute(
            "SELECT offset_id FROM offsets WHERE student_id=? "
            "AND status IN ('PROPOSED','REVOKED')",
            (student_id,),
        ).fetchall()
    ]
    if stale:
        conn.executemany(
            "DELETE FROM offset_units WHERE offset_id=?",
            [(o,) for o in stale],
        )
        conn.executemany("DELETE FROM offsets WHERE offset_id=?",
                         [(o,) for o in stale])
        conn.execute(
            """UPDATE quota_units SET status='FREE'
               WHERE student_id=? AND status='PROPOSED'""",
            (student_id,),
        )

    # 3. mark current evidence gaps for FROZEN offsets (history retained).
    conn.execute("DELETE FROM evidence_gaps WHERE student_id=?", (student_id,))
    for off in conn.execute(
        "SELECT * FROM offsets WHERE student_id=? AND status='FROZEN'",
        (student_id,),
    ).fetchall():
        cond = cond_map.get(off["cond_seq"])
        source_school = conn.execute(
            "SELECT school_id FROM courses WHERE course_id=?",
            (off["source_course_id"],),
        ).fetchone()["school_id"]
        dead_unit = conn.execute(
            """SELECT 1 FROM offset_units ou
               JOIN quota_units qu ON qu.unit_id=ou.unit_id
               JOIN competency_facts cf ON cf.fact_id=qu.fact_id
               WHERE ou.offset_id=? AND (cf.active=0 OR cf.attested=0)
               LIMIT 1""",
            (off["offset_id"],),
        ).fetchone()
        gap_ok = (
            cond is not None
            and cond["competency"] == off["competency"]
            and source_school in allowed.get(off["cond_seq"], set())
            and dead_unit is None
        )
        if not gap_ok:
            conn.execute(
                """INSERT INTO evidence_gaps
                       (student_id, rule_version, cond_seq, note, marked_at)
                   VALUES (?,?,?,?,?)""",
                (student_id, rv, off["cond_seq"],
                 f"frozen offset {off['offset_id']} no longer supported by "
                 f"rule v{rv} or its evidence was withdrawn; certified "
                 "result retained", now_iso()),
            )

    # 4. pure-engine allocation over current snapshots.
    free_rows = _free_unit_rows(conn, student_id)
    pinned = _pinned_offsets(conn, student_id)
    specs = engine.build_conditions(
        rv,
        [dict(r) for r in _conditions(conn, rv)],
        [dict(r) for r in _allowed(conn, rv)],
        free_rows,
        _whole_course_proof_rows(conn, student_id, rv),
        pinned,
    )
    plan = engine.allocate(rv, specs, pinned, len(free_rows))
    result = plan.as_dict()

    # 5. persist new PROPOSED offsets and mark their slots PROPOSED.
    for prop in result["proposed_offsets"]:
        conn.execute(
            """INSERT INTO offsets (offset_id, student_id, rule_version,
                  cond_seq, kind, source_course_id, competency, half_units,
                  status, created_at)
               VALUES (?,?,?,?,?,?,?,?, 'PROPOSED', ?)""",
            (prop["offset_id"], student_id, rv, prop["cond_seq"],
             prop["kind"], prop["source_course_id"], prop["competency"],
             prop["half_units"], now_iso()),
        )
        conn.executemany(
            "INSERT INTO offset_units (offset_id, unit_id) VALUES (?,?)",
            [(prop["offset_id"], uid) for uid in prop["unit_ids"]],
        )
        conn.executemany(
            "UPDATE quota_units SET status='PROPOSED' WHERE unit_id=?",
            [(uid,) for uid in prop["unit_ids"]],
        )

    result["student_id"] = student_id
    result["certified"] = _certified(conn, student_id)
    return result


# ---------------------------------------------------------------------------
# endpoints
# ---------------------------------------------------------------------------

def submit_records(conn: sqlite3.Connection, school: sqlite3.Row,
                   body: dict) -> dict:
    """Origin school submits courses, actual assessment results and facts."""
    if not school["is_origin"]:
        raise ServiceError(403, "forbidden",
                           "only the origin school may submit actual records")
    student_id = body["student_id"]
    student = _student(conn, student_id)
    if student["origin_school"] != school["school_id"]:
        raise ServiceError(403, "forbidden", "student belongs to another school")
    if _certified(conn, student_id):
        raise ServiceError(409, "already_certified",
                           "records are certified; use /appeal for corrections")

    now = now_iso()
    submitted_course_ids = set()
    for course in body.get("courses", []):
        submitted_course_ids.add(course["course_id"])
        total = sum(int(i["half_units"]) for i in course["items"])
        if total != int(course["total_half_units"]):
            raise ServiceError(
                422, "credit_mismatch",
                f"course {course['course_id']}: item half_units {total} != "
                f"course total {course['total_half_units']}",
            )
        conn.execute(
            """INSERT INTO courses (course_id, school_id, name, term, stage,
                  total_half_units)
               VALUES (?,?,?,?,?,?)
               ON CONFLICT(course_id) DO UPDATE SET
                 name=excluded.name, term=excluded.term,
                 stage=excluded.stage, total_half_units=excluded.total_half_units""",
            (course["course_id"], school["school_id"], course["name"],
             course["term"], course["stage"], total),
        )
        for item in course["items"]:
            conn.execute(
                """INSERT INTO assessment_items
                       (course_id, item_code, name, half_units)
                   VALUES (?,?,?,?)
                   ON CONFLICT(course_id, item_code) DO UPDATE SET
                     name=excluded.name, half_units=excluded.half_units""",
                (course["course_id"], item["item_code"], item["name"],
                 int(item["half_units"])),
            )

    # actual assessment results; attested facts cannot be silently rewritten
    for res in body.get("results", []):
        existing = conn.execute(
            """SELECT grade, passed FROM student_item_results
               WHERE student_id=? AND course_id=? AND item_code=?""",
            (student_id, res["course_id"], res["item_code"]),
        ).fetchone()
        if existing is not None and (
            existing["grade"] != res["grade"]
            or bool(existing["passed"]) != bool(res["passed"])
        ):
            raise ServiceError(
                409, "fact_locked",
                f"result {res['course_id']}/{res['item_code']} is locked by "
                "origin attestation; correct it through /appeal",
            )
        conn.execute(
            """INSERT INTO student_item_results
                   (student_id, course_id, item_code, grade, passed, updated_at)
               VALUES (?,?,?,?,?,?)
               ON CONFLICT(student_id, course_id, item_code) DO UPDATE SET
                 grade=excluded.grade, passed=excluded.passed,
                 updated_at=excluded.updated_at""",
            (student_id, res["course_id"], res["item_code"],
             res["grade"], 1 if res["passed"] else 0, now),
        )

    # competency facts -> 0.5 quota slots
    for fact in body.get("competency_facts", []):
        if fact["course_id"] not in submitted_course_ids and not conn.execute(
            "SELECT 1 FROM courses WHERE course_id=?", (fact["course_id"],)
        ).fetchone():
            raise ServiceError(422, "unknown_course", fact["course_id"])
        row = conn.execute(
            "SELECT fact_id, active, attested FROM competency_facts "
            "WHERE student_id=? AND course_id=? AND competency=?",
            (student_id, fact["course_id"], fact["competency"]),
        ).fetchone()
        fact_id = security.new_id("FACT") if row is None else row["fact_id"]
        conn.execute(
            """INSERT INTO competency_facts (fact_id, student_id, course_id,
                   competency, half_units, active, attested, attested_at,
                   created_at)
               VALUES (?,?,?,?,?,1,1,?,?)
               ON CONFLICT(student_id, course_id, competency) DO UPDATE SET
                 half_units=excluded.half_units, active=1, attested=1,
                 attested_at=excluded.attested_at""",
            (fact_id, student_id, fact["course_id"], fact["competency"],
             int(fact["half_units"]), now, now),
        )
        _ensure_units(conn, student_id, fact_id, fact["course_id"],
                      fact["competency"], int(fact["half_units"]), now)

    for proof in body.get("course_proofs", []):
        conn.execute(
            """INSERT INTO course_proofs (proof_id, student_id, course_id,
                   competency, whole_course, half_units, active, attested,
                   attested_at, created_at)
               VALUES (?,?,?,?,?,?,1,1,?,?)""",
            (security.new_id("PROOF"), student_id, proof["course_id"],
             proof["competency"], 1 if proof.get("whole_course") else 0,
             int(proof["half_units"]), now, now),
        )

    # origin sign-off locks the actual grades and competency facts
    lock = conn.execute(
        "SELECT 1 FROM attestations WHERE student_id=? AND kind='ORIGIN_LOCK'",
        (student_id,),
    ).fetchone()
    if lock is None:
        conn.execute(
            """INSERT INTO attestations (attestation_id, student_id,
                   school_id, kind, scope_json, fact_hash, created_at)
               VALUES (?,?,?, 'ORIGIN_LOCK', ?, ?, ?)""",
            (security.new_id("ATT"), student_id, school["school_id"],
             json.dumps({"courses": sorted(submitted_course_ids)}),
             _origin_fact_hash(conn, student_id), now),
        )

    return {"status": "submitted", "student_id": student_id,
            "origin_fact_hash": _origin_fact_hash(conn, student_id)}


def _ensure_units(conn, student_id, fact_id, course_id, competency,
                  half_units, now):
    have = conn.execute(
        "SELECT COUNT(*) n FROM quota_units WHERE student_id=? AND course_id=?",
        (student_id, course_id),
    ).fetchone()["n"]
    for seq in range(have, half_units):
        conn.execute(
            """INSERT INTO quota_units (unit_id, student_id, course_id,
                   seq_in_course, fact_id, competency, status, created_at)
               VALUES (?,?,?,?,?,?,'FREE',?)""",
            (f"U-{student_id}-{course_id}-{seq:02d}", student_id, course_id,
             seq, fact_id, competency, now),
        )


def publish_rule(conn: sqlite3.Connection, school: sqlite3.Row,
                 body: dict, raw_body: bytes) -> dict:
    """Install a new mutually-signed rule version; re-check affected students."""
    rv = int(body["rule_version"])
    if conn.execute("SELECT 1 FROM rule_versions WHERE rule_version=?",
                    (rv,)).fetchone():
        raise ServiceError(409, "rule_exists", f"rule_version {rv} exists")
    receiving = _school(conn, body["receiving_school"])
    if not receiving["is_receiving"]:
        raise ServiceError(422, "bad_school", "receiving_school is not a receiver")
    origin = _school(conn, body["origin_school"])
    if not origin["is_origin"]:
        raise ServiceError(422, "bad_school", "origin_school is not an origin")

    # counter signatures: both schools must sign. The requester's signature
    # covers the received envelope (raw_body); the other school's counter
    # signature covers the same payload *without* the counter_signatures
    # field (the canonical rule document).
    counters = body.get("counter_signatures", {})
    other_sid = (
        origin["school_id"]
        if school["school_id"] == receiving["school_id"]
        else receiving["school_id"]
    )
    canonical_body = canonical_json(
        {k: v for k, v in body.items()
         if not k.startswith(("_", "X-")) and k != "counter_signatures"}
    )
    required_sigs = {school["school_id"]: body["_request_signature"]}
    required_sigs[other_sid] = counters.get(other_sid)
    for sid, sig in required_sigs.items():
        if not sig:
            raise ServiceError(403, "missing_signature",
                               f"signature of {sid} required")
        signer = _school(conn, sid)
        if sid == school["school_id"]:
            ok = security.verify_signature(
                signer["hmac_key"], sig, "POST", "/rules", sid,
                body["X-Timestamp"], body["X-Nonce"], raw_body)
        else:
            ok = security.verify_signature(
                signer["hmac_key"], sig, "POST", "/rules", sid,
                body["X-Timestamp"], body["X-Nonce"], canonical_body)
        if not ok:
            raise ServiceError(403, "bad_signature",
                               f"signature of {sid} invalid")

    now = now_iso()
    stored_body = {k: v for k, v in body.items()
                   if not k.startswith(("_", "X-"))
                   and k != "counter_signatures"}
    conn.execute(
        """INSERT INTO rule_versions (rule_version, direction, school_id,
               effective_at, body_json, body_hash, created_at)
           VALUES (?,?,?,?,?,?,?)""",
        (rv, body["direction"], receiving["school_id"], body["effective_at"],
         json.dumps(stored_body, ensure_ascii=False),
         sha256_hex(canonical_json(stored_body)), now),
    )
    for sid, sig in required_sigs.items():
        conn.execute(
            "INSERT INTO rule_signatures (rule_version, school_id, sig) "
            "VALUES (?,?,?)", (rv, sid, sig),
        )
    for seq, cond in enumerate(body["conditions"]):
        conn.execute(
            """INSERT INTO conditions (rule_version, cond_seq, cond_id,
                   competency, required_half_units)
               VALUES (?,?,?,?,?)""",
            (rv, seq, cond["cond_id"], cond["competency"],
             int(cond["required_half_units"])),
        )
        for sid in cond["allowed_schools"]:
            _school(conn, sid)
            conn.execute(
                """INSERT INTO condition_allowed_schools
                       (rule_version, cond_seq, school_id) VALUES (?,?,?)""",
                (rv, seq, sid),
            )

    # re-check every uncertified student of this direction against the rule
    rechecks = []
    if body["effective_at"] <= now:
        students = conn.execute(
            "SELECT student_id FROM students WHERE direction=? AND receiving_school=?",
            (body["direction"], receiving["school_id"]),
        ).fetchall()
        rule_row = conn.execute(
            "SELECT * FROM rule_versions WHERE rule_version=?", (rv,)
        ).fetchone()
        for s in students:
            if _certified(conn, s["student_id"]):
                continue
            rechecks.append(
                run_allocation(conn, s["student_id"], rule_row)
            )
    return {"status": "rule_published", "rule_version": rv,
            "rechecked": [r["student_id"] for r in rechecks]}


def precheck(conn: sqlite3.Connection, school: sqlite3.Row,
             body: dict) -> dict:
    student = _student(conn, body["student_id"])
    if school["school_id"] not in (student["origin_school"],
                                   student["receiving_school"]):
        raise ServiceError(403, "forbidden", "not a party of this exchange")
    if not conn.execute(
        "SELECT 1 FROM attestations WHERE student_id=? AND kind='ORIGIN_LOCK'",
        (student["student_id"],),
    ).fetchone():
        raise ServiceError(409, "no_origin_lock",
                           "origin school must attest actual records first")
    plan = run_allocation(conn, student["student_id"])
    plan["stage"] = "PRECHECK"
    return plan


def attest(conn: sqlite3.Connection, school: sqlite3.Row,
           body: dict) -> dict:
    student = _student(conn, body["student_id"])
    kind = body["kind"]
    now = now_iso()

    if kind == "ORIGIN_LOCK":
        if school["school_id"] != student["origin_school"] or not school["is_origin"]:
            raise ServiceError(403, "forbidden",
                               "ORIGIN_LOCK requires the origin school")
        existing = conn.execute(
            "SELECT fact_hash FROM attestations WHERE student_id=? "
            "AND kind='ORIGIN_LOCK'", (student["student_id"],),
        ).fetchone()
        fact_hash = _origin_fact_hash(conn, student["student_id"])
        if existing is None:
            conn.execute(
                """INSERT INTO attestations (attestation_id, student_id,
                       school_id, kind, scope_json, fact_hash, created_at)
                   VALUES (?,?,?, 'ORIGIN_LOCK', ?, ?, ?)""",
                (security.new_id("ATT"), student["student_id"],
                 school["school_id"], json.dumps({}), fact_hash, now),
            )
        elif existing["fact_hash"] != fact_hash:
            raise ServiceError(409, "fact_drift",
                               "attested facts changed; use /appeal first")
        conn.execute(
            "UPDATE competency_facts SET attested=1, attested_at=? "
            "WHERE student_id=? AND active=1", (now, student["student_id"]))
        conn.execute(
            "UPDATE course_proofs SET attested=1, attested_at=? "
            "WHERE student_id=? AND active=1", (now, student["student_id"]))
        return {"status": "attested", "kind": kind,
                "fact_hash": fact_hash}

    if kind == "RECEIVING_LOCK":
        if (school["school_id"] != student["receiving_school"]
                or not school["is_receiving"]):
            raise ServiceError(403, "forbidden",
                               "RECEIVING_LOCK requires the receiving school")
        if not conn.execute(
            "SELECT 1 FROM attestations WHERE student_id=? AND kind='ORIGIN_LOCK'",
            (student["student_id"],),
        ).fetchone():
            raise ServiceError(409, "no_origin_lock",
                               "cannot lock offsets before origin sign-off")
        plan = run_allocation(conn, student["student_id"])
        rv = plan["rule_version"]
        proposed = conn.execute(
            "SELECT * FROM offsets WHERE student_id=? AND status='PROPOSED'",
            (student["student_id"],),
        ).fetchall()
        active = conn.execute(
            "SELECT * FROM offsets WHERE student_id=? "
            "AND status IN ('PROPOSED','CONFIRMED')",
            (student["student_id"],),
        ).fetchall()
        if not active:
            raise ServiceError(409, "nothing_to_attest",
                               "no offsets exist under the current rule")
        fact_hash = _receiving_fact_hash(conn, student["student_id"], rv)
        conn.execute(
            """INSERT INTO attestations (attestation_id, student_id,
                   school_id, kind, scope_json, fact_hash, created_at)
               VALUES (?,?,?, 'RECEIVING_LOCK', ?, ?, ?)""",
            (security.new_id("ATT"), student["student_id"],
             school["school_id"],
             json.dumps({"rule_version": rv,
                         "offset_ids": [r["offset_id"] for r in active]}),
             fact_hash, now),
        )
        for off in proposed:
            conn.execute(
                "UPDATE offsets SET status='CONFIRMED', attested_at=? "
                "WHERE offset_id=?", (now, off["offset_id"]))
            conn.execute(
                "UPDATE quota_units SET status='CONSUMED' WHERE unit_id IN "
                "(SELECT unit_id FROM offset_units WHERE offset_id=?)",
                (off["offset_id"],),
            )
        return {"status": "attested", "kind": kind, "rule_version": rv,
                "confirmed": [r["offset_id"] for r in proposed],
                "retained": [r["offset_id"] for r in active
                             if r["status"] == "CONFIRMED"],
                "fact_hash": fact_hash}

    raise ServiceError(422, "bad_kind", kind)


def certify(conn: sqlite3.Connection, school: sqlite3.Row,
            body: dict) -> dict:
    student = _student(conn, body["student_id"])
    if school["school_id"] != student["receiving_school"]:
        raise ServiceError(403, "forbidden", "only receiving school certifies")
    if not conn.execute(
        "SELECT 1 FROM attestations WHERE student_id=? AND kind='ORIGIN_LOCK'",
        (student["student_id"],),
    ).fetchone():
        raise ServiceError(409, "no_origin_lock",
                           "cannot graduate without origin sign-off")
    if not conn.execute(
        "SELECT 1 FROM attestations WHERE student_id=? AND kind='RECEIVING_LOCK'",
        (student["student_id"],),
    ).fetchone():
        raise ServiceError(409, "no_receiving_lock",
                           "cannot graduate without receiving sign-off")
    if _certified(conn, student["student_id"]):
        raise ServiceError(409, "already_certified", "certificate exists")

    plan = run_allocation(conn, student["student_id"])
    if plan["gaps"]:
        raise ServiceError(
            409, "unmet_conditions",
            "graduation refused: conditions still missing",
        )

    now = now_iso()
    cert_id = security.new_id("CERT")
    basis = _receiving_fact_hash(conn, student["student_id"],
                                 plan["rule_version"])
    conn.execute(
        """INSERT INTO certifications (cert_id, student_id, rule_version,
               granted_at, basis_hash) VALUES (?,?,?,?,?)""",
        (cert_id, student["student_id"], plan["rule_version"], now, basis),
    )
    consumed = conn.execute(
        """SELECT u.unit_id, ou.offset_id FROM quota_units u
           JOIN offset_units ou ON u.unit_id=ou.unit_id
           WHERE u.student_id=? AND u.status='CONSUMED'""",
        (student["student_id"],),
    ).fetchall()
    for r in consumed:
        conn.execute(
            "UPDATE quota_units SET status='FROZEN' WHERE unit_id=?",
            (r["unit_id"],),
        )
        conn.execute("UPDATE offsets SET status='FROZEN' WHERE offset_id=?",
                     (r["offset_id"],))
        conn.execute(
            "INSERT INTO frozen_units (cert_id, unit_id, offset_id) "
            "VALUES (?,?,?)", (cert_id, r["unit_id"], r["offset_id"]),
        )
    return {"status": "certified", "cert_id": cert_id,
            "rule_version": plan["rule_version"], "basis_hash": basis,
            "frozen_half_units": len(consumed)}


def appeal(conn: sqlite3.Connection, school: sqlite3.Row,
           body: dict) -> dict:
    """Origin-side appeals; re-audits the uncertified remainder only."""
    student = _student(conn, body["student_id"])
    if school["school_id"] != student["origin_school"] or not school["is_origin"]:
        raise ServiceError(403, "forbidden",
                           "appeals against actual facts need the origin school")
    kind = body["kind"]
    now = now_iso()
    certified = _certified(conn, student["student_id"])
    appeal_id = security.new_id("APL")

    def guard_free(unit_ids):
        if certified:
            placeholders = ",".join("?" * len(unit_ids))
            frozen = conn.execute(
                f"SELECT unit_id FROM quota_units WHERE unit_id IN "
                f"({placeholders}) AND status='FROZEN'", unit_ids,
            ).fetchall()
            if frozen:
                raise ServiceError(
                    409, "frozen_usage",
                    "certified usage cannot be released: "
                    + ",".join(r["unit_id"] for r in frozen),
                )

    if kind == "CORRECT_ITEM":
        course_id = body["course_id"]
        item_code = body["item_code"]
        n_items = conn.execute(
            "SELECT COUNT(*) n FROM assessment_items WHERE course_id=?",
            (course_id,),
        ).fetchone()["n"]
        if n_items != 2:
            raise ServiceError(
                422, "appeal_scope",
                "item correction applies to courses with exactly two "
                f"assessment items (found {n_items})",
            )
        if not conn.execute(
            "SELECT 1 FROM assessment_items WHERE course_id=? AND item_code=?",
            (course_id, item_code),
        ).fetchone():
            raise ServiceError(404, "unknown_item", item_code)
        units = [
            r["unit_id"] for r in conn.execute(
                "SELECT unit_id FROM quota_units WHERE student_id=? AND course_id=?",
                (student["student_id"], course_id),
            ).fetchall()
        ]
        guard_free(units)
        conn.execute(
            """UPDATE student_item_results SET grade=?, passed=?, updated_at=?
               WHERE student_id=? AND course_id=? AND item_code=?""",
            (body["new_grade"], 1 if body["new_passed"] else 0, now,
             student["student_id"], course_id, item_code),
        )
        # facts follow the corrected grade
        if not body["new_passed"]:
            conn.execute(
                "UPDATE competency_facts SET active=0 WHERE student_id=? "
                "AND course_id=?", (student["student_id"], course_id))
            conn.execute(
                "UPDATE quota_units SET status='INACTIVE' "
                "WHERE student_id=? AND course_id=? AND status!='FROZEN'",
                (student["student_id"], course_id))
            for r in conn.execute(
                "SELECT offset_id FROM offset_units WHERE unit_id IN "
                "(SELECT unit_id FROM quota_units WHERE student_id=? AND course_id=?)",
                (student["student_id"], course_id),
            ).fetchall():
                _revoke_uncertified_offset(conn, r["offset_id"])
        else:
            conn.execute(
                "UPDATE competency_facts SET active=1, attested=1, attested_at=? "
                "WHERE student_id=? AND course_id=?",
                (now, student["student_id"], course_id))
            conn.execute(
                "UPDATE quota_units SET status='FREE' "
                "WHERE student_id=? AND course_id=? AND status='INACTIVE'",
                (student["student_id"], course_id))

    elif kind == "REMOVE_FACT":
        fact = conn.execute(
            "SELECT * FROM competency_facts WHERE fact_id=?", (body["fact_id"],)
        ).fetchone()
        if fact is None or fact["student_id"] != student["student_id"]:
            raise ServiceError(404, "unknown_fact", body["fact_id"])
        units = [
            r["unit_id"] for r in conn.execute(
                "SELECT unit_id FROM quota_units WHERE fact_id=?",
                (body["fact_id"],),
            ).fetchall()
        ]
        guard_free(units)
        conn.execute(
            "UPDATE competency_facts SET active=0 WHERE fact_id=?",
            (body["fact_id"],))
        conn.execute(
            "UPDATE quota_units SET status='INACTIVE' WHERE fact_id=? "
            "AND status!='FROZEN'", (body["fact_id"],))
        for r in conn.execute(
            "SELECT DISTINCT offset_id FROM offset_units WHERE unit_id IN "
            "(SELECT unit_id FROM quota_units WHERE fact_id=?)",
            (body["fact_id"],),
        ).fetchall():
            _revoke_uncertified_offset(conn, r["offset_id"])

    elif kind == "ADD_PROOF":
        course = _require(
            conn, "SELECT * FROM courses WHERE course_id=?",
            (body["course_id"],))
        conn.execute(
            """INSERT INTO course_proofs (proof_id, student_id, course_id,
                   competency, whole_course, half_units, active, attested,
                   attested_at, created_at)
               VALUES (?,?,?,?,?,?,1,1,?,?)""",
            (security.new_id("PROOF"), student["student_id"],
             body["course_id"], body["competency"],
             1 if body.get("whole_course") else 0,
             int(body.get("half_units", course["total_half_units"])),
             now, now),
        )
    else:
        raise ServiceError(422, "bad_appeal_kind", kind)

    conn.execute(
        """INSERT INTO appeals (appeal_id, student_id, kind, payload_json,
               school_id, created_at) VALUES (?,?,?,?,?,?)""",
        (appeal_id, student["student_id"], kind,
         json.dumps({k: v for k, v in body.items() if not k.startswith("_")},
                    ensure_ascii=False),
         school["school_id"], now),
    )

    # re-audit only what is not certified; frozen evidence gaps get flagged
    plan = None if certified else run_allocation(conn, student["student_id"])
    if certified:
        rule = latest_rule(conn, student["receiving_school"],
                           student["direction"])
        _mark_frozen_gaps(conn, student["student_id"], rule["rule_version"])
    return {"status": "appeal_recorded", "appeal_id": appeal_id, "kind": kind,
            "reallocation": plan}


def _revoke_uncertified_offset(conn, offset_id):
    row = conn.execute("SELECT status FROM offsets WHERE offset_id=?",
                       (offset_id,)).fetchone()
    if row is None or row["status"] == "FROZEN":
        return
    conn.execute("UPDATE offsets SET status='REVOKED' WHERE offset_id=?",
                 (offset_id,))
    conn.execute(
        "UPDATE quota_units SET status='FREE' WHERE unit_id IN "
        "(SELECT unit_id FROM offset_units WHERE offset_id=?) "
        "AND status!='FROZEN'", (offset_id,))


def _mark_frozen_gaps(conn, student_id, rv):
    cond_map = {r["cond_seq"]: dict(r) for r in _conditions(conn, rv)}
    allowed = {}
    for r in _allowed(conn, rv):
        allowed.setdefault(r["cond_seq"], set()).add(r["school_id"])
    conn.execute("DELETE FROM evidence_gaps WHERE student_id=?", (student_id,))
    for off in conn.execute(
        "SELECT * FROM offsets WHERE student_id=? AND status='FROZEN'",
        (student_id,),
    ).fetchall():
        cond = cond_map.get(off["cond_seq"])
        source_school = conn.execute(
            "SELECT school_id FROM courses WHERE course_id=?",
            (off["source_course_id"],),
        ).fetchone()["school_id"]
        dead_unit = conn.execute(
            """SELECT 1 FROM offset_units ou
               JOIN quota_units qu ON qu.unit_id=ou.unit_id
               JOIN competency_facts cf ON cf.fact_id=qu.fact_id
               WHERE ou.offset_id=? AND (cf.active=0 OR cf.attested=0)
               LIMIT 1""",
            (off["offset_id"],),
        ).fetchone()
        ok = (cond is not None and cond["competency"] == off["competency"]
              and source_school in allowed.get(off["cond_seq"], set())
              and dead_unit is None)
        if not ok:
            conn.execute(
                """INSERT INTO evidence_gaps (student_id, rule_version,
                       cond_seq, note, marked_at) VALUES (?,?,?,?,?)""",
                (student_id, rv, off["cond_seq"],
                 f"frozen offset {off['offset_id']} lacks current evidence; "
                 "certified result retained", now_iso()),
            )


def student_report(conn: sqlite3.Connection, school: sqlite3.Row,
                   student_id: str) -> dict:
    student = _student(conn, student_id)
    if school["school_id"] not in (student["origin_school"],
                                   student["receiving_school"]):
        raise ServiceError(403, "forbidden", "not a party of this exchange")
    rule = latest_rule(conn, student["receiving_school"], student["direction"])
    plan = run_allocation(conn, student_id)
    cert = conn.execute(
        "SELECT * FROM certifications WHERE student_id=?", (student_id,)
    ).fetchone()
    return {
        "student_id": student_id,
        "direction": student["direction"],
        "origin_school": student["origin_school"],
        "receiving_school": student["receiving_school"],
        "rule_version": rule["rule_version"],
        "certified": cert is not None,
        "certificate": dict(cert) if cert else None,
        "attestations": [
            dict(r) for r in conn.execute(
                "SELECT attestation_id, school_id, kind, fact_hash, created_at "
                "FROM attestations WHERE student_id=? ORDER BY created_at",
                (student_id,),
            )
        ],
        "allocation": plan,
        "quota_units": [
            dict(r) for r in conn.execute(
                """SELECT u.unit_id, u.course_id, u.seq_in_course,
                          u.competency, u.status,
                          (SELECT offset_id FROM offset_units ou
                           WHERE ou.unit_id=u.unit_id) AS offset_id
                   FROM quota_units u WHERE u.student_id=?
                   ORDER BY u.course_id, u.seq_in_course""",
                (student_id,),
            )
        ],
        "evidence_gaps": [
            dict(r) for r in conn.execute(
                "SELECT * FROM evidence_gaps WHERE student_id=?", (student_id,))
        ],
        "appeals": [
            dict(r) for r in conn.execute(
                "SELECT * FROM appeals WHERE student_id=? ORDER BY created_at",
                (student_id,))
        ],
    }
