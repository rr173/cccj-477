"""薄 HTTP 层：HMAC 鉴权、路由、JSON 序列化；业务规则都在 services。

路由全部是动作式端点（与仓库内另两个子包风格一致），ID 放在请求体或
查询串里；签名覆盖 method+path（不含 query）+ 完整 body。
"""
from __future__ import annotations

import json
import sqlite3
import threading
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from urllib.parse import parse_qs, urlparse

from . import db as dbmod
from . import security, services

# (method, path) -> (action, 处理函数)
ROUTES = {
    ("POST", "/sessions"): ("REGISTER_SESSION", services.register_session),
    ("POST", "/session-capacity"): ("SET_CAPACITY", services.set_capacity),
    ("POST", "/enrollments"): ("REGISTER_ENROLLMENT", services.register_enrollment),
    ("POST", "/transfer-orders"): ("CREATE_TRANSFER_ORDER", services.create_order),
    ("POST", "/order-approve"): ("APPROVE_ORDER", services.approve_order),
    ("POST", "/order-reject"): ("REJECT_ORDER", services.reject_order),
    ("POST", "/order-withdraw"): ("WITHDRAW_ORDER", services.withdraw_order),
    ("POST", "/order-confirm"): ("CONFIRM_ORDER", services.confirm_order),
}

# GET 路由：path -> (处理函数, 必需查询参数, 可选查询参数)
GET_ROUTES = {
    "/sessions": (services.list_sessions, (), ()),
    "/session-roster": (services.session_roster, ("session_id",), ()),
    "/student-schedule": (services.student_schedule, ("student_id",), ()),
    "/students": (services.list_students, (), ()),
    "/orders": (services.list_orders, (), ("status",)),
    "/order": (services.order_detail, ("order_id",), ()),
    "/audit": (services.audit_trail, (), ("ref_id",)),
}


class IdempotentReplay(Exception):
    """nonce 撞号但命中同一学校同一业务操作号的原样重放：返回原回执。"""

    def __init__(self, result: dict):
        self.result = result


