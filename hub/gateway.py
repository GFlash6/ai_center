"""The gateway on the VPS: nodes dial in over WebSocket, browsers log in over HTTPS.

It keeps only a summary of every node's sessions (for the list) and forwards everything else:
opening a session, sending, approving, uploading all become calls to the node that owns the session.
Global session keys are "<node>/<local key>", e.g. "desk/claude:bb8c…".
"""
from __future__ import annotations

import hashlib
import hmac
import json
import os
import queue
import secrets
import socket
import ssl
import threading
import time
from http.server import ThreadingHTTPServer
from urllib.parse import urlparse

from . import ws
from .api import doc_text
from .drivers import HUB_COMMANDS, MODES
from .server import GET_API, POST_API, WEB_DIR, BaseHandler

SESSION_DAYS = 30
LOGIN_FAILS, LOGIN_LOCK = 5, 15 * 60
CALL_TIMEOUT = {"task": 120, "upload": 120, "read_file": 120, "session": 60}


# ------------------------------------------------------------------ secrets
def hash_password(pw: str) -> str:
    salt = secrets.token_bytes(16)
    return f"pbkdf2${salt.hex()}${hashlib.pbkdf2_hmac('sha256', pw.encode(), salt, 200_000).hex()}"


def check_password(pw: str, stored: str) -> bool:
    try:
        _, salt, digest = stored.split("$")
    except ValueError:
        return False
    got = hashlib.pbkdf2_hmac("sha256", pw.encode(), bytes.fromhex(salt), 200_000).hex()
    return hmac.compare_digest(got, digest)


def sha256(s: str) -> str:
    return hashlib.sha256(s.encode()).hexdigest()


# ------------------------------------------------------------------ nodes
class NodeState:
    def __init__(self, nid: str, label: str):
        self.id, self.label = nid, label
        self.ws: ws.WebSocket | None = None
        self.info: dict = {}
        self.sessions: dict[str, dict] = {}     # local key -> summary
        self.calls: dict[int, tuple] = {}       # id -> (event, slot, socket)
        self.lock = threading.Lock()
        self.next_id = 0
        self.seen = 0.0

    @property
    def online(self) -> bool:
        return self.ws is not None

    def call(self, method: str, params: dict, timeout: float | None = None) -> dict:
        sock = self.ws
        if not sock:
            raise ValueError(f"「{self.label}」不在线")
        ev, slot = threading.Event(), {}
        with self.lock:
            self.next_id += 1
            rid = self.next_id
            self.calls[rid] = (ev, slot, sock)
        try:
            try:
                sock.send({"t": "req", "id": rid, "m": method, "p": params})
            except ws.Closed:
                raise ValueError(f"「{self.label}」连接已断开") from None
            if not ev.wait(timeout or CALL_TIMEOUT.get(method, 45)):
                raise TimeoutError(f"「{self.label}」没有及时回应")
        finally:
            with self.lock:
                self.calls.pop(rid, None)
        if "e" in slot:
            raise ValueError(slot["e"])
        return slot.get("r") or {}

    def resolve(self, rid, msg: dict):
        with self.lock:
            c = self.calls.get(rid)
        if c:
            c[1].update(msg)
            c[0].set()

    def fail_calls(self, sock):
        with self.lock:
            calls = [c for c in self.calls.values() if c[2] is sock]
        for ev, slot, _ in calls:
            slot["e"] = f"「{self.label}」连接已断开"
            ev.set()


