"""HTTP API + server-sent events for one computer. Listens on loopback only.

`BaseHandler` holds the plumbing (static files, JSON, SSE) that the gateway's server reuses.
"""
from __future__ import annotations

import json
import mimetypes
import os
import queue
import secrets
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from urllib.parse import parse_qs, urlparse

from .api import Api

WEB_DIR = os.path.join(os.path.dirname(os.path.dirname(os.path.abspath(__file__))), "web")
MAX_BODY = 40 * 1024 * 1024
GET_API = {"/api/sessions": "sessions", "/api/config": "config", "/api/session": "session", "/api/options": "options",
           "/api/doc": "doc"}
POST_API = {f"/api/{m}": m for m in ("task", "send", "interrupt", "respond", "settings", "close", "upload")}


class BaseHandler(BaseHTTPRequestHandler):
    protocol_version = "HTTP/1.1"
    server_version = "AgentCenter/2.0"  # center.py looks for this prefix to tell it is already running

    def log_message(self, fmt, *args):
        pass

    def _send(self, code: int, body: bytes, ctype: str = "application/json; charset=utf-8", extra=None):
        self.send_response(code)
        self.send_header("Content-Type", ctype)
        self.send_header("Content-Length", str(len(body)))
        self.send_header("Cache-Control", "no-store")
        for k, v in (extra or {}).items():
            self.send_header(k, v)
        self.end_headers()
        self.wfile.write(body)

    def _json(self, obj, code: int = 200):
        self._send(code, json.dumps(obj, ensure_ascii=False).encode("utf-8"))

    def _error(self, msg: str, code: int = 400):
        self._json({"error": msg}, code)

    def _page(self, name: str, token: str = ""):
        with open(os.path.join(WEB_DIR, name), encoding="utf-8") as f:
            html = f.read().replace("__CENTER_TOKEN__", token)
        self._send(200, html.encode("utf-8"), "text/html; charset=utf-8")

    def _static(self, path: str):
        name = os.path.normpath(path[len("/static/"):])
        full = os.path.join(WEB_DIR, name)
        if name.startswith("..") or os.path.isabs(name) or not os.path.isfile(full):
            return self._error("not found", 404)
        with open(full, "rb") as f:
            body = f.read()
        self._send(200, body, (mimetypes.guess_type(full)[0] or "application/octet-stream") + "; charset=utf-8")

    def _query(self) -> dict:
        return {k: v[0] for k, v in parse_qs(urlparse(self.path).query).items()}

    def _body(self) -> dict | None:
        """The JSON body, or None after answering with an error."""
        try:
            n = int(self.headers.get("Content-Length") or 0)
            if n > MAX_BODY:
                self._error("请求太大", 413)
                return None
            return json.loads(self.rfile.read(n) or b"{}") if n else {}
        except ValueError:
            self._error("bad json")
            return None

    def _sse(self, q: queue.Queue, first: list[tuple[str, dict]]):
        """Stream (event, data) pairs from q until the client goes away."""
        try:
            self.send_response(200)
            self.send_header("Content-Type", "text/event-stream; charset=utf-8")
            self.send_header("Cache-Control", "no-store")
            self.send_header("Connection", "keep-alive")
            self.send_header("X-Accel-Buffering", "no")
            self.end_headers()
            for ev, data in first:
                self._push(ev, data)
            while True:
                try:
                    ev, data = q.get(timeout=15)
                except queue.Empty:
                    self.wfile.write(b": ping\n\n")
                    self.wfile.flush()
                    continue
                self._push(ev, data)
        except (BrokenPipeError, ConnectionResetError, OSError):
            pass
        finally:
            self.close_connection = True

    def _push(self, ev: str, data: dict):
        self.wfile.write(f"event: {ev}\ndata: {json.dumps(data, ensure_ascii=False)}\n\n".encode("utf-8"))
        self.wfile.flush()

    def _run(self, fn, *args):
        """Answer with fn(*args), mapping errors to HTTP codes."""
        try:
            return self._json(fn(*args))
        except ValueError as e:
            return self._error(str(e))
        except LookupError:
            return self._error("not found", 404)
        except TimeoutError as e:
            return self._error(str(e) or "超时", 504)
        except Exception as e:  # RPC failures from an agent
            return self._error(f"{type(e).__name__}: {e}", 500)


class Hub:
    def __init__(self, api: Api, port: int):
        self.api, self.port = api, port
        # Pages from other sites cannot read this token, so they cannot send tasks.
        self.token = secrets.token_urlsafe(24)
        self.allowed_hosts = {f"127.0.0.1:{port}", f"localhost:{port}"}


def make_handler(hub: Hub):
    store = hub.api.store

    class Handler(BaseHandler):
        def _ok(self, get: bool) -> bool:
            if self.headers.get("Host", "") not in hub.allowed_hosts:
                self._error("forbidden host", 403)
                return False
            if self.headers.get("X-Center-Token") == hub.token or (get and self._query().get("t") == hub.token):
                return True
            self._error("missing token", 403)
            return False

        def do_GET(self):
            path = urlparse(self.path).path
            if path in ("/", "/index.html"):
                if self.headers.get("Host", "") not in hub.allowed_hosts:
                    return self._error("forbidden host", 403)
                return self._page("index.html", hub.token)
            if path.startswith("/static/"):
                return self._static(path)
            if not self._ok(True):
                return
            if path == "/api/events":
                q = store.subscribe()
                try:
                    return self._sse(q, [("snapshot", {"sessions": store.snapshot()})])
                finally:
                    store.unsubscribe(q)
            if path in GET_API:
                return self._run(hub.api.call, GET_API[path], self._query())
            return self._error("not found", 404)

        def do_POST(self):
            if not self._ok(False):
                return
            path = urlparse(self.path).path
            body = self._body()
            if body is None:
                return
            if path in POST_API:
                return self._run(hub.api.call, POST_API[path], body)
            return self._error("not found", 404)

    return Handler


def serve(hub: Hub, host: str = "127.0.0.1"):
    httpd = ThreadingHTTPServer((host, hub.port), make_handler(hub))
    httpd.daemon_threads = True
    return httpd
