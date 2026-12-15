"""Talk to the brain from Feishu (飞书 / Lark), through a self-built app's bot over Feishu's long connection.

Set up like ClawBot: scan a QR code on the web page and Feishu creates the bot for you. This is the app
registration device flow that Feishu's own OpenClaw installer (@larksuite/openclaw-lark-tools) uses:

  register POST accounts.feishu.cn/oauth/v1/app/registration  action=begin, archetype=PersonalAgent
                -> verification_uri_complete (the QR code), device_code, interval, expire_in
           POST … action=poll, device_code  -> authorization_pending … then client_id (app_id), client_secret
                and user_info.open_id of whoever scanned, who becomes the only person listened to

An existing self-built app works too (gateway.py feishu --app-id …); its owner then binds with 「绑定 XXXX」.
The gateway dials out to Feishu, as the official SDK does, so no public port or callback URL is needed:

  connect  POST /callback/ws/endpoint {AppID, AppSecret}      -> a wss:// URL (with device_id, service_id)
           then WebSocket binary frames, each one protobuf `Frame` (pbbp2 below):
             control (method 0): we send {type: ping} every PingInterval; the pong may carry new ClientConfig
             data    (method 1): {type: event} with a JSON event as payload (split in `sum` parts when large);
                                 we answer each with the same frame, payload {"code": 200}
  receive  event im.message.receive_v1 (a user's direct message to the bot)
  send     POST /open-apis/im/v1/messages?receive_id_type=open_id with a tenant_access_token
  media    GET  /open-apis/im/v1/messages/{id}/resources/{key}; POST /open-apis/im/v1/images | /files

Only the owner is listened to. Unlike ClawBot, Feishu lets a bot send
as many messages as it likes, so nothing is held back; messages that come close together are merged, and
urgent ones (a session waiting for you, a failure) go out at once.
"""
from __future__ import annotations

import json
import os
import queue
import random
import re
import secrets
import threading
import time
import urllib.error
import urllib.request
import uuid
from collections import deque
from urllib.parse import parse_qs, quote, urlparse

from . import ws
from .clawbot import qr_svg
from .mdtext import feishu as feishu_md, plain

BASE = {"feishu": "https://open.feishu.cn", "lark": "https://open.larksuite.com"}
ACCOUNTS = {"feishu": "https://accounts.feishu.cn", "lark": "https://accounts.larksuite.com"}
REGISTER = "/oauth/v1/app/registration"
MAX_IN = 25 * 1024 * 1024                  # what the brain keeps as an attachment
MAX_IMAGE = 10 * 1024 * 1024               # Feishu's limits for uploads
MAX_FILE = 30 * 1024 * 1024
IMAGE_EXT = (".png", ".jpg", ".jpeg", ".gif", ".webp", ".bmp", ".tiff", ".ico")
FILE_TYPE = {".pdf": "pdf", ".doc": "doc", ".docx": "doc", ".xls": "xls", ".xlsx": "xls", ".ppt": "ppt",
             ".pptx": "ppt", ".mp4": "mp4", ".opus": "opus"}
CHUNK = 8000                               # characters per message; Feishu allows far more, phones do not
MERGE = 2.0                                # ordinary messages arriving within this many seconds go out as one
BUSY_MERGE = 10.0                          # ... and within this many when the last minute was already busy
BUSY_COUNT = 12                            # messages sent in the last minute that count as busy
SEND_GAP = 0.25                            # Feishu allows 5 messages a second to one person
PENDING_TTL = 30 * 60                      # a picture sent alone waits this long for the words that go with it
MAX_BIND_FAILS = 20
TOKEN_BAD = {99991661, 99991663, 99991664, 99991668, 99991671}
URGENT = ("需要你确认", "等你确认", "等用户确认", "需要确认", "⏳")
VIA = "feishu"


# ---- protobuf: just the Frame message of the long connection (pbbp2.proto) ------------------
#   Frame {1 SeqID uint64, 2 LogID uint64, 3 service int32, 4 method int32, 5 headers repeated Header,
#          6 payload_encoding string, 7 payload_type string, 8 payload bytes, 9 LogIDNew string}
#   Header {1 key string, 2 value string}
def _varint(n: int) -> bytes:
    n &= 0xFFFFFFFFFFFFFFFF
    out = bytearray()
    while True:
        b = n & 0x7F
        n >>= 7
        out.append(b | (0x80 if n else 0))
        if not n:
            return bytes(out)