class Gateway:
    def __init__(self, cfg: dict, data_dir: str):
        self.cfg, self.dir = cfg, data_dir
        self.nodes = {nid: NodeState(nid, n.get("label") or nid) for nid, n in (cfg.get("nodes") or {}).items()}
        self.subs: set[queue.Queue] = set()
        self.lock = threading.Lock()
        self.brain = None            # set by gateway.py when a brain is configured
        self.clawbot = None          # WeChat ClawBot channel, likewise
        self.feishu = None           # Feishu channel, likewise
        self.fails: dict[str, list] = {}         # ip -> [count, locked_until]
        self.sessions_path = os.path.join(data_dir, "sessions.json")
        try:
            with open(self.sessions_path) as f:
                self.web_sessions: dict[str, dict] = json.load(f)
        except (OSError, ValueError):
            self.web_sessions = {}
        threading.Thread(target=self._pinger, daemon=True, name="pinger").start()
        from .xferhub import XferHub
        self.xfer = XferHub(self, data_dir)     # direct file transfer: signalling only

    # ---- browsers -------------------------------------------------------
    def subscribe(self) -> queue.Queue:
        q: queue.Queue = queue.Queue(maxsize=5000)
        with self.lock:
            self.subs.add(q)
        return q

    def unsubscribe(self, q):
        with self.lock:
            self.subs.discard(q)

    def publish(self, ev: str, data: dict):
        with self.lock:
            subs = list(self.subs)
        for q in subs:
            try:
                q.put_nowait((ev, data))
            except queue.Full:
                pass

    def summary(self, node: NodeState, s: dict) -> dict:
        return dict(s, key=f"{node.id}/{s['key']}", node=node.id, nodeLabel=node.label, nodeOnline=node.online)

    def snapshot(self) -> list[dict]:
        head = [self.brain.summary()] if self.brain else []
        return head + [self.summary(n, s) for n in self.nodes.values() for s in list(n.sessions.values())]

    def nodes_public(self) -> list[dict]:
        out = []
        for n in self.nodes.values():
            info = {k: n.info.get(k) for k in ("os", "agents", "cwds", "home", "allowDirs", "maxMode", "version", "xfer")}
            out.append(dict(info, id=n.id, label=n.label, online=n.online, agents=info["agents"] or {}, cwds=info["cwds"] or []))
        return out

    def _publish_node(self, node: NodeState):
        self.publish("nodes", {"nodes": self.nodes_public()})
        if node.sessions:
            self.publish("upsert", {"sessions": [self.summary(node, s) for s in node.sessions.values()]})

    # ---- node connections -------------------------------------------------
    def node_auth(self, nid: str, auth: str) -> NodeState | None:
        conf = (self.cfg.get("nodes") or {}).get(nid)
        tok = auth[7:] if auth.startswith("Bearer ") else ""
        if not conf or not tok or not hmac.compare_digest(sha256(tok), conf.get("token", "")):
            return None
        return self.nodes.get(nid)

    def node_loop(self, node: NodeState, sock: ws.WebSocket, addr: str):
        try:
            hello = sock.recv()
        except ws.Closed:
            return
        if hello.get("t") != "hello":
            sock.close()
            return
        old, node.ws = node.ws, sock
        if old:
            old.close()
        node.info = hello.get("info") or {}
        node.seen = time.time()
        print(f"[节点] {node.id}（{node.label}）上线：{addr}")
        reason = "?"
        try:
            while True:
                msg = sock.recv()
                node.seen = time.time()
                t = msg.get("t")
                if t == "ev":
                    self._node_event(node, msg.get("ev", ""), msg.get("d") or {})
                elif t == "res":
                    node.resolve(msg.get("id"), msg)
                elif t == "info":
                    node.info = msg.get("info") or node.info
                    self.publish("nodes", {"nodes": self.nodes_public()})
        except ws.Closed as e:
            reason = str(e)
        finally:
            node.fail_calls(sock)
            sock.close()
            if node.ws is sock:
                node.ws = None
                print(f"[节点] {node.id} 离线（{reason}）")
                self._publish_node(node)
                if self.brain:
                    self.brain.on_node(node, False)

    def _node_event(self, node: NodeState, ev: str, d: dict):
        pre = lambda k: f"{node.id}/{k}"  # noqa: E731
        if ev == "snapshot":
            fresh = {s["key"]: s for s in d.get("sessions", [])}
            gone = [k for k in node.sessions if k not in fresh]
            node.sessions = fresh
            if gone:
                self.publish("remove", {"keys": [pre(k) for k in gone]})
            self._publish_node(node)
            if self.brain:
                self.brain.on_sessions(node, list(fresh.values()))
        elif ev == "upsert":
            for s in d.get("sessions", []):
                node.sessions[s["key"]] = s
            self.publish("upsert", {"sessions": [self.summary(node, s) for s in d.get("sessions", [])]})
            if self.brain:
                self.brain.on_sessions(node, d.get("sessions", []))
        elif ev == "remove":
            for k in d.get("keys", []):
                node.sessions.pop(k, None)
            self.publish("remove", {"keys": [pre(k) for k in d.get("keys", [])]})
        elif ev in ("msgs", "stream"):
            self.publish(ev, dict(d, key=pre(d.get("key", ""))))
        elif ev == "redirect":
            self.publish(ev, dict(d, **{k: pre(d[k]) for k in ("from", "to") if d.get(k)}))
        elif ev == "xfer":
            self.xfer.on_event(node, d)

    def _pinger(self):
        while True:
            time.sleep(ws.PING_EVERY)
            for n in list(self.nodes.values()):
                sock = n.ws
                if sock:
                    try:
                        sock.ping()
                    except ws.Closed:
                        pass

    # ---- API ------------------------------------------------------------
    def _node(self, nid: str) -> NodeState:
        n = self.nodes.get(nid or "")
        if not n:
            raise ValueError("没有这台电脑")
        return n

    def _split(self, key: str) -> tuple[NodeState, str]:
        nid, _, local = (key or "").partition("/")
        n = self.nodes.get(nid)
        if not n or not local:
            raise ValueError("会话不存在")
        return n, local

    def call(self, method: str, p: dict) -> dict:
        if method == "sessions":
            return {"sessions": self.snapshot()}
        if method == "config":
            return {"nodes": self.nodes_public(), "hubCommands": HUB_COMMANDS, "modes": list(MODES), "multi": True,
                    "brain": bool(self.brain), "clawbot": bool(self.clawbot), "feishu": bool(self.feishu)}
        if method.startswith("clawbot"):
            if not self.clawbot:
                raise ValueError("网关没有开启微信 ClawBot（python3 gateway.py clawbot）")
            cb = self.clawbot
            if method == "clawbot_login":
                return cb.start_login()
            if method == "clawbot_verify":
                cb.verify(str(p.get("code", "")))
            elif method == "clawbot_logout":
                cb.logout()
            return cb.login_status()
        if method.startswith("feishu"):
            if not self.feishu:
                raise ValueError("网关没有开启飞书（python3 gateway.py feishu）")
            fs = self.feishu
            if method == "feishu_login":
                return fs.start_login()
            if method == "feishu_logout":
                fs.logout()
            return fs.login_status()
        if method == "options":
            return self._node(p.get("node", "")).call("options", {"agent": p.get("agent", "")})
        if method == "xfer_list":
            return self.xfer.list()
        if method == "xfer_start":
            return self.xfer.start(p.get("from", ""), p.get("to", ""), p.get("path", ""), p.get("destDir", ""),
                                   p.get("_who") or "web", p.get("debug") if isinstance(p.get("debug"), dict) else None)
        if method == "xfer_cancel":
            return self.xfer.cancel(p.get("id", ""))
        if method == "doc":
            return self.read_doc(p.get("node", ""), p.get("path", ""))
        if method in ("task", "upload", "read_file"):
            node = self._node(p.pop("node", ""))
            r = node.call(method, p)
            if method == "task":
                r["keys"] = [f"{node.id}/{k}" for k in r.get("keys", [])]
            return r
        if (p.get("key") or "").startswith("brain/"):
            return self._brain_call(method, p)
        node, local = self._split(p.get("key", ""))
        r = node.call(method, dict(p, key=local))
        if method == "session" and r.get("session"):
            r["session"] = self.summary(node, r["session"])
        if r.get("key"):
            r["key"] = f"{node.id}/{r['key']}"
        return r

    def read_doc(self, node_id: str, path: str) -> dict:
        """A text document from a computer, for the markdown viewer and the brain's show_doc.
        Computers older than 2.2 have no "doc" call: read the file whole and decode it here. They answer an
        unknown call with "版本太旧", or, from a gateway, with "会话不存在" (it gets checked as a session call)."""
        node = self._node(node_id)
        try:
            return node.call("doc", {"path": path})
        except ValueError as e:
            if "版本太旧" not in str(e) and str(e) != "会话不存在":
                raise
        return doc_text(node.call("read_file", {"path": path}))

    def _brain_call(self, method: str, p: dict) -> dict:
        if not self.brain:
            raise ValueError("网关没有配置大脑（python3 gateway.py brain）")
        if method == "session":
            return self.brain.session()
        if method == "send":
            if p.get("attachments"):
                raise ValueError("大脑暂不支持附件")
            return self.brain.submit(p.get("prompt", ""))
        if method == "interrupt":
            self.brain.interrupt()
            return {"ok": True}
        if method in ("settings", "close"):
            return {"ok": True}
        raise ValueError("大脑不支持这个操作")

    # ---- logins ---------------------------------------------------------
    def login(self, ip: str, password: str) -> str | None:
        now = time.time()
        f = self.fails.setdefault(ip, [0, 0.0])
        if f[1] > now:
            raise ValueError(f"尝试太多次，{int((f[1] - now) / 60) + 1} 分钟后再试")
        if not check_password(password, self.cfg.get("password", "")):
            f[0] += 1
            if f[0] >= LOGIN_FAILS:
                f[:] = [0, now + LOGIN_LOCK]
            time.sleep(1)
            return None
        self.fails.pop(ip, None)
        cookie = secrets.token_urlsafe(32)
        with self.lock:
            self.web_sessions = {k: v for k, v in self.web_sessions.items() if v["exp"] > now}
            self.web_sessions[sha256(cookie)] = {"token": secrets.token_urlsafe(24), "exp": now + SESSION_DAYS * 86400}
            self._save_sessions()
        return cookie

    def logout(self, cookie: str):
        with self.lock:
            if self.web_sessions.pop(sha256(cookie or ""), None):
                self._save_sessions()

    def logout_token(self, token: str):
        """Log out an app (the mini program), which holds only the page token, not the cookie."""
        with self.lock:
            gone = [k for k, v in self.web_sessions.items() if token and hmac.compare_digest(v["token"], token)]
            for k in gone:
                del self.web_sessions[k]
            if gone:
                self._save_sessions()

    def page_token(self, cookie: str) -> str | None:
        s = self.web_sessions.get(sha256(cookie or ""))
        return s["token"] if s and s["exp"] > time.time() else None

    def token_ok(self, token: str) -> bool:
        if not token:
            return False
        now = time.time()
        return any(hmac.compare_digest(v["token"], token) and v["exp"] > now for v in list(self.web_sessions.values()))

    def _save_sessions(self):
        tmp = self.sessions_path + ".tmp"
        fd = os.open(tmp, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)
        with os.fdopen(fd, "w") as f:
            json.dump(self.web_sessions, f)
        os.replace(tmp, self.sessions_path)