class Handler(BaseHTTPRequestHandler):
    server_version = "ClassTransfer/1.0"

    def log_message(self, fmt, *args):  # noqa: N802
        self.server.log(f"{self.address_string()} {fmt % args}")

    def _send(self, status: int, payload: dict):
        data = json.dumps(payload, ensure_ascii=False, indent=2).encode()
        self.send_response(status)
        self.send_header("Content-Type", "application/json; charset=utf-8")
        self.send_header("Content-Length", str(len(data)))
        self.end_headers()
        self.wfile.write(data)

    def _replay_result_for(self, conn, school_id: str, body: bytes) -> dict | None:
        """nonce 已存在时，判断是否为同一 (学校, op_id) 的原样重放。"""
        try:
            parsed = json.loads(body.decode() or "{}")
        except json.JSONDecodeError:
            return None
        if not isinstance(parsed, dict):
            return None
        op_id = parsed.get("op_id")
        if not isinstance(op_id, str) or not op_id:
            return None
        prior = conn.execute(
            "SELECT seq, request_hash, result_json FROM op_log "
            "WHERE school_id=? AND op_id=?", (school_id, op_id)).fetchone()
        if prior is None:
            return None
        business = {k: v for k, v in parsed.items()
                    if not k.startswith(("_", "X-"))
                    and k != "counter_signatures"}
        if prior["request_hash"] != security.sha256_hex(
                security.canonical_json(business)):
            return None
        result = json.loads(prior["result_json"])
        result["idempotent_replay"] = True
        result["op_seq"] = prior["seq"]
        return result

    def _authenticate(self, method: str, path: str, body: bytes):
        school_id = self.headers.get("X-School-Id", "")
        timestamp = self.headers.get("X-Timestamp", "")
        nonce = self.headers.get("X-Nonce", "")
        signature = self.headers.get("X-Signature", "")
        conn = self.server.conn_pool()
        try:
            conn.execute("BEGIN IMMEDIATE")
            school = conn.execute(
                "SELECT * FROM schools WHERE school_id=?", (school_id,)
            ).fetchone()
            if school is None:
                raise services.ServiceError(401, "unknown_school", school_id)
            if not security.timestamp_valid(timestamp):
                raise services.ServiceError(401, "bad_timestamp",
                                            "timestamp missing or outside 5m window")
            if not security.verify_signature(
                    school["hmac_key"], signature, method, path, school_id,
                    timestamp, nonce, body):
                raise services.ServiceError(401, "bad_signature",
                                            "HMAC verification failed")
            if conn.execute(
                    "SELECT 1 FROM nonces WHERE school_id=? AND nonce=?",
                    (school_id, nonce)).fetchone():
                replay = self._replay_result_for(conn, school_id, body)
                conn.execute("COMMIT")
                if replay is not None:
                    raise IdempotentReplay(replay)
                raise services.ServiceError(409, "replay", "nonce already used")
            conn.execute(
                "INSERT INTO nonces (school_id, nonce, seen_at) VALUES (?,?,?)",
                (school_id, nonce, security.now_iso()),
            )
            conn.execute("COMMIT")
            return school
        except IdempotentReplay:
            raise  # 已提交，finally 只关连接，不要再回滚
        except Exception:
            conn.execute("ROLLBACK")
            raise
        finally:
            conn.close()

    def _handle(self, method: str):
        parsed = urlparse(self.path)
        path = parsed.path
        length = int(self.headers.get("Content-Length") or 0)
        if length > security.BODY_MAX:
            self._send(413, {"error": "payload_too_large"})
            return
        body = self.rfile.read(length) if length else b""

        if method == "GET" and path == "/health":
            self._send(200, {"status": "ok", "service": "class_transfer",
                             "time": security.now_iso()})
            return

        try:
            school = self._authenticate(method, path, body)
        except IdempotentReplay as exc:
            self._send(200, exc.result)
            return
        except services.ServiceError as exc:
            self._send(exc.status, exc.payload)
            return

        # ---------------- GET ----------------
        if method == "GET":
            route = GET_ROUTES.get(path)
            if route is None:
                self._send(404, {"error": "no_route", "path": path})
                return
            fn, required, optional = route
            qs = parse_qs(parsed.query)
            kwargs = {k: (qs.get(k) or [""])[0] for k in required}
            if required and any(not v for v in kwargs.values()):
                self._send(400, {"error": "missing_query_param",
                                "required": list(required)})
                return
            for k in optional:
                value = (qs.get(k) or [""])[0]
                if value:
                    kwargs[k] = value
            conn = self.server.conn_pool()
            try:
                result = fn(conn, school, **kwargs)
                self._send(200, result)
            except services.ServiceError as exc:
                self._send(exc.status, exc.payload)
            finally:
                conn.close()
            return

        # ---------------- POST ----------------
        route = ROUTES.get((method, path))
        if route is None:
            self._send(404, {"error": "no_route", "path": path})
            return
        _action, fn = route
        try:
            payload = json.loads(body.decode() or "{}")
        except json.JSONDecodeError:
            self._send(400, {"error": "bad_json"})
            return
        if not isinstance(payload, dict):
            self._send(400, {"error": "bad_json"})
            return
        payload["X-Timestamp"] = self.headers.get("X-Timestamp", "")
        payload["X-Nonce"] = self.headers.get("X-Nonce", "")
        payload["_request_signature"] = self.headers.get("X-Signature", "")

        conn = self.server.conn_pool()
        try:
            result = fn(conn, school, payload)
            conn.execute("COMMIT")
            self._send(200, result)
        except services.ServiceError as exc:
            try:
                conn.execute("ROLLBACK")
            except sqlite3.OperationalError:
                pass
            self._send(exc.status, exc.payload)
        except Exception:
            try:
                conn.execute("ROLLBACK")
            except sqlite3.OperationalError:
                pass
            raise
        finally:
            conn.close()

    def do_GET(self):  # noqa: N802
        self._handle("GET")

    def do_POST(self):  # noqa: N802
        self._handle("POST")


class Server(ThreadingHTTPServer):
    daemon_threads = True

    def __init__(self, addr, db_path, echo=True):
        super().__init__(addr, Handler)
        self.db_path = str(db_path)
        self.echo = echo
        self._lock = threading.Lock()
        conn = dbmod.connect(self.db_path)
        dbmod.init_db(conn)
        conn.close()

    def conn_pool(self) -> dbmod.sqlite3.Connection:
        return dbmod.connect(self.db_path)

    def log(self, line: str):
        if self.echo:
            with self._lock:
                print(f"[http] {line}", flush=True)


def serve(host: str, port: int, db_path: str, echo: bool = True) -> Server:
    server = Server((host, port), db_path, echo=echo)
    thread = threading.Thread(target=server.serve_forever, daemon=True)
    thread.start()
    return server
