"""Thin HTTP layer: authentication, routing, JSON (de)serialisation."""
from __future__ import annotations

import json
import threading
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from urllib.parse import urlparse

from . import db as dbmod
from . import security, services

ROUTES = {
    ("POST", "/submit"): ("submit", services.submit_records),
    ("POST", "/rules"): ("rules", services.publish_rule),
    ("POST", "/precheck"): ("precheck", services.precheck),
    ("POST", "/attest"): ("attest", services.attest),
    ("POST", "/certify"): ("certify", services.certify),
    ("POST", "/appeal"): ("appeal", services.appeal),
}


class Handler(BaseHTTPRequestHandler):
    server_version = "CreditExchange/1.0"

    # silence default noisy logging; route through one clean line
    def log_message(self, fmt, *args):  # noqa: N802
        self.server.log(f"{self.address_string()} {fmt % args}")

    def _send(self, status: int, payload: dict):
        data = json.dumps(payload, ensure_ascii=False, indent=2).encode()
        self.send_response(status)
        self.send_header("Content-Type", "application/json; charset=utf-8")
        self.send_header("Content-Length", str(len(data)))
        self.end_headers()
        self.wfile.write(data)

    def _authenticate(self, method: str, path: str, body: bytes):
        school_id = self.headers.get("X-School-Id", "")
        timestamp = self.headers.get("X-Timestamp", "")
        nonce = self.headers.get("X-Nonce", "")
        signature = self.headers.get("X-Signature", "")
        conn = self.server.conn_pool()
        try:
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
                raise services.ServiceError(409, "replay", "nonce already used")
            conn.execute(
                "INSERT INTO nonces (school_id, nonce, seen_at) VALUES (?,?,?)",
                (school_id, nonce, security.now_iso()),
            )
            return school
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
        except services.ServiceError as exc:
            self._send(exc.status, exc.payload)
            return

        if method == "GET" and path == "/report":
            from urllib.parse import parse_qs
            qs = parse_qs(parsed.query)
            student_id = (qs.get("student_id") or [""])[0]
            conn = self.server.conn_pool()
            try:
                with conn:
                    self._send(200, services.student_report(
                        conn, school, student_id))
            except services.ServiceError as exc:
                self._send(exc.status, exc.payload)
            finally:
                conn.close()
            return

        route = ROUTES.get((method, path))
        if route is None:
            self._send(404, {"error": "no_route", "path": path})
            return
        _name, fn = route
        try:
            payload = json.loads(body.decode() or "{}")
        except json.JSONDecodeError:
            self._send(400, {"error": "bad_json"})
            return
        payload["X-Timestamp"] = self.headers.get("X-Timestamp", "")
        payload["X-Nonce"] = self.headers.get("X-Nonce", "")
        payload["_request_signature"] = self.headers.get("X-Signature", "")

        conn = self.server.conn_pool()
        try:
            with conn:  # one transaction per request
                result = fn(conn, school, payload, raw_body=body) \
                    if fn is services.publish_rule \
                    else fn(conn, school, payload)
                self._send(200, result)
        except services.ServiceError as exc:
            self._send(exc.status, exc.payload)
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