# ------------------------------------------------------------------ HTTP
def make_handler(gw: Gateway):
    class Handler(BaseHandler):
        timeout = 60     # an idle keep-alive connection gives its thread back after this

        def _cookie(self) -> str:
            for part in self.headers.get("Cookie", "").split(";"):
                k, _, v = part.strip().partition("=")
                if k == "center_s":
                    return v
            return ""

        def _authed(self, get: bool) -> bool:
            tok = self.headers.get("X-Center-Token") or (self._query().get("t", "") if get else "")
            if gw.token_ok(tok):
                return True
            self._error("请先登录", 401)
            return False

        def _ws_events(self, sock: ws.WebSocket, token: str):
            """The same events as /api/events, over a WebSocket: the WeChat mini program has no EventSource.

            Each message is {"ev": name, "d": data}. Whatever the client sends is read and ignored (it only
            keeps the connection alive). Ends when the client goes away or the login is revoked.
            """
            q = gw.subscribe()

            def reader():
                try:
                    while True:
                        sock.recv()
                except ws.Closed:
                    pass
                finally:
                    sock.close()
                    try:
                        q.put_nowait(None)
                    except queue.Full:
                        pass

            try:
                sock.send({"ev": "snapshot", "d": {"sessions": gw.snapshot()}})
                sock.send({"ev": "nodes", "d": {"nodes": gw.nodes_public()}})
                threading.Thread(target=reader, daemon=True, name="app-ws").start()
                while not sock.closed:
                    try:
                        item = q.get(timeout=ws.PING_EVERY)
                    except queue.Empty:
                        if not gw.token_ok(token):
                            break
                        sock.ping()
                        continue
                    if item is None:
                        break
                    sock.send({"ev": item[0], "d": item[1]})
            except ws.Closed:
                pass
            finally:
                gw.unsubscribe(q)
                sock.close()

        def do_GET(self):
            path = urlparse(self.path).path
            if path == "/node":
                node = gw.node_auth(self.headers.get("X-Node-Id", ""), self.headers.get("Authorization", ""))
                if not node:
                    return self._error("节点名或令牌不对", 401)
                sock = ws.accept(self)
                if sock:
                    gw.node_loop(node, sock, self.client_address[0])
                return
            if path in ("/", "/index.html"):
                tok = gw.page_token(self._cookie())
                return self._page("index.html", tok) if tok else self._page("login.html")
            if path == "/ca.crt":
                with open(os.path.join(gw.dir, "ca.crt"), "rb") as f:
                    return self._send(200, f.read(), "application/x-x509-ca-cert",
                                      {"Content-Disposition": 'attachment; filename="agent-center-ca.crt"'})
            if path.startswith("/static/"):
                return self._static(path)
            if not self._authed(True):
                return
            if path == "/api/events":
                q = gw.subscribe()
                try:
                    return self._sse(q, [("snapshot", {"sessions": gw.snapshot()}), ("nodes", {"nodes": gw.nodes_public()})])
                finally:
                    gw.unsubscribe(q)
            if path == "/api/ws":
                sock = ws.accept(self)
                if sock:
                    self._ws_events(sock, self._query().get("t", ""))
                return
            if path == "/api/xfer":
                return self._run(gw.call, "xfer_list", {})
            if path in GET_API:
                return self._run(gw.call, GET_API[path], self._query())
            if path == "/api/clawbot":
                return self._run(gw.call, "clawbot", {})
            if path == "/api/feishu":
                return self._run(gw.call, "feishu", {})
            return self._error("not found", 404)

        def do_POST(self):
            path = urlparse(self.path).path
            body = self._body()
            if body is None:
                return
            if path == "/login":
                try:
                    cookie = gw.login(self.client_address[0], str(body.get("password", "")))
                except ValueError as e:
                    return self._error(str(e), 429)
                if not cookie:
                    return self._error("密码不对", 401)
                if body.get("client"):      # an app (the WeChat mini program) keeps the token itself, no cookie
                    return self._json({"ok": True, "token": gw.page_token(cookie)})
                return self._send(200, b'{"ok":true}', extra={
                    "Set-Cookie": f"center_s={cookie}; Max-Age={SESSION_DAYS * 86400}; Path=/; HttpOnly; Secure; SameSite=Strict"})
            if not self._authed(False):
                return
            if path == "/logout":
                if not self._cookie():
                    gw.logout_token(self.headers.get("X-Center-Token", ""))
                gw.logout(self._cookie())
                return self._send(200, b'{"ok":true}', extra={"Set-Cookie": "center_s=; Max-Age=0; Path=/; HttpOnly; Secure; SameSite=Strict"})
            if path in POST_API:
                return self._run(gw.call, POST_API[path], body)
            if path in ("/api/clawbot/login", "/api/clawbot/verify", "/api/clawbot/logout"):
                return self._run(gw.call, "clawbot_" + path.rsplit("/", 1)[1], body)
            if path in ("/api/feishu/login", "/api/feishu/logout"):
                return self._run(gw.call, "feishu_" + path.rsplit("/", 1)[1], body)
            if path in ("/api/xfer/start", "/api/xfer/cancel"):
                body["_who"] = f"网页 {self.client_address[0]}"
                return self._run(gw.call, "xfer_" + path.rsplit("/", 1)[1], body)
            return self._error("not found", 404)

    return Handler


