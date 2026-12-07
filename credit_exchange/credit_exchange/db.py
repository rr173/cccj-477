"""SQLite schema and connection management.

Amounts are stored in *half units*: one half unit == 0.5 credit, so every
credit amount is an integer and credit consumption is aligned to 0.5.
"""
from __future__ import annotations

import sqlite3
from pathlib import Path

SCHEMA = """
PRAGMA foreign_keys = ON;

CREATE TABLE IF NOT EXISTS schools (
    school_id   TEXT PRIMARY KEY,
    name        TEXT NOT NULL,
    hmac_key    TEXT NOT NULL,           -- shared secret used for request signing
    is_origin   INTEGER NOT NULL DEFAULT 0,
    is_receiving INTEGER NOT NULL DEFAULT 0,
    created_at  TEXT NOT NULL
);

CREATE TABLE IF NOT EXISTS nonces (
    school_id   TEXT NOT NULL REFERENCES schools(school_id),
    nonce       TEXT NOT NULL,
    seen_at     TEXT NOT NULL,
    PRIMARY KEY (school_id, nonce)
);

CREATE TABLE IF NOT EXISTS students (
    student_id  TEXT PRIMARY KEY,
    direction   TEXT NOT NULL,
    origin_school    TEXT NOT NULL REFERENCES schools(school_id),
    receiving_school TEXT NOT NULL REFERENCES schools(school_id),
    created_at  TEXT NOT NULL
);

CREATE TABLE IF NOT EXISTS courses (
    course_id   TEXT PRIMARY KEY,
    school_id   TEXT NOT NULL REFERENCES schools(school_id),
    name        TEXT NOT NULL,
    term        TEXT NOT NULL,           -- 开课学期
    stage       TEXT NOT NULL,           -- 学段
    total_half_units INTEGER NOT NULL CHECK (total_half_units > 0)
);

CREATE TABLE IF NOT EXISTS assessment_items (
    course_id   TEXT NOT NULL REFERENCES courses(course_id),
    item_code   TEXT NOT NULL,
    name        TEXT NOT NULL,
    half_units  INTEGER NOT NULL CHECK (half_units >= 0),
    PRIMARY KEY (course_id, item_code)
);

CREATE TABLE IF NOT EXISTS student_item_results (
    student_id  TEXT NOT NULL REFERENCES students(student_id),
    course_id   TEXT NOT NULL REFERENCES courses(course_id),
    item_code   TEXT NOT NULL,
    grade       TEXT NOT NULL,
    passed      INTEGER NOT NULL CHECK (passed IN (0, 1)),
    updated_at  TEXT NOT NULL,
    PRIMARY KEY (student_id, course_id, item_code)
);

CREATE TABLE IF NOT EXISTS competency_facts (
    fact_id     TEXT PRIMARY KEY,
    student_id  TEXT NOT NULL REFERENCES students(student_id),
    course_id   TEXT NOT NULL REFERENCES courses(course_id),
    competency  TEXT NOT NULL,
    half_units  INTEGER NOT NULL CHECK (half_units >= 0),
    active      INTEGER NOT NULL DEFAULT 1 CHECK (active IN (0, 1)),
    attested    INTEGER NOT NULL DEFAULT 0 CHECK (attested IN (0, 1)),
    attested_at TEXT,
    created_at  TEXT NOT NULL,
    UNIQUE (student_id, course_id, competency)
);

CREATE TABLE IF NOT EXISTS course_proofs (
    proof_id    TEXT PRIMARY KEY,
    student_id  TEXT NOT NULL REFERENCES students(student_id),
    course_id   TEXT NOT NULL REFERENCES courses(course_id),
    competency  TEXT NOT NULL,
    whole_course INTEGER NOT NULL DEFAULT 0 CHECK (whole_course IN (0, 1)),
    half_units  INTEGER NOT NULL CHECK (half_units >= 0),
    active      INTEGER NOT NULL DEFAULT 1 CHECK (active IN (0, 1)),
    attested    INTEGER NOT NULL DEFAULT 0 CHECK (attested IN (0, 1)),
    attested_at TEXT,
    created_at  TEXT NOT NULL
);

CREATE TABLE IF NOT EXISTS rule_versions (
    rule_version INTEGER PRIMARY KEY,
    direction    TEXT NOT NULL,
    school_id    TEXT NOT NULL REFERENCES schools(school_id),  -- receiving school
    effective_at TEXT NOT NULL,
    body_json    TEXT NOT NULL,
    body_hash    TEXT NOT NULL,
    created_at   TEXT NOT NULL
);

CREATE TABLE IF NOT EXISTS rule_signatures (
    rule_version INTEGER NOT NULL REFERENCES rule_versions(rule_version),
    school_id    TEXT NOT NULL REFERENCES schools(school_id),
    sig          TEXT NOT NULL,
    PRIMARY KEY (rule_version, school_id)
);

CREATE TABLE IF NOT EXISTS conditions (
    rule_version INTEGER NOT NULL REFERENCES rule_versions(rule_version),
    cond_seq     INTEGER NOT NULL,       -- priority ordering: 0 = highest
    cond_id      TEXT NOT NULL,
    competency   TEXT NOT NULL,
    required_half_units INTEGER NOT NULL,
    PRIMARY KEY (rule_version, cond_seq),
    UNIQUE (rule_version, cond_id)
);

CREATE TABLE IF NOT EXISTS condition_allowed_schools (
    rule_version INTEGER NOT NULL,
    cond_seq     INTEGER NOT NULL,
    school_id    TEXT NOT NULL REFERENCES schools(school_id),
    PRIMARY KEY (rule_version, cond_seq, school_id),
    FOREIGN KEY (rule_version, cond_seq) REFERENCES conditions(rule_version, cond_seq)
);

CREATE TABLE IF NOT EXISTS attestations (
    attestation_id TEXT PRIMARY KEY,
    student_id  TEXT NOT NULL REFERENCES students(student_id),
    school_id   TEXT NOT NULL REFERENCES schools(school_id),
    kind        TEXT NOT NULL CHECK (kind IN ('ORIGIN_LOCK', 'RECEIVING_LOCK')),
    scope_json  TEXT NOT NULL,
    fact_hash   TEXT NOT NULL,
    created_at  TEXT NOT NULL
);

CREATE TABLE IF NOT EXISTS quota_units (
    unit_id     TEXT PRIMARY KEY,
    student_id  TEXT NOT NULL REFERENCES students(student_id),
    course_id   TEXT NOT NULL REFERENCES courses(course_id),
    seq_in_course INTEGER NOT NULL,       -- 0-based 0.5 slot inside the course
    fact_id     TEXT REFERENCES competency_facts(fact_id),
    competency  TEXT NOT NULL,
    status      TEXT NOT NULL CHECK (status IN ('FREE', 'PROPOSED', 'CONSUMED', 'FROZEN', 'INACTIVE')),
    created_at  TEXT NOT NULL,
    UNIQUE (student_id, course_id, seq_in_course)
);

CREATE TABLE IF NOT EXISTS offsets (
    offset_id   TEXT PRIMARY KEY,
    student_id  TEXT NOT NULL REFERENCES students(student_id),
    rule_version INTEGER NOT NULL,
    cond_seq    INTEGER NOT NULL,
    kind        TEXT NOT NULL CHECK (kind IN ('CREDITS', 'COURSE')),
    source_course_id TEXT NOT NULL REFERENCES courses(course_id),
    competency  TEXT NOT NULL,
    half_units  INTEGER NOT NULL CHECK (half_units > 0),
    status      TEXT NOT NULL CHECK (status IN ('PROPOSED', 'CONFIRMED', 'REVOKED', 'FROZEN')),
    attested_at TEXT,
    created_at  TEXT NOT NULL,
    FOREIGN KEY (rule_version, cond_seq) REFERENCES conditions(rule_version, cond_seq)
);

CREATE TABLE IF NOT EXISTS offset_units (
    offset_id   TEXT NOT NULL REFERENCES offsets(offset_id),
    unit_id     TEXT NOT NULL REFERENCES quota_units(unit_id),
    PRIMARY KEY (offset_id, unit_id)
);

CREATE TABLE IF NOT EXISTS certifications (
    cert_id     TEXT PRIMARY KEY,
    student_id  TEXT NOT NULL UNIQUE REFERENCES students(student_id),
    rule_version INTEGER NOT NULL,
    granted_at  TEXT NOT NULL,
    basis_hash  TEXT NOT NULL
);

CREATE TABLE IF NOT EXISTS frozen_units (
    cert_id     TEXT NOT NULL REFERENCES certifications(cert_id),
    unit_id     TEXT NOT NULL REFERENCES quota_units(unit_id),
    offset_id   TEXT NOT NULL REFERENCES offsets(offset_id),
    PRIMARY KEY (cert_id, unit_id)
);

CREATE TABLE IF NOT EXISTS appeals (
    appeal_id   TEXT PRIMARY KEY,
    student_id  TEXT NOT NULL REFERENCES students(student_id),
    kind        TEXT NOT NULL CHECK (kind IN ('CORRECT_ITEM', 'REMOVE_FACT', 'ADD_PROOF')),
    payload_json TEXT NOT NULL,
    school_id   TEXT NOT NULL REFERENCES schools(school_id),
    created_at  TEXT NOT NULL
);

CREATE TABLE IF NOT EXISTS evidence_gaps (
    gap_id      INTEGER PRIMARY KEY AUTOINCREMENT,
    student_id  TEXT NOT NULL REFERENCES students(student_id),
    rule_version INTEGER NOT NULL,
    cond_seq    INTEGER NOT NULL,
    note        TEXT NOT NULL,
    marked_at   TEXT NOT NULL
);
"""


def connect(db_path: str | Path) -> sqlite3.Connection:
    path = Path(db_path)
    path.parent.mkdir(parents=True, exist_ok=True)
    conn = sqlite3.connect(str(path), timeout=30, isolation_level=None)
    conn.row_factory = sqlite3.Row
    conn.execute("PRAGMA foreign_keys = ON")
    conn.execute("PRAGMA journal_mode = WAL")
    conn.execute("PRAGMA busy_timeout = 30000")
    return conn


def init_db(conn: sqlite3.Connection) -> None:
    conn.executescript(SCHEMA)
