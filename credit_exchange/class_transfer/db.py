"""SQLite schema 与连接管理（成组调班）。

核心表：

* ``schools`` / ``nonces``              沿用仓库统一的学校身份与签名重放防护
* ``students``                          交换学生归属（原校 -> 接收校）
* ``lab_sessions``                     接收校登记的实验课场次（时间固定，上限可改，可为 0）
* ``enrollments``                      实际名单/当前课表：(学生, 课程) 唯一，一人一课一场次
* ``transfer_orders`` / ``order_lines`` 调班单与逐人变更（整单原子受理/批准/兑现/失效）
* ``order_approvals``                   每张单涉及的各原校分别审批任务
* ``op_log``                            按学校操作号幂等 + 全局完整办理顺序（重启可核对）
"""
from __future__ import annotations

import sqlite3
from pathlib import Path

SCHEMA = """
PRAGMA foreign_keys = ON;

CREATE TABLE IF NOT EXISTS schools (
    school_id    TEXT PRIMARY KEY,
    name         TEXT NOT NULL,
    hmac_key     TEXT NOT NULL,               -- 预置演示密钥，生产应轮换并托管
    is_origin    INTEGER NOT NULL DEFAULT 0 CHECK (is_origin IN (0, 1)),
    is_receiving INTEGER NOT NULL DEFAULT 0 CHECK (is_receiving IN (0, 1)),
    created_at   TEXT NOT NULL
);

CREATE TABLE IF NOT EXISTS nonces (
    school_id   TEXT NOT NULL REFERENCES schools(school_id),
    nonce       TEXT NOT NULL,
    seen_at     TEXT NOT NULL,
    PRIMARY KEY (school_id, nonce)
);

CREATE TABLE IF NOT EXISTS students (
    student_id       TEXT PRIMARY KEY,
    display_name     TEXT NOT NULL DEFAULT '',
    origin_school    TEXT NOT NULL REFERENCES schools(school_id),
    receiving_school TEXT NOT NULL REFERENCES schools(school_id),
    created_at       TEXT NOT NULL,
    CHECK (origin_school != receiving_school)
);

CREATE TABLE IF NOT EXISTS lab_sessions (
    session_id   TEXT PRIMARY KEY,             -- 场次编号（接收校填写的业务手柄）
    school_id    TEXT NOT NULL REFERENCES schools(school_id),  -- 场次所属接收校
    course_code  TEXT NOT NULL,               -- 课程编号
    course_name  TEXT NOT NULL DEFAULT '',
    start_at     TEXT NOT NULL,               -- ISO-8601 带时区；登记后固定
    end_at       TEXT NOT NULL,
    capacity     INTEGER NOT NULL CHECK (capacity >= 0),  -- 人数上限，0 = 不设直接名额
    created_at   TEXT NOT NULL,
    updated_at   TEXT NOT NULL,
    UNIQUE (school_id, course_code, start_at)
);

CREATE INDEX IF NOT EXISTS idx_sessions_course
    ON lab_sessions(school_id, course_code);
CREATE INDEX IF NOT EXISTS idx_sessions_time
    ON lab_sessions(start_at);

-- 实际名单（真实课表）。待办单不写这张表，只有整单确认时才一起改。
-- 一个学生在同一门课只上一个场次。
CREATE TABLE IF NOT EXISTS enrollments (
    student_id   TEXT NOT NULL REFERENCES students(student_id),
    course_code  TEXT NOT NULL,
    session_id   TEXT NOT NULL REFERENCES lab_sessions(session_id),
    school_id    TEXT NOT NULL REFERENCES schools(school_id),  -- 冗余：场次所属接收校
    enrolled_at  TEXT NOT NULL,
    PRIMARY KEY (student_id, course_code)
);

CREATE INDEX IF NOT EXISTS idx_enroll_session ON enrollments(session_id);
CREATE INDEX IF NOT EXISTS idx_enroll_school_course
    ON enrollments(school_id, course_code);

-- 调班单状态机：
--   PENDING   已受理，等待各有关原校分别批准（接收校可撤、原校可驳）
--   READY     全部有关原校已批准，等待接收校确认
--   CONFIRMED 接收校已确认，变更已原子写入 enrollments（终态）
--   WITHDRAWN 接收校撤单（终态，原排课照常）
--   REJECTED  任一有关原校驳回（终态，整单失效，原排课照常）
CREATE TABLE IF NOT EXISTS transfer_orders (
    order_id         TEXT PRIMARY KEY,
    receiving_school TEXT NOT NULL REFERENCES schools(school_id),  -- 提出方，所有场次均属该校
    status           TEXT NOT NULL CHECK (status IN
                         ('PENDING', 'READY', 'CONFIRMED', 'WITHDRAWN', 'REJECTED')),
    note             TEXT NOT NULL DEFAULT '',
    created_op       TEXT NOT NULL,
    created_at       TEXT NOT NULL,
    updated_at       TEXT NOT NULL,
    confirmed_at     TEXT,
    withdrawn_at     TEXT,
    withdraw_reason  TEXT,
    rejected_at      TEXT,
    rejected_by      TEXT REFERENCES schools(school_id),
    reject_reason    TEXT
);

CREATE INDEX IF NOT EXISTS idx_orders_receiving
    ON transfer_orders(receiving_school, status);

CREATE TABLE IF NOT EXISTS order_lines (
    line_no          INTEGER NOT NULL,
    order_id         TEXT NOT NULL REFERENCES transfer_orders(order_id) ON DELETE CASCADE,
    student_id       TEXT NOT NULL REFERENCES students(student_id),
    course_code      TEXT NOT NULL,           -- 与 from/to 场次的课程编号一致
    from_session_id  TEXT NOT NULL REFERENCES lab_sessions(session_id),
    to_session_id    TEXT NOT NULL REFERENCES lab_sessions(session_id),
    PRIMARY KEY (order_id, line_no),
    UNIQUE (order_id, student_id, course_code)
);

-- 同一学生同一门课同时只能出现在一张在途单上：服务层在 BEGIN IMMEDIATE
-- 写事务内按此索引查询 active 单（PENDING/READY）强制。
CREATE INDEX IF NOT EXISTS idx_lines_student_course
    ON order_lines(student_id, course_code);
CREATE INDEX IF NOT EXISTS idx_lines_from ON order_lines(from_session_id);
CREATE INDEX IF NOT EXISTS idx_lines_to   ON order_lines(to_session_id);

-- 建单时按单内学生的原校去重生成；每个原校一个审批任务，分别办理。
CREATE TABLE IF NOT EXISTS order_approvals (
    order_id   TEXT NOT NULL REFERENCES transfer_orders(order_id) ON DELETE CASCADE,
    school_id  TEXT NOT NULL REFERENCES schools(school_id),  -- 有关原校
    state      TEXT NOT NULL CHECK (state IN ('PENDING', 'APPROVED', 'REJECTED')),
    acted_at   TEXT,
    op_id      TEXT,
    note       TEXT NOT NULL DEFAULT '',
    PRIMARY KEY (order_id, school_id)
);

CREATE INDEX IF NOT EXISTS idx_approvals_school
    ON order_approvals(school_id, state);

-- 业务操作号幂等 + 全局办理顺序。幂等键是 (学校, 操作号)：各校签发自己的
-- 操作号空间；同号原样重送返回原回执，同号改内容或换办理事项一律拒绝。
-- 只有成功提交的操作落表；失败请求随事务回滚，不留任何痕迹。
CREATE TABLE IF NOT EXISTS op_log (
    seq           INTEGER PRIMARY KEY AUTOINCREMENT,  -- 全局完整生效先后
    op_id         TEXT NOT NULL,
    school_id     TEXT NOT NULL REFERENCES schools(school_id),
    action        TEXT NOT NULL,
    ref_id        TEXT,                              -- 关联单号/场次号等
    request_hash  TEXT NOT NULL,
    request_json  TEXT NOT NULL,
    result_json   TEXT NOT NULL,
    created_at    TEXT NOT NULL,
    UNIQUE (school_id, op_id)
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
