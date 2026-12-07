"""本地示例身份：四所学校（演示密钥与仓库另两个子包保持一致）。

只写学校身份；型号、原批次、装包、转交、召回与盘点全部通过 HTTP 接口办理，
便于端到端示例从空台账一步步搭出召回场景。

Run once against an empty database::

    python3 -m batch_recall.seed --db data/batch_recall.db --reset
"""
from __future__ import annotations

import argparse
from pathlib import Path

from . import db as dbmod
from .security import now_iso

# 预置可信身份。S-A 在示例里充当型号负责校；S-B/S-C 是持有校；
# S-D 是与本型号无关的第三方（用于越权反例，但本身是已登记学校，可作转交目标）。
SCHOOLS = [
    ("S-A", "星河理工学院", "origin-secret-a-0123456789abcdef"),
    ("S-B", "海湾大学", "receiving-secret-b-fedcba9876543210"),
    ("S-C", "青岚理工学院", "origin-secret-c-2222222222222222"),
    ("S-D", "北港师范学院", "origin-secret-d-3333333333333333"),
]


def seed_into(conn) -> None:
    now = now_iso()
    for sid, name, key in SCHOOLS:
        conn.execute(
            "INSERT INTO schools (school_id, name, hmac_key, created_at) "
            "VALUES (?,?,?,?)",
            (sid, name, key, now),
        )


def seed(db_path: str | Path, reset: bool = False) -> None:
    path = Path(db_path)
    if reset and path.exists():
        for suffix in ("", "-wal", "-shm"):
            p = Path(str(path) + suffix)
            if p.exists():
                p.unlink()
    conn = dbmod.connect(path)
    dbmod.init_db(conn)
    if conn.execute("SELECT COUNT(*) n FROM schools").fetchone()["n"]:
        conn.close()
        print(f"seed: {path} already initialised, skipping")
        return
    seed_into(conn)
    conn.close()
    print(f"seed: wrote {len(SCHOOLS)} school identities to {path}")
    for sid, name, key in SCHOOLS:
        print(f"  {sid} ({name}) key: {key}")


def main() -> None:
    ap = argparse.ArgumentParser(description="seed batch-recall school identities")
    ap.add_argument("--db", default="data/batch_recall.db")
    ap.add_argument("--reset", action="store_true")
    args = ap.parse_args()
    seed(args.db, args.reset)


if __name__ == "__main__":
    main()