def _ld(field: int, data: bytes) -> bytes:
    return _varint(field << 3 | 2) + _varint(len(data)) + data


def _fields(buf: bytes):
    i = 0
    while i < len(buf):
        key, i = _read_varint(buf, i)
        field, wt = key >> 3, key & 7
        if wt == 0:
            v, i = _read_varint(buf, i)
        elif wt == 2:
            n, i = _read_varint(buf, i)
            v, i = buf[i:i + n], i + n
        elif wt == 1:
            v, i = buf[i:i + 8], i + 8
        elif wt == 5:
            v, i = buf[i:i + 4], i + 4
        else:
            raise ValueError(f"protobuf wire type {wt}")
        yield field, v


def _read_varint(buf: bytes, i: int) -> tuple[int, int]:
    n = shift = 0
    while True:
        if i >= len(buf):
            raise ValueError("truncated varint")
        b = buf[i]
        i += 1
        n |= (b & 0x7F) << shift
        shift += 7
        if not b & 0x80:
            return n, i


def encode_frame(f: dict) -> bytes:
    out = bytearray()
    for field, name in ((1, "seq"), (2, "log"), (3, "service"), (4, "method")):   # proto2 "required": always written
        out += _varint(field << 3) + _varint(int(f.get(name) or 0))
    for k, v in f.get("headers") or []:
        out += _ld(5, _ld(1, k.encode()) + _ld(2, v.encode()))
    for field, name in ((6, "encoding"), (7, "ptype")):
        if f.get(name):
            out += _ld(field, f[name].encode())
    if f.get("payload") is not None:
        out += _ld(8, f["payload"])
    if f.get("log_new"):
        out += _ld(9, f["log_new"].encode())
    return bytes(out)


def decode_frame(buf: bytes) -> dict:
    f: dict = {"seq": 0, "log": 0, "service": 0, "method": 0, "headers": [], "payload": b""}
    names = {1: "seq", 2: "log", 3: "service", 4: "method"}
    for field, v in _fields(buf):
        if field in names:
            f[names[field]] = v
        elif field == 5:
            h = dict(_fields(v))
            f["headers"].append((h.get(1, b"").decode(), h.get(2, b"").decode()))
        elif field == 6:
            f["encoding"] = v.decode()
        elif field == 7:
            f["ptype"] = v.decode()
        elif field == 8:
            f["payload"] = v
        elif field == 9:
            f["log_new"] = v.decode()
    return f


def _header(f: dict, key: str) -> str:
    return next((v for k, v in f["headers"] if k == key), "")


# ---- helpers ------------------------------------------------------------------------------------
def credentials(cfg: dict) -> tuple[str, str]:
    """app_id and app_secret from gateway.json, else from FEISHU_APP_ID / FEISHU_APP_SECRET."""
    return ((cfg.get("app_id") or os.environ.get("FEISHU_APP_ID") or "").strip(),
            (cfg.get("app_secret") or os.environ.get("FEISHU_APP_SECRET") or "").strip())


def new_bind_code() -> str:
    return "".join(secrets.choice("ABCDEFGHJKLMNPQRSTUVWXYZ23456789") for _ in range(8))


def split(text: str, limit: int = CHUNK) -> list[str]:
    out, cur = [], ""
    for line in text.split("\n"):
        while len(line) > limit:
            if cur:
                out.append(cur)
                cur = ""
            out.append(line[:limit])
            line = line[limit:]
        cand = f"{cur}\n{line}" if cur else line
        if len(cand) > limit:
            out.append(cur)
            cur = line
        else:
            cur = cand
    if cur.strip():
        out.append(cur)
    return [c for c in out if c.strip()]


def level(role: str, text: str) -> int:
    """2 urgent (someone must confirm), 1 alert (failure), 0 ordinary."""
    if any(w in text for w in URGENT):
        return 2
    if role == "error" or text.lstrip("【大脑】").startswith(("❌", "⚠")):
        return 1
    return 0


