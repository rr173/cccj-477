"""Local example data: two trusted schools, one exchange student, courses.

Run once against an empty database::

    python -m credit_exchange.seed --db data/credit.db

Half units are integers (1 = 0.5 credit). Every course here has exactly two
independent assessment items, matching the appeal rule that lets a student
ask for one of the two items to be corrected.
"""
from __future__ import annotations

import argparse
from pathlib import Path

from . import db as dbmod
from .security import now_iso

# Pre-provisioned trusted identities (demo secrets; rotate in production).
SCHOOLS = [
    {
        "school_id": "S-A",
        "name": "原校 星河理工学院",
        "hmac_key": "origin-secret-a-0123456789abcdef",
        "is_origin": 1,
        "is_receiving": 0,
    },
    {
        "school_id": "S-B",
        "name": "接收校 海湾大学",
        "hmac_key": "receiving-secret-b-fedcba9876543210",
        "is_origin": 0,
        "is_receiving": 1,
    },
]

STUDENT = {
    "student_id": "X-2026-001",
    "direction": "CS",
    "origin_school": "S-A",
    "receiving_school": "S-B",
}

# course_id: (name, term, stage, [(item_code, item_name, half_units)])
COURSES = [
    ("A-CS101", "程序设计基础", "2024-2025-1", "本科",
     [("T1", "上机实验", 4), ("T2", "期末笔试", 4)]),            # 4 学分
    ("A-CS210", "数据结构", "2024-2025-2", "本科",
     [("T1", "课程项目", 3), ("T2", "期末笔试", 3)]),            # 3 学分
    ("A-CS320", "操作系统", "2025-2026-1", "本科",
     [("T1", "内核实验", 3), ("T2", "期末笔试", 3)]),            # 3 学分
    ("A-MA200", "离散数学", "2024-2025-1", "本科",
     [("T1", "平时测验", 2), ("T2", "期末笔试", 2)]),            # 2 学分
]

# Actual results: all pass except A-MA200/T2 (used in the appeal demo).
RESULTS = [
    ("A-CS101", "T1", "A", 1), ("A-CS101", "T2", "B+", 1),
    ("A-CS210", "T1", "A-", 1), ("A-CS210", "T2", "B", 1),
    ("A-CS320", "T1", "B+", 1), ("A-CS320", "T2", "A", 1),
    ("A-MA200", "T1", "B", 1), ("A-MA200", "T2", "F", 0),
]

# Attested competency facts earned at the origin school.
FACTS = [
    # course, competency, half_units
    ("A-CS101", "PROG", 8),
    ("A-CS210", "ALGO", 6),
    ("A-CS320", "OS", 6),
    ("A-MA200", "MATH", 2),   # only T1 passed -> 1 credit recognised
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
            """INSERT INTO schools (school_id, name, hmac_key, is_origin,
                   is_receiving, created_at) VALUES (?,?,?,?,?,?)""",
            (s["school_id"], s["name"], s["hmac_key"], s["is_origin"],
             s["is_receiving"], now),
        )
    conn.execute(
        """INSERT INTO students (student_id, direction, origin_school,
               receiving_school, created_at) VALUES (?,?,?,?,?)""",
        (STUDENT["student_id"], STUDENT["direction"],
         STUDENT["origin_school"], STUDENT["receiving_school"], now),
    )
    for course_id, name, term, stage, items in COURSES:
        total = sum(hu for _, _, hu in items)
        conn.execute(
            """INSERT INTO courses (course_id, school_id, name, term, stage,
                   total_half_units) VALUES (?,?,?,?,?,?)""",
            (course_id, "S-A", name, term, stage, total),
        )
        for code, item_name, hu in items:
            conn.execute(
                """INSERT INTO assessment_items (course_id, item_code, name,
                       half_units) VALUES (?,?,?,?)""",
                (course_id, code, item_name, hu),
            )
        for cid, ic, grade, passed in RESULTS:
            if cid != course_id:
                continue
            conn.execute(
                """INSERT INTO student_item_results (student_id, course_id,
                       item_code, grade, passed, updated_at)
                   VALUES (?,?,?,?,?,?)""",
                (STUDENT["student_id"], cid, ic, grade, passed, now),
            )
        for cid, comp, hu in FACTS:
            if cid != course_id:
                continue
            fact_id = f"FACT-{cid}"
            conn.execute(
                """INSERT INTO competency_facts (fact_id, student_id,
                       course_id, competency, half_units, active, attested,
                       attested_at, created_at)
                   VALUES (?,?,?,?,?,1,1,?,?)""",
                (fact_id, STUDENT["student_id"], cid, comp, hu, now, now),
            )
            for seq in range(hu):
                conn.execute(
                    """INSERT INTO quota_units (unit_id, student_id,
                           course_id, seq_in_course, fact_id, competency,
                           status, created_at)
                       VALUES (?,?,?,?,?,?, 'FREE', ?)""",
                    (f"U-{STUDENT['student_id']}-{cid}-{seq:02d}",
                     STUDENT["student_id"], cid, seq, fact_id, comp, now),
                )
    conn.close()
    print(f"seed: wrote schools/student/courses to {path}")
    print("  S-A (origin)   key:", SCHOOLS[0]["hmac_key"])
    print("  S-B (receiving) key:", SCHOOLS[1]["hmac_key"])


def main() -> None:
    ap = argparse.ArgumentParser(description="seed local example data")
    ap.add_argument("--db", default="data/credit.db")
    ap.add_argument("--reset", action="store_true")
    args = ap.parse_args()
    seed(args.db, args.reset)


if __name__ == "__main__":
    main()