def make_wechat_handler(wc):
    """Plain HTTP, only /wechat: Tencent calls back over port 80 and signs every request."""
    class Handler(BaseHandler):
        timeout = 15

        def _signed(self) -> bool:
            if urlparse(self.path).path != "/wechat":
                self._error("not found", 404)
                return False
            if not wc.signed(self._query()):
                self._error("bad signature", 403)
                return False
            return True

        def do_GET(self):          # the account page checks the URL once with an echo
            if self._signed():
                self._send(200, self._query().get("echostr", "").encode(), "text/plain; charset=utf-8")

        def do_POST(self):
            if not self._signed():
                return
            n = int(self.headers.get("Content-Length") or 0)
            if n > 64 * 1024:
                return self._error("too large", 413)
            out = wc.handle(self.rfile.read(n))
            self._send(200, out.encode("utf-8"), "application/xml; charset=utf-8" if out.startswith("<xml>") else "text/plain")

    return Handler


class TLSServer(ThreadingHTTPServer):
    daemon_threads = True
    request_queue_size = 64

    def __init__(self, addr, handler, ctx: ssl.SSLContext | None, files: tuple[str, str] | None = None):
        self.ctx, self.files = ctx, files
        self.mtime, self.checked = self._mtime(), time.time()
        super().__init__(addr, handler)

    def _mtime(self) -> float:
        try:
            return max(os.path.getmtime(f) for f in self.files) if self.files else 0.0
        except OSError:
            return 0.0

    def _reload(self):
        """Pick up a renewed certificate (e.g. Let's Encrypt) without a restart; checked once a minute at most."""
        now = time.time()
        if not self.files or now - self.checked < 60:
            return
        self.checked = now
        m = self._mtime()
        if m and m != self.mtime:
            try:
                self.ctx = tls_context(*self.files)
                self.mtime = m
                print(f"[网关] 已重新加载证书 {self.files[0]}")
            except (OSError, ssl.SSLError) as e:
                print(f"[网关] 证书重新加载失败，继续用旧的：{e}")

    def get_request(self):
        sock, addr = self.socket.accept()
        self._reload()
        if self.ctx:   # the TLS handshake happens in the request thread, so a slow client cannot stall accept()
            sock = self.ctx.wrap_socket(sock, server_side=True, do_handshake_on_connect=False)
        return sock, addr

    def finish_request(self, request, client_address):
        if self.ctx:
            request.settimeout(10)
            try:
                request.do_handshake()
            except (OSError, ssl.SSLError):
                return
            request.settimeout(None)
        super().finish_request(request, client_address)

    def handle_error(self, request, client_address):
        pass       # scanners and dropped connections; nothing to log


def tls_context(cert: str, key: str) -> ssl.SSLContext:
    ctx = ssl.SSLContext(ssl.PROTOCOL_TLS_SERVER)
    ctx.minimum_version = ssl.TLSVersion.TLSv1_2
    ctx.load_cert_chain(cert, key)
    return ctx


def serve(gw: Gateway, host: str, port: int, cert: str | None, key: str | None, reload: bool = False) -> TLSServer:
    """reload: watch cert/key for changes (for a certificate that renews itself, like the mini program's domain)."""
    ctx = tls_context(cert, key) if cert else None
    fam = socket.AF_INET6 if ":" in host else socket.AF_INET
    TLSServer.address_family = fam
    return TLSServer((host, port), make_handler(gw), ctx, (cert, key) if cert and reload else None)


__all__ = ["Gateway", "serve", "hash_password", "sha256", "WEB_DIR"]
