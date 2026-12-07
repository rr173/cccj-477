"""SQLite schema 与连接管理（备用转接头批次召回）。

核心表
------
* ``schools`` / ``nonces``         沿用仓库统一的学校身份与签名重放防护
* ``models``                       型号，每个型号有唯一负责校 ``owner_school``
* ``batches``                      负责校为本校入库登记的原批次（同型号批次号唯一）
* ``packages``                     包：原批次包或重装输出包；``active=1`` 即在库
* ``repack_events`` / ``_inputs`` / ``_outputs``  拆开重装记录（进出总件数相等）
* ``package_transfers``            整包转交历史（只改保管校，包号与内容不变）
* ``recalls``                      型号负责校发布的持续生效召回（本次每型号一个批次）
* ``inventory_counts``             持有校对包内召回件数的盘点（可更正/撤销，留痕）
* ``op_log``                       按学校操作号幂等 + 全局办理顺序（重启可核对）

召回件数的最小/最大可能值不落库：它们由 :mod:`batch_recall.flow` 依据全部
重装记录与有效盘点实时推导，证据（盘点）一变，重算所有受影响在库包。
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
    created_at   TEXT NOT NULL
);

CREATE TABLE IF NOT EXISTS nonces (
    school_id   TEXT NOT NULL REFERENCES schools(school_id),
    nonce       TEXT NOT NULL,
    seen_at     TEXT NOT NULL,
    PRIMARY KEY (school_id, nonce)
);

-- 型号：唯一负责校登记。负责校登记该型号与本校入库的原批次。
CREATE TABLE IF NOT EXISTS models (
    model_id     TEXT PRIMARY KEY,
    owner_school TEXT NOT NULL REFERENCES schools(school_id),
    name         TEXT NOT NULL DEFAULT '',
    created_op   TEXT NOT NULL,
    created_at   TEXT NOT NULL
);

-- 原批次：负责校为本校入库登记，每个原批次登记为一包（见 packages.source_batch）。
CREATE TABLE IF NOT EXISTS batches (
    batch_id     TEXT NOT NULL,
    model_id     TEXT NOT NULL REFERENCES models(model_id),
    owner_school TEXT NOT NULL REFERENCES schools(school_id),
    created_op   TEXT NOT NULL,
    created_at   TEXT NOT NULL,
    PRIMARY KEY (model_id, batch_id)
);

-- 包。source_batch 非空即原批次包（件数为正整数）；为空即重装输出包，
-- 其出生事件记在 birth_event_id。active=1 表示仍在库；被拆开的旧包置 0，
-- 历史仍可核对。current_holder_school 是当前保管学校（转交只改这一列）。
CREATE TABLE IF NOT EXISTS packages (
    package_id            TEXT PRIMARY KEY,
    model_id              TEXT NOT NULL REFERENCES models(model_id),
    quantity              INTEGER NOT NULL CHECK (quantity > 0),
    source_batch          TEXT,                       -- 原批次号；重装输出为 NULL
    birth_event_id        TEXT,                       -- 重装输出包的出生事件
    current_holder_school TEXT NOT NULL REFERENCES schools(school_id),
    active                INTEGER NOT NULL DEFAULT 1 CHECK (active IN (0, 1)),
    created_op            TEXT NOT NULL,
    created_at            TEXT NOT NULL
);

CREATE INDEX IF NOT EXISTS idx_pkg_model_active
    ON packages(model_id, active);
CREATE INDEX IF NOT EXISTS idx_pkg_holder ON packages(current_holder_school, active);

-- 重装事件：同一型号若干整包 -> 若干新包，进出总件数相等（服务层强校验）。
CREATE TABLE IF NOT EXISTS repack_events (
    event_id    TEXT PRIMARY KEY,
    model_id    TEXT NOT NULL REFERENCES models(model_id),
    school_id   TEXT NOT NULL REFERENCES schools(school_id),  -- 办理时的持有校
    created_op  TEXT NOT NULL,
    created_at  TEXT NOT NULL
);

CREATE TABLE IF NOT EXISTS repack_inputs (
    event_id    TEXT NOT NULL REFERENCES repack_events(event_id),
    package_id  TEXT NOT NULL REFERENCES packages(package_id),
    PRIMARY KEY (event_id, package_id)
);

CREATE TABLE IF NOT EXISTS repack_outputs (
    event_id    TEXT NOT NULL REFERENCES repack_events(event_id),
    package_id  TEXT NOT NULL REFERENCES packages(package_id),
    line_no     INTEGER NOT NULL,
    PRIMARY KEY (event_id, package_id),
    UNIQUE (event_id, line_no)
);

-- 整包转交历史：包号与实际内容不变，只换保管学校。
CREATE TABLE IF NOT EXISTS package_transfers (
    transfer_seq INTEGER PRIMARY KEY AUTOINCREMENT,
    package_id   TEXT NOT NULL REFERENCES packages(package_id),
    from_school  TEXT NOT NULL REFERENCES schools(school_id),
    to_school    TEXT NOT NULL REFERENCES schools(school_id),
    op_id        TEXT NOT NULL,
    created_at   TEXT NOT NULL,
    CHECK (from_school != to_school)
);

CREATE INDEX IF NOT EXISTS idx_transfer_pkg ON package_transfers(package_id);

-- 召回：本次每种型号只处理一个召回批次，故 model_id 唯一。持续生效，无撤销接口。
CREATE TABLE IF NOT EXISTS recalls (
    recall_id   TEXT PRIMARY KEY,
    model_id    TEXT NOT NULL UNIQUE REFERENCES models(model_id),
    batch_id    TEXT NOT NULL,
    school_id   TEXT NOT NULL REFERENCES schools(school_id),  -- 型号负责校
    created_op  TEXT NOT NULL,
    created_at  TEXT NOT NULL,
    FOREIGN KEY (model_id, batch_id) REFERENCES batches(model_id, batch_id)
);

-- 盘点：当前持有校盘点一包中实际来自召回批次的件数（含零）。
-- 原盘点学校可更正（旧记录 SUPERSEDED）或撤销（REVOKED），即使包后来已转交
-- 或拆开。每个包至多一条 ACTIVE 记录（部分唯一索引强制）。
CREATE TABLE IF NOT EXISTS inventory_counts (
    inventory_id  INTEGER PRIMARY KEY AUTOINCREMENT,
    package_id    TEXT NOT NULL REFERENCES packages(package_id),
    model_id      TEXT NOT NULL REFERENCES models(model_id),
    school_id     TEXT NOT NULL REFERENCES schools(school_id),  -- 原盘点学校
    recalled_qty  INTEGER NOT NULL CHECK (recalled_qty >= 0),
    status        TEXT NOT NULL CHECK (status IN
                     ('ACTIVE', 'SUPERSEDED', 'REVOKED')),
    op_id         TEXT NOT NULL,
    created_at    TEXT NOT NULL
);

CREATE INDEX IF NOT EXISTS idx_inventory_pkg ON inventory_counts(package_id);
CREATE UNIQUE INDEX IF NOT EXISTS idx_inventory_active_one
    ON inventory_counts(package_id) WHERE status = 'ACTIVE';

-- 业务操作号幂等 + 全局办理顺序，约定与仓库另两个子包一致。
CREATE TABLE IF NOT EXISTS op_log (
    seq           INTEGER PRIMARY KEY AUTOINCREMENT,
    op_id         TEXT NOT NULL,
    school_id     TEXT NOT NULL REFERENCES schools(school_id),
    action        TEXT NOT NULL,
    ref_id        TEXT,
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
