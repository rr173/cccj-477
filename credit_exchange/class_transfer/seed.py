"""本地示例数据：三所学校身份、六名交换生、实验课场次与初始名单。

Run once against an empty database::

    python3 -m class_transfer.seed --db data/class_transfer.db --reset

数据刻意布置成可直接演示两条主线：

* ``CS101-A`` / ``CS101-B`` 都是 cap=2 的满员班，分别住着 S-A 的
  X-2026-001/002 与 S-C 的 X-2026-003/004，供"两个满员班互换"调班单
  （一张单涉及 S-A、S-C 两个原校分别批准）；
* X-2026-001 的 ``DS202-A``（09-15 10:00-12:00）与 ``OS301-C``
  （09-15 12:00-14:00）首尾相接，演示相接不撞课。
"""
from __future__ import annotations

import argparse
from pathlib import Path

from . import db as dbmod
from .security import now_iso

# 预置可信身份（演示密钥，与仓库另两个子包的 S-A/S-B 密钥保持一致；
# 生产应轮换并由密钥管理服务托管）。
SCHOOLS = [
    ("S-A", "星河理工学院", "origin-secret-a-0123456789abcdef", 1, 0),
    ("S-B", "海湾大学", "receiving-secret-b-fedcba9876543210", 0, 1),
    ("S-C", "青岚理工学院", "origin-secret-c-2222222222222222", 1, 0),
    ("S-D", "北港师范学院", "origin-secret-d-3333333333333333", 1, 0),
]

# student_id, 姓名, 原校, 接收校
STUDENTS = [
    ("X-2026-001", "林一", "S-A", "S-B"),
    ("X-2026-002", "陈二", "S-A", "S-B"),
    ("X-2026-003", "周三", "S-C", "S-B"),
    ("X-2026-004", "赵四", "S-C", "S-B"),
    ("X-2026-005", "钱五", "S-A", "S-B"),
    ("X-2026-006", "孙六", "S-C", "S-B"),
]

# session_id, course_code, course_name, start, end, capacity（0 合法）
SESSIONS = [
    ("CS101-A", "CS101", "程序设计实验",
     "2026-09-14T08:00:00+08:00", "2026-09-14T10:00:00+08:00", 2),
    ("CS101-B", "CS101", "程序设计实验",
     "2026-09-14T10:00:00+08:00", "2026-09-14T12:00:00+08:00", 2),
    ("CS101-C", "CS101", "程序设计实验",
     "2026-09-15T08:00:00+08:00", "2026-09-15T10:00:00+08:00", 3),
    ("DS202-A", "DS202", "数据结构实验",
     "2026-09-15T10:00:00+08:00", "2026-09-15T12:00:00+08:00", 4),
    ("OS301-A", "OS301", "操作系统实验",
     "2026-09-16T10:00:00+08:00", "2026-09-16T12:00:00+08:00", 4),
    ("OS301-B", "OS301", "操作系统实验",
     "2026-09-17T08:00:00+08:00", "2026-09-17T10:00:00+08:00", 4),
    ("OS301-C", "OS301", "操作系统实验",
     "2026-09-15T12:00:00+08:00", "2026-09-15T14:00:00+08:00", 4),
]

# student_id, course_code, session_id —— 初始实际名单
ENROLLMENTS = [
    ("X-2026-001", "CS101", "CS101-A"),
    ("X-2026-002", "CS101", "CS101-A"),   # CS101-A 满员
    ("X-2026-003", "CS101", "CS101-B"),
    ("X-2026-004", "CS101", "CS101-B"),   # CS101-B 满员
    ("X-2026-005", "CS101", "CS101-C"),
    ("X-2026-001", "DS202", "DS202-A"),   # 09-15 10:00-12:00
    ("X-2026-003", "DS202", "DS202-A"),
    ("X-2026-005", "OS301", "OS301-A"),
    ("X-2026-006", "OS301", "OS301-B"),
    ("X-2026-001", "OS301", "OS301-C"),   # 09-15 12:00-14:00，与 DS202-A 首尾相接
]

RECEIVING_SCHOOL = "S-B"


def seed_into(conn) -> None:
    """把示例主数据写入一个已 init_db 的连接（测试可复用）。"""
    now = now_iso()
    for sid, name, key, is_origin, is_recv in SCHOOLS:
        conn.execute(
            """INSERT INTO schools (school_id, name, hmac_key, is_origin,
                   is_receiving, created_at) VALUES (?,?,?,?,?,?)""",
            (sid, name, key, is_origin, is_recv, now),
        )
    for sid, name, origin, receiving in STUDENTS:
        conn.execute(
            """INSERT INTO students (student_id, display_name, origin_school,
                   receiving_school, created_at) VALUES (?,?,?,?,?)""",
            (sid, name, origin, receiving, now),
        )
    for sess_id, course, cname, start, end, cap in SESSIONS:
        conn.execute(
            """INSERT INTO lab_sessions (session_id, school_id, course_code,
                   course_name, start_at, end_at, capacity, created_at, updated_at)
               VALUES (?,?,?,?,?,?,?,?,?)""",
            (sess_id, RECEIVING_SCHOOL, course, cname, start, end, cap, now, now),
        )
    for student, course, sess_id in ENROLLMENTS:
        conn.execute(
            """INSERT INTO enrollments (student_id, course_code, session_id,
                   school_id, enrolled_at) VALUES (?,?,?,?,?)""",
            (student, course, sess_id, RECEIVING_SCHOOL, now),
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
    print(f"seed: wrote schools/students/sessions/roster to {path}")
    for sid, name, key, _o, _r in SCHOOLS:
        print(f"  {sid} ({name}) key: {key}")
    print(f"  receiving school: {RECEIVING_SCHOOL}; "
          f"{len(STUDENTS)} exchange students; {len(SESSIONS)} lab sessions")


def main() -> None:
    ap = argparse.ArgumentParser(description="seed class-transfer example data")
    ap.add_argument("--db", default="data/class_transfer.db")
    ap.add_argument("--reset", action="store_true")
    args = ap.parse_args()
    seed(args.db, args.reset)


if __name__ == "__main__":
    main()
