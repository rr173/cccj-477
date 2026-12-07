"""SQLite schema 与连接管理。

金额全部为整数「分」。核心账本表：

* ``fees`` / ``fee_refunds``          代收费用与分次退款（退款可跨月）
* ``monthly_statements`` / ``..._entries``  月结单与当月收退明细快照（不可变）
* ``debts``                           按月欠款，核销减少、退汇倒扣会重新打开
* ``remittances`` / ``arrivals``      汇款（在途→全额到账）
* ``write_offs`` / ``writeoff_applications``  核销与 FIFO 抵扣明细
* ``bank_returns`` / ``return_reversals``    退汇与 LIFO 倒扣明细
* ``op_log``                          业务操作号幂等 + 全局办理顺序
"""
from __future__ import annotations

import sqlite3
from pathlib import Path

SCHEMA = """
PRAGMA foreign_keys = ON;

CREATE TABLE IF NOT EXISTS schools (
    school_id   TEXT PRIMARY KEY,
    name        TEXT NOT NULL,
    hmac_key    TEXT NOT NULL,
    created_at  TEXT NOT NULL
);

CREATE TABLE IF NOT EXISTS nonces (
    school_id   TEXT NOT NULL REFERENCES schools(school_id),
    nonce       TEXT NOT NULL,
    seen_at     TEXT NOT NULL,
    PRIMARY KEY (school_id, nonce)
);

CREATE TABLE IF NOT EXISTS partnerships (
    partnership_id TEXT PRIMARY KEY,
    school_a    TEXT NOT NULL REFERENCES schools(school_id),
    school_b    TEXT NOT NULL REFERENCES schools(school_id),
    start_month TEXT NOT NULL,            -- 'YYYY-MM'
    open_month  TEXT NOT NULL,            -- 当前开放月
    created_at  TEXT NOT NULL,
    CHECK (school_a < school_b),
    CHECK (school_a != school_b),
    UNIQUE (school_a, school_b)
);

CREATE TABLE IF NOT EXISTS fees (
    fee_id          TEXT PRIMARY KEY,
    partnership_id  TEXT NOT NULL REFERENCES partnerships(partnership_id),
    student_id      TEXT NOT NULL,        -- 现有交换学生编号
    collector_school TEXT NOT NULL REFERENCES schools(school_id),  -- 原收款校
    beneficiary_school TEXT NOT NULL REFERENCES schools(school_id),-- 被代收校
    amount_cents    INTEGER NOT NULL CHECK (amount_cents > 0),
    refunded_cents  INTEGER NOT NULL DEFAULT 0
                    CHECK (refunded_cents >= 0 AND refunded_cents <= amount_cents),
    month           TEXT NOT NULL,        -- 登记月份（登记时的开放月）
    created_at      TEXT NOT NULL
);

CREATE TABLE IF NOT EXISTS fee_refunds (
    refund_id       TEXT PRIMARY KEY,
    fee_id          TEXT NOT NULL REFERENCES fees(fee_id),
    partnership_id  TEXT NOT NULL REFERENCES partnerships(partnership_id),
    school_id       TEXT NOT NULL REFERENCES schools(school_id),  -- 原收款校
    amount_cents    INTEGER NOT NULL CHECK (amount_cents > 0),
    month           TEXT NOT NULL,        -- 退款登记月（晚于费用月时计入新月份）
    created_at      TEXT NOT NULL
);

CREATE TABLE IF NOT EXISTS monthly_statements (
    statement_id    TEXT PRIMARY KEY,
    partnership_id  TEXT NOT NULL REFERENCES partnerships(partnership_id),
    month           TEXT NOT NULL,
    seq             INTEGER NOT NULL,     -- 合作对内第几次结账
    net_a_cents     INTEGER NOT NULL,      -- school_a 代收净额（实收-实退，可为负）
    net_b_cents     INTEGER NOT NULL,
    payer_school    TEXT REFERENCES schools(school_id),   -- NULL = 零差额
    payee_school    TEXT REFERENCES schools(school_id),
    difference_cents INTEGER NOT NULL CHECK (difference_cents >= 0),
    closed_at       TEXT NOT NULL,
    op_id           TEXT NOT NULL,
    UNIQUE (partnership_id, month)
);

CREATE TABLE IF NOT EXISTS statement_entries (
    entry_id        INTEGER PRIMARY KEY AUTOINCREMENT,
    statement_id    TEXT NOT NULL REFERENCES monthly_statements(statement_id),
    kind            TEXT NOT NULL CHECK (kind IN ('FEE', 'REFUND')),
    ref_id          TEXT NOT NULL,
    school_id       TEXT NOT NULL,
    student_id      TEXT NOT NULL,
    amount_cents    INTEGER NOT NULL,
    occurred_at     TEXT NOT NULL
);

CREATE TABLE IF NOT EXISTS debts (
    debt_id         TEXT PRIMARY KEY,
    partnership_id  TEXT NOT NULL REFERENCES partnerships(partnership_id),
    month           TEXT NOT NULL,
    payer_school    TEXT NOT NULL REFERENCES schools(school_id),
    payee_school    TEXT NOT NULL REFERENCES schools(school_id),
    original_amount_cents INTEGER NOT NULL CHECK (original_amount_cents >= 0),
    remaining_cents INTEGER NOT NULL CHECK (remaining_cents >= 0),
    status          TEXT NOT NULL CHECK (status IN ('OPEN', 'CLEARED')),
    created_at      TEXT NOT NULL,
    updated_at      TEXT NOT NULL,
    UNIQUE (partnership_id, month)
);

CREATE TABLE IF NOT EXISTS remittances (
    remittance_id   TEXT PRIMARY KEY,      -- 付款校唯一汇款编号
    partnership_id  TEXT NOT NULL REFERENCES partnerships(partnership_id),
    payer_school    TEXT NOT NULL REFERENCES schools(school_id),
    payee_school    TEXT NOT NULL REFERENCES schools(school_id),
    amount_cents    INTEGER NOT NULL CHECK (amount_cents > 0),
    applied_cents   INTEGER NOT NULL DEFAULT 0 CHECK (applied_cents >= 0),   -- 累计核销（毛额）
    reversed_cents  INTEGER NOT NULL DEFAULT 0 CHECK (reversed_cents >= 0),-- 退汇倒扣恢复额
    returned_cents  INTEGER NOT NULL DEFAULT 0 CHECK (returned_cents >= 0),-- 累计退汇
    status          TEXT NOT NULL CHECK (status IN ('IN_TRANSIT', 'ARRIVED')),
    created_at      TEXT NOT NULL,
    op_id           TEXT NOT NULL,
    CHECK (applied_cents <= amount_cents),
    CHECK (reversed_cents <= applied_cents),
    CHECK (returned_cents + applied_cents - reversed_cents <= amount_cents)
);

CREATE TABLE IF NOT EXISTS arrivals (
    arrival_id      TEXT PRIMARY KEY,
    remittance_id   TEXT NOT NULL UNIQUE REFERENCES remittances(remittance_id),
    amount_cents    INTEGER NOT NULL CHECK (amount_cents > 0),
    confirmed_by    TEXT NOT NULL REFERENCES schools(school_id),
    created_at      TEXT NOT NULL,
    op_id           TEXT NOT NULL
);

CREATE TABLE IF NOT EXISTS write_offs (
    writeoff_id     TEXT PRIMARY KEY,
    remittance_id   TEXT NOT NULL REFERENCES remittances(remittance_id),
    partnership_id  TEXT NOT NULL REFERENCES partnerships(partnership_id),
    payer_school    TEXT NOT NULL REFERENCES schools(school_id),
    payee_school    TEXT NOT NULL REFERENCES schools(school_id),
    amount_cents    INTEGER NOT NULL CHECK (amount_cents > 0),
    school_id       TEXT NOT NULL REFERENCES schools(school_id),  -- 办理校=收款校
    created_at      TEXT NOT NULL,
    op_id           TEXT NOT NULL
);

CREATE TABLE IF NOT EXISTS writeoff_applications (
    application_id  INTEGER PRIMARY KEY AUTOINCREMENT, -- 即全局抵扣先后次序
    writeoff_id     TEXT NOT NULL REFERENCES write_offs(writeoff_id),
    remittance_id   TEXT NOT NULL REFERENCES remittances(remittance_id),
    debt_id         TEXT NOT NULL REFERENCES debts(debt_id),
    amount_cents    INTEGER NOT NULL CHECK (amount_cents > 0),
    reversed_cents  INTEGER NOT NULL DEFAULT 0
                    CHECK (reversed_cents >= 0 AND reversed_cents <= amount_cents),
    created_at      TEXT NOT NULL
);

CREATE TABLE IF NOT EXISTS bank_returns (
    return_id       TEXT PRIMARY KEY,      -- 独立退汇流水号
    remittance_id   TEXT NOT NULL REFERENCES remittances(remittance_id),
    partnership_id  TEXT NOT NULL REFERENCES partnerships(partnership_id),
    amount_cents    INTEGER NOT NULL CHECK (amount_cents > 0),
    school_id       TEXT NOT NULL REFERENCES schools(school_id),  -- 登记校=收款校
    created_at      TEXT NOT NULL,
    op_id           TEXT NOT NULL
);

CREATE TABLE IF NOT EXISTS return_reversals (
    reversal_id     INTEGER PRIMARY KEY AUTOINCREMENT,
    return_id       TEXT NOT NULL REFERENCES bank_returns(return_id),
    application_id  INTEGER NOT NULL REFERENCES writeoff_applications(application_id),
    debt_id         TEXT NOT NULL REFERENCES debts(debt_id),
    amount_cents    INTEGER NOT NULL CHECK (amount_cents > 0),
    created_at      TEXT NOT NULL
);

-- 业务操作号：幂等 + 一个完整的办理顺序（seq 单调递增）。
-- 只有成功提交的操作落表；失败请求随事务回滚，不留部分账目。
CREATE TABLE IF NOT EXISTS op_log (
    seq             INTEGER PRIMARY KEY AUTOINCREMENT,
    op_id           TEXT NOT NULL UNIQUE,
    partnership_id  TEXT REFERENCES partnerships(partnership_id),
    school_id       TEXT NOT NULL REFERENCES schools(school_id),
    action          TEXT NOT NULL,
    request_hash    TEXT NOT NULL,        -- 同号改内容据此拒绝
    request_json    TEXT NOT NULL,
    result_json     TEXT NOT NULL,
    created_at      TEXT NOT NULL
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
    conn.execute("PRAGMA foreign_keys = ON")
    return conn


def init_db(conn: sqlite3.Connection) -> None:
    conn.executescript(SCHEMA)