class Feishu:
    def __init__(self, brain, cfg: dict, save, data_dir: str):
        self.brain, self.cfg, self.save = brain, cfg, save
        self.app_id, self.secret = credentials(cfg)
        self.opener = urllib.request.build_opener(urllib.request.ProxyHandler({}))
        self.lock = threading.Lock()
        self.tok, self.tok_exp = "", 0.0
        self.seen: dict[str, float] = {}
        self.parts: dict[str, list] = {}               # message_id -> [time, parts] of a split event
        self.pending: list[tuple[float, str]] = []      # (time, attachment line) waiting for words
        self.inbox: queue.Queue = queue.Queue()          # events, handled one by one in order
        self.out: queue.Queue = queue.Queue()            # (level, text) for the owner
        self.sent: deque = deque(maxlen=60)              # times of recent sends
        self.last_send = 0.0
        self.state, self.error = "未连接", ""
        self.sock: ws.WebSocket | None = None
        self.login: dict | None = None
        self.gen = 0                       # bumps when new credentials replace the old, ending the old connection
        brain.listeners.append(self._on_brain)
        for target, name in ((self._handle_loop, "feishu-in"), (self._sender, "feishu-send")):
            threading.Thread(target=target, daemon=True, name=name).start()
        if self.app_id and self.secret:
            self._need_owner()
            self._start()

    @property
    def base(self) -> str:
        return (self.cfg.get("api_base") or BASE.get(self.cfg.get("domain"), BASE["feishu"])).rstrip("/")

    def _accounts(self, domain: str) -> str:
        return (self.cfg.get("accounts_base") or ACCOUNTS.get(domain, ACCOUNTS["feishu"])).rstrip("/")

    @property
    def ready(self) -> bool:
        return bool(self.cfg.get("owner") and self.app_id and self.secret)

    def _need_owner(self):
        """Credentials typed in by hand say nothing about who you are: then you bind with a one-time code."""
        if not self.cfg.get("owner") and not self.cfg.get("bind_code"):
            self.cfg["bind_code"] = new_bind_code()
            self.save()

    # ---- login: scan a QR code and Feishu creates the bot ------------------------------
    def _register(self, accounts: str, form: dict) -> dict:
        data = "&".join(f"{k}={quote(str(v))}" for k, v in form.items()).encode()
        req = urllib.request.Request(accounts + REGISTER, data=data, method="POST",
                                     headers={"Content-Type": "application/x-www-form-urlencoded"})
        try:
            with self.opener.open(req, timeout=15) as f:
                return json.loads(f.read() or b"{}")
        except urllib.error.HTTPError as e:        # "authorization_pending" and friends come as 4xx with JSON
            try:
                return json.loads(e.read(65536) or b"{}")
            except ValueError:
                raise RuntimeError(f"HTTP {e.code}") from None

    def start_login(self) -> dict:
        accounts = self._accounts("feishu")
        init = self._register(accounts, {"action": "init"})
        if "client_secret" not in (init.get("supported_auth_methods") or []):
            raise ValueError(f"飞书暂时不支持扫码创建机器人：{init}")
        r = self._register(accounts, {"action": "begin", "archetype": "PersonalAgent", "auth_method": "client_secret",
                                      "request_user_info": "open_id"})
        if not r.get("verification_uri_complete") or not r.get("device_code"):
            raise ValueError(f"拿不到二维码：{r.get('error') or r}")
        with self.lock:
            self.login = {"id": uuid.uuid4().hex, "status": "wait", "message": "", "url": r["verification_uri_complete"],
                          "device": r["device_code"], "interval": int(r.get("interval") or 5), "accounts": accounts,
                          "domain": "feishu", "until": time.time() + int(r.get("expire_in") or 600)}
            self.login["svg"] = qr_svg(self.login["url"])
            login_id = self.login["id"]
        threading.Thread(target=self._login_poll, args=(login_id,), daemon=True, name="feishu-login").start()
        return self.login_status()

    def login_status(self) -> dict:
        with self.lock:
            lg = dict(self.login) if self.login else None
        out = {"state": self.state, "error": self.error, "connected": self.state == "已连接", "bound": self.ready,
               "hasApp": bool(self.app_id and self.secret), "fromEnv": not self.cfg.get("app_id") and bool(self.app_id),
               "bindCode": "" if self.cfg.get("owner") else self.cfg.get("bind_code", "")}
        if lg:
            out["login"] = {k: lg.get(k) for k in ("status", "message", "svg", "url")}
        return out

    def _set_login(self, **kv):
        with self.lock:
            if self.login:
                self.login.update(kv)

    def _login_poll(self, login_id: str):
        while True:
            with self.lock:
                lg = self.login
                if not lg or lg["id"] != login_id:
                    return
                if time.time() > lg["until"]:
                    lg.update(status="timeout", message="二维码超时，请重新开始")
                    return
                interval, accounts, device = lg["interval"], lg["accounts"], lg["device"]
            time.sleep(interval)
            try:
                r = self._register(accounts, {"action": "poll", "device_code": device})
            except (OSError, urllib.error.URLError, ValueError, RuntimeError):
                continue
            brand = (r.get("user_info") or {}).get("tenant_brand")
            if brand == "lark" and lg["domain"] != "lark":         # Lark tenants finish on Lark's servers
                self._set_login(domain="lark", accounts=self._accounts("lark"))
                continue
            if r.get("client_id") and r.get("client_secret"):
                self.gen += 1
                self.cfg.update(app_id=r["client_id"], app_secret=r["client_secret"], domain=lg["domain"],
                                owner=(r.get("user_info") or {}).get("open_id") or "", enabled=True)
                for k in ("bind_code", "bind_fails"):
                    self.cfg.pop(k, None)
                with self.lock:
                    self.tok = ""
                self.app_id, self.secret = r["client_id"], r["client_secret"]
                self._need_owner()
                self.save()
                self._set_login(status="confirmed", message="已创建飞书机器人", svg="")
                print(f"[飞书] 已创建机器人 app={self.app_id[:10]}…" + ("" if self.cfg.get("owner") else "（没拿到你的身份，需要发绑定码）"))
                self._start()
                if self.ready:
                    self.out.put((0, "飞书已连接。直接给我发消息就能安排任务；任务完成、失败或需要你确认时我会通知你。\n发 /帮助 看直连命令。"))
                return
            err = r.get("error") or ""
            if err == "authorization_pending" or not err:
                continue
            if err == "slow_down":
                self._set_login(interval=interval + 5)
            elif err == "access_denied":
                self._set_login(status="failed", message="你在飞书上取消了，请重新开始")
                return
            elif err == "expired_token":
                self._set_login(status="timeout", message="二维码过期了，请重新开始")
                return
            else:
                self._set_login(status="failed", message=f"创建失败：{err} {r.get('error_description') or ''}".strip())
                return

    def logout(self):
        """Forget the bot here. The app itself stays in Feishu (飞书开放平台 → 开发者后台 can delete it)."""
        self.gen += 1
        for k in ("app_id", "app_secret", "owner", "bind_code", "bind_fails", "domain"):
            self.cfg.pop(k, None)
        self.save()
        self.app_id, self.secret = credentials(self.cfg)     # environment variables, if any, still apply
        with self.lock:
            self.tok, self.login = "", None
        sock = self.sock
        if sock:
            sock.close()
        self.state, self.error = "未连接", ""
        if self.app_id and self.secret:
            self._need_owner()
            self._start()

    # ---- HTTP -------------------------------------------------------------------------
    def _http(self, method: str, path: str, data: bytes | None = None, headers: dict | None = None,
              timeout: float = 20) -> tuple[bytes, str]:
        req = urllib.request.Request(self.base + path, data=data, method=method, headers=headers or {})
        try:
            with self.opener.open(req, timeout=timeout) as f:
                return f.read(MAX_IN + 1), f.headers.get("Content-Type", "")
        except urllib.error.HTTPError as e:            # Feishu answers errors as JSON with a 4xx status
            body = e.read(65536)
            if "json" in (e.headers.get("Content-Type") or ""):
                return body, "application/json"
            raise RuntimeError(f"HTTP {e.code} {body[:200].decode(errors='replace')}") from None

    def _token(self) -> str:
        with self.lock:
            if self.tok and time.time() < self.tok_exp:
                return self.tok
        body, _ = self._http("POST", "/open-apis/auth/v3/tenant_access_token/internal",
                             json.dumps({"app_id": self.app_id, "app_secret": self.secret}).encode(),
                             {"Content-Type": "application/json; charset=utf-8"})
        d = json.loads(body or b"{}")
        if d.get("code") or not d.get("tenant_access_token"):
            raise RuntimeError(f"拿不到飞书令牌：{d.get('code')} {d.get('msg', '')}")
        with self.lock:
            self.tok = d["tenant_access_token"]
            self.tok_exp = time.time() + max(60, int(d.get("expire") or 7200) - 300)
            return self.tok

    def _api(self, method: str, path: str, body: dict | None = None, form: tuple | None = None, raw: bool = False,
             timeout: float = 20, _again: bool = True):
        h = {"Authorization": f"Bearer {self._token()}"}
        data = None
        if body is not None:
            data = json.dumps(body, ensure_ascii=False).encode("utf-8")
            h["Content-Type"] = "application/json; charset=utf-8"
        elif form is not None:
            data, h["Content-Type"] = _multipart(*form)
        out, ctype = self._http(method, path, data, h, timeout)
        if raw and "json" not in ctype:
            return out
        d = json.loads(out or b"{}")
        code = d.get("code") or 0
        if code in TOKEN_BAD and _again:
            with self.lock:
                self.tok = ""
            return self._api(method, path, body, form, raw, timeout, _again=False)
        if code:
            raise RuntimeError(f"飞书接口 {code} {d.get('msg', '')}")
        return d.get("data") or {}

    # ---- long connection ------------------------------------------------------------------
    def _endpoint(self) -> tuple[str, dict]:
        body, _ = self._http("POST", "/callback/ws/endpoint", json.dumps({"AppID": self.app_id, "AppSecret": self.secret}).encode(),
                             {"Content-Type": "application/json", "locale": "zh"})
        d = json.loads(body or b"{}")
        if d.get("code") or not (d.get("data") or {}).get("URL"):
            raise RuntimeError(f"飞书拒绝长连接：{d.get('code')} {d.get('msg', '')}")
        return d["data"]["URL"], d["data"].get("ClientConfig") or {}

    def _start(self):
        self.gen += 1
        self.state, self.error = "连接中", ""
        if self.sock:
            self.sock.close()                  # a connection made with the old credentials
        threading.Thread(target=self._run, args=(self.gen,), daemon=True, name="feishu-conn").start()

    def _run(self, gen: int):
        fails = 0
        while gen == self.gen:
            try:
                url, cc = self._endpoint()
                sock = ws.connect(url, {})
            except Exception as e:
                fails += 1
                self.state, self.error = "连接失败", f"{type(e).__name__}: {e}"
                if fails in (1, 5) or fails % 50 == 0:
                    print(f"[飞书] 连接失败（第 {fails} 次）：{self.error}")
                time.sleep(min(60, 2 ** min(fails, 6)) + random.random() * 2)
                continue
            if gen != self.gen:
                sock.close()
                return
            if fails or self.state != "已连接":
                print("[飞书] 长连接已建立" + ("" if self.ready else f"；还没绑定，私聊机器人发送：绑定 {self.cfg.get('bind_code')}"))
            fails = 0
            self.state, self.error = "已连接", ""
            try:
                self._session(sock, url, cc)
            except ws.Closed as e:
                if gen != self.gen:
                    return
                self.state, self.error = "重连中", f"连接断开：{e}"
                print(f"[飞书] 长连接断开（{e}），重连")
            except Exception as e:
                self.state, self.error = "重连中", f"{type(e).__name__}: {e}"
                print(f"[飞书] 长连接出错：{self.error}")
            finally:
                sock.close()
            time.sleep(1 + random.random() * 3)

    def _session(self, sock: ws.WebSocket, url: str, cc: dict):
        service = int((parse_qs(urlparse(url).query).get("service_id") or ["0"])[0] or 0)
        if self.sock and self.sock is not sock:
            self.sock.close()
        cfg = {"ping": max(10, min(int(cc.get("PingInterval") or 120), 60))}   # Feishu suggests 120 s; we stay livelier
        sock.read_timeout = cfg["ping"] * 2 + 30
        self.sock = sock
        stop = threading.Event()

        def pinger():
            while not stop.wait(cfg["ping"]):
                try:
                    sock.send_bytes(encode_frame({"service": service, "method": 0, "headers": [("type", "ping")]}))
                except ws.Closed:
                    return
        threading.Thread(target=pinger, daemon=True, name="feishu-ping").start()
        try:
            while True:
                _op, data = sock.recv_frame()
                f = decode_frame(data)
                kind = _header(f, "type")
                if f["method"] == 0:                                   # control
                    if kind == "pong" and f["payload"]:
                        try:
                            n = int(json.loads(f["payload"]).get("PingInterval") or 0)
                            if n:
                                cfg["ping"] = max(10, min(n, 60))
                                sock.read_timeout = cfg["ping"] * 2 + 30
                        except ValueError:
                            pass
                    continue
                payload = self._combine(f)
                t0 = time.time()
                if payload is not None and kind == "event":
                    self.inbox.put(payload)
                f["headers"].append(("biz_rt", str(int((time.time() - t0) * 1000))))
                f["payload"] = json.dumps({"code": 200, "headers": {}, "data": None}).encode()
                sock.send_bytes(encode_frame(f))                   # the ack: same frame, answered
        finally:
            stop.set()

    def _combine(self, f: dict) -> bytes | None:
        total = int(_header(f, "sum") or 1)
        if total <= 1:
            return f["payload"]
        mid, seq = _header(f, "message_id"), int(_header(f, "seq") or 0)
        now = time.time()
        with self.lock:
            for k in [k for k, v in self.parts.items() if now - v[0] > 10]:
                del self.parts[k]
            slot = self.parts.setdefault(mid, [now, [None] * total])
            if 0 <= seq < total:
                slot[1][seq] = f["payload"]
            if any(p is None for p in slot[1]):
                return None
            del self.parts[mid]
            return b"".join(slot[1])

    # ---- receiving ----------------------------------------------------------------------
    def _handle_loop(self):
        while True:
            payload = self.inbox.get()
            try:
                self._event(json.loads(payload))
            except Exception as e:
                print(f"[飞书] 处理消息出错：{type(e).__name__}: {e}")

    def _event(self, d: dict):
        if (d.get("header") or {}).get("event_type") != "im.message.receive_v1":
            return
        ev = d.get("event") or {}
        msg = ev.get("message") or {}
        sender = ev.get("sender") or {}
        if sender.get("sender_type") not in (None, "user") or msg.get("chat_type") != "p2p":
            return                                                     # direct messages from people only
        mid = msg.get("message_id") or (d.get("header") or {}).get("event_id") or ""
        with self.lock:
            if mid in self.seen:                                       # Feishu retries what it thinks was lost
                return
            self.seen[mid] = time.time()
            if len(self.seen) > 500:
                for k in sorted(self.seen, key=self.seen.get)[:250]:
                    del self.seen[k]
        who = (sender.get("sender_id") or {}).get("open_id") or ""
        try:
            content = json.loads(msg.get("content") or "{}")
        except ValueError:
            content = {}
        mtype = msg.get("message_type")
        text, media = self._parse(mtype, content)
        owner = self.cfg.get("owner") or ""
        if not owner:
            return self._bind(who, text)
        if who != owner:
            print(f"[飞书] 忽略非本人消息 {who[:8]}…")
            return
        if mtype == "audio":
            return self.out.put((0, "暂时听不了语音，请打字。"))
        if not text and not media:
            if mtype not in ("text", "post", "image", "file", "media"):
                self.out.put((0, f"暂时处理不了这种消息（{mtype}），请发文字、图片或文件。"))
            return
        refs, failed = [], []
        for kind, key, name in media:
            try:
                data = self.download(mid, key, kind)
                if kind == "image" and "." not in name:
                    name += ".png" if data[:8] == b"\x89PNG\r\n\x1a\n" else ".gif" if data[:4] == b"GIF8" else ".jpg"
                refs.append(self.brain.add_file(name, data, "飞书"))
            except Exception as e:
                failed.append(f"{name}：{e}")
                print(f"[飞书] 下载附件失败：{type(e).__name__}: {e}")
        if failed:
            self.out.put((1, "有附件没收下来：" + "；".join(failed)))
        if not text:
            if refs:
                self.pending += [(time.time(), r) for r in refs]
                self.out.put((0, f"收到{'图片' if all(k == 'image' for k, _, _ in media) else '附件'}。接下来告诉我要拿它做什么"
                                 "（比如“让台式机上的 Claude 看看这个报错”）。"))
            return
        now = time.time()
        refs = [r for ts, r in self.pending if now - ts < PENDING_TTL] + refs
        self.pending.clear()
        self._dispatch(text + ("\n" + "\n".join(refs) if refs else ""))

    @staticmethod
    def _parse(mtype: str, c: dict) -> tuple[str, list[tuple[str, str, str]]]:
        """(text, [(image|file, key, name)]) of a message."""
        if mtype == "text":
            return re.sub(r"@_user_\d+\s*", "", c.get("text") or "").strip(), []
        if mtype == "image":
            return "", [("image", c.get("image_key", ""), "飞书图片")] if c.get("image_key") else []
        if mtype in ("file", "media"):
            return "", [("file", c.get("file_key", ""), c.get("file_name") or "飞书文件")] if c.get("file_key") else []
        if mtype == "post":
            body = c if "content" in c else next((v for v in c.values() if isinstance(v, dict)), {})
            lines, media = ([body["title"]] if body.get("title") else []), []
            for para in body.get("content") or []:
                words = []
                for el in para or []:
                    tag = el.get("tag")
                    if tag in ("text", "a", "md", "code_block"):
                        words.append(el.get("text") or "")
                    elif tag == "at":
                        words.append("@" + (el.get("user_name") or ""))
                    elif tag == "img" and el.get("image_key"):
                        media.append(("image", el["image_key"], "飞书图片"))
                    elif tag == "media" and el.get("file_key"):
                        media.append(("file", el["file_key"], el.get("file_name") or "飞书视频.mp4"))
                lines.append("".join(words))
            return "\n".join(x for x in lines if x.strip()).strip(), media
        return "", []

    def _bind(self, who: str, text: str):
        code = self.cfg.get("bind_code") or ""
        m = re.fullmatch(r"\s*(?:绑定|bind)\s*([A-Za-z0-9]{6,})\s*", text or "")
        if code and m and secrets.compare_digest(m.group(1).upper(), code):
            self.cfg["owner"] = who
            self.cfg.pop("bind_code", None)
            self.cfg.pop("bind_fails", None)
            self.save()
            print(f"[飞书] 已绑定 {who[:8]}…")
            self.brain._show("system", "飞书已绑定，之后大脑的回复和任务通知会推送到飞书")
            self.out.put((0, "已绑定。现在可以直接给我发消息安排任务；任务完成、失败或需要你确认时我会通知你。\n发 /帮助 看直连命令。"))
            return
        if not code:
            print(f"[飞书] 未绑定，没有可用的绑定码，忽略 {who[:8]}…")
            return
        if m:
            self.cfg["bind_fails"] = self.cfg.get("bind_fails", 0) + 1
            if self.cfg["bind_fails"] >= MAX_BIND_FAILS:
                self.cfg.pop("bind_code", None)
                print("[飞书] 绑定码错误次数太多，已作废；用 gateway.py feishu --rebind 生成新的")
            self.save()
        self._send_to(who, "这个机器人还没有绑定主人。请发送「绑定 绑定码」，绑定码在网页右上角「飞书」里，或在网关上运行 python3 gateway.py feishu 查看。"
                      if not m else "绑定码不对。")

    def _dispatch(self, text: str):
        busy = self.brain.busy
        try:
            r = self.brain.submit(text, via=VIA)
        except ValueError as e:
            self.out.put((0, str(e)))
            return
        if busy and r.get("queued"):
            self.out.put((0, "大脑还在处理上一件事，这条已排队。"))

    def download(self, message_id: str, key: str, kind: str) -> bytes:
        data = self._api("GET", f"/open-apis/im/v1/messages/{quote(message_id)}/resources/{quote(key)}?type={kind}",
                         raw=True, timeout=120)
        if isinstance(data, dict):
            raise RuntimeError("飞书没有返回文件内容")
        if len(data) > MAX_IN:
            raise ValueError("太大了（上限 25 MB）")
        return data

    # ---- sending ------------------------------------------------------------------------
    def _on_brain(self, role: str, text: str, via: str):
        if via in (VIA, "event") and self.ready:
            self.out.put((level(role, text), text if role == "assistant" else "⚠ " + text))

    def _post(self, to: str, msg_type: str, content: dict):
        wait = self.last_send + SEND_GAP - time.time()
        if wait > 0:
            time.sleep(wait)
        self.last_send = time.time()
        self._api("POST", "/open-apis/im/v1/messages?receive_id_type=open_id",
                  {"receive_id": to, "msg_type": msg_type, "content": json.dumps(content, ensure_ascii=False),
                   "uuid": uuid.uuid4().hex})
        self.sent.append(time.time())

    def _send_to(self, to: str, text: str):
        """Markdown as a rich-text post; plain text if Feishu will not take that."""
        for part in split(feishu_md(text)):
            try:
                self._post(to, "post", {"zh_cn": {"content": [[{"tag": "md", "text": part}]]}})
            except RuntimeError as e:
                if "飞书接口" not in str(e):
                    raise
                self._post(to, "text", {"text": plain(part)})

    def send(self, text: str):
        if not self.ready:
            raise ValueError("飞书还没有绑定")
        self._send_to(self.cfg["owner"], text)

    def send_file(self, name: str, data: bytes, caption: str = ""):
        """Upload and send as a picture (images up to 10 MB) or as a file (up to 30 MB)."""
        if not self.ready:
            raise ValueError("飞书还没有绑定")
        ext = os.path.splitext(name.lower())[1]
        if ext in IMAGE_EXT and len(data) <= MAX_IMAGE:
            key = self._api("POST", "/open-apis/im/v1/images", form=({"image_type": "message"}, "image", name, data),
                            timeout=120).get("image_key")
            msg = ("image", {"image_key": key})
        else:
            if len(data) > MAX_FILE:
                raise ValueError("文件太大（飞书上限 30 MB）")
            key = self._api("POST", "/open-apis/im/v1/files", timeout=120,
                            form=({"file_type": FILE_TYPE.get(ext, "stream"), "file_name": name}, "file", name, data)).get("file_key")
            msg = ("file", {"file_key": key})
        if not key:
            raise RuntimeError("飞书没有返回文件编号")
        if caption:
            self.send(caption)
        self._post(self.cfg["owner"], *msg)

    def _sender(self):
        while True:
            batch = [self.out.get()]
            if batch[0][0] == 0:                     # ordinary: wait a moment for more to merge with
                busy = sum(1 for t in self.sent if time.time() - t < 60) >= BUSY_COUNT
                deadline = time.time() + (BUSY_MERGE if busy else MERGE)
                while (left := deadline - time.time()) > 0:
                    try:
                        item = self.out.get(timeout=left)
                    except queue.Empty:
                        break
                    batch.append(item)
                    if item[0]:
                        break                        # something urgent: send everything now
            run: list[str] = []
            for lvl, text in batch + [(-1, "")]:
                if lvl == 0:
                    run.append(text)
                    continue
                if run:
                    self._deliver("\n\n———\n\n".join(run))
                    run = []
                if lvl > 0:
                    self._deliver(text)

    def _deliver(self, text: str):
        try:
            self.send(text)
        except Exception as e:
            print(f"[飞书] 发送失败：{type(e).__name__}: {e}")
            self.brain._show("system", f"飞书发送失败：{e}")


def _multipart(fields: dict, file_field: str, filename: str, data: bytes) -> tuple[bytes, str]:
    b = "----ac" + uuid.uuid4().hex
    out = bytearray()
    for k, v in fields.items():
        out += f'--{b}\r\nContent-Disposition: form-data; name="{k}"\r\n\r\n{v}\r\n'.encode()
    safe = filename.replace('"', "_").replace("\r", "").replace("\n", "")
    out += (f'--{b}\r\nContent-Disposition: form-data; name="{file_field}"; filename="{safe}"\r\n'
            f"Content-Type: application/octet-stream\r\n\r\n").encode() + data + f"\r\n--{b}--\r\n".encode()
    return bytes(out), f"multipart/form-data; boundary={b}"
