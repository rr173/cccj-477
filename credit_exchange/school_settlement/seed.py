"""本地例子数据：两所互认学校的身份（合作关系由会签接口建立）。

Run once against an empty database::

    python -m school_settlement.seed --db data/settlement.db --reset
"""
from __future__ import annotations

import argparse
from pathlib import Path

from . import db as dbmod
from .security import now_iso

# 预置的可信身份（演示密钥，生产应轮换并托管）。
SCHOOLS = [
    {
        "school_id": "S-A",
        "name": "星河理工学院",
        "hmac_key": "origin-secret-a-0123456789abcdef",
    },
    {
        "school_id": "S-B",
        "name": "海湾大学",
        "hmac_key": "receiving-secret-b-fedcba9876543210",
    },
]


def seed(db_path: str | Path, reset: bool = False) -> None:
    path = Path(db_path)
    if reset and path.exists():
        for suffix in ("", "-wal", "-shm"):
            p = Path(str(path) + suffix)
            if p.exists():
                p.unlink()
    conn = dbmod.connect(path)
    dbmod.init_db(conn)
    now = now_iso()
    if conn.execute("SELECT COUNT(*) n FROM schools").fetchone()["n"]:
        conn.close()
        print(f"seed: {path} already initialised, skipping")
        return
    for s in SCHOOLS:
        conn.execute(
            "INSERT INTO schools (school_id, name, hmac_key, created_at) "
            "VALUES (?,?,?,?)",
            (s["school_id"], s["name"], s["hmac_key"], now),
        )
    conn.close()
    print(f"seed: wrote schools to {path}")
    for s in SCHOOLS:
        print(f"  {s['school_id']} ({s['name']}) key: {s['hmac_key']}")


def main() -> None:
    ap = argparse.ArgumentParser(description="seed settlement example data")
    ap.add_argument("--db", default="data/settlement.db")
    ap.add_argument("--reset", action="store_true")
    args = ap.parse_args()
    seed(args.db, args.reset)


if __name__ == "__main__":
    main()
