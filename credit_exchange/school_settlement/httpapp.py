"""薄 HTTP 层：HMAC 鉴权、路由、JSON 序列化；业务规则都在 services。"""
from __future__ import annotations

import json
import sqlite3
import threading
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from urllib.parse import parse_qs, urlparse

from . import db as dbmod
from . import security, services

# (method, path) -> (action, 处理函数, 是否需要双签原始信封)
ROUTES = {
    ("POST", "/partnerships"): ("CREATE_PARTNERSHIP",
                                services.create_partnership, True),
    ("POST", "/fees"): ("REGISTER_FEE", services.register_fee, False),
    ("POST", "/refunds"): ("REGISTER_REFUND", services.register_refund, False),
    ("POST", "/close-month"): ("CLOSE_MONTH", services.close_month, False),
    ("POST", "/remittances"): ("SEND_REMITTANCE",
                               services.send_remittance, False),
    ("POST", "/arrivals"): ("CONFIRM_ARRIVAL",
                            services.confirm_arrival, False),
    ("POST", "/write-offs"): ("WRITE_OFF", services.write_off, False),
    ("POST", "/bank-returns"): ("BANK_RETURN", services.bank_return, False),
}

# GET 路由：path -> (处理函数, 必需查询参数, 可选查询参数)
GET_ROUTES = {
    "/partnerships": (services.list_partnerships, (), ()),
    "/statements": (services.list_statements, ("partnership_id",), ()),
    "/debts": (services.list_debts, ("partnership_id",), ()),
    "/in-transit": (services.list_in_transit, ("partnership_id",), ()),
    "/remittance-balances": (services.remittance_balances,
                             ("partnership_id",), ()),
    "/remittance": (services.remittance_detail, ("remittance_id",), ()),
    "/debt": (services.debt_detail, ("debt_id",), ()),
    "/audit": (services.audit_trail, (), ("partnership_id",)),
}


class IdempotentReplay(Exception):
    """nonce 撞号但命中同一业务操作号的原样重放：返回原办理结果。"""

    def __init__(self, result: dict):
        self.result = result


class Handler(BaseHTTPRequestHandler):
    server_version = "SchoolSettlement/1.0"

    def log_message(self, fmt, *args):  # noqa: N802
        self.server.log(f"{self.address_string()} {fmt % args}")

    def _send(self, status: int, payload: dict):
        data = json.dumps(payload, ensure_ascii=False, indent=2).encode()
        self.send_response(status)
        self.send_header("Content-Type", "application/json; charset=utf-8")
        self.send_header("Content-Length", str(len(data)))
        self.end_headers()
        self.wfile.write(data)

    def _replay_result_for(self, conn, body: bytes) -> dict | None:
        """nonce 已存在时，判断是否为同一 op_id 的原样重放。"""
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
            "SELECT request_hash, result_json FROM op_log WHERE op_id=?",
            (op_id,),
        ).fetchone()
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
                timestamp, nonce, body,
            ):
                raise services.ServiceError(401, "bad_signature",
                                            "HMAC verification failed")
            if conn.execute(
                "SELECT 1 FROM nonces WHERE school_id=? AND nonce=?",
                (school_id, nonce),
            ).fetchone():
                # 签名已验证通过：同 nonce 重发若命中同一 op_id 且内容一致，
                # 按业务幂等返回原结果；否则才是重放攻击。
                replay = self._replay_result_for(conn, body)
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
            self._send(200, {"status": "ok", "time": security.now_iso()})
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
        _action, fn, needs_raw = route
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
            if needs_raw:
                result = fn(conn, school, payload, raw_body=body)
            else:
                result = fn(conn, school, payload)
            conn.execute("COMMIT")
            self._send(200, result)
        except services.ServiceError as exc:
            # 服务层以 BEGIN IMMEDIATE 开事务；任何业务失败整体回滚，
            # 失败请求不会留下部分账目。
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
