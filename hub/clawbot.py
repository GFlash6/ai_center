"""Talk to the brain from WeChat through 微信 ClawBot, speaking its iLink bot protocol directly.

This is the protocol of Tencent's OpenClaw channel plugin (@tencent-weixin/openclaw-weixin 2.4.x),
implemented here so the gateway needs neither OpenClaw nor Node and no public port:

  login    POST ilink/bot/get_bot_qrcode?bot_type=3  -> a QR code; scan it with WeChat
           GET  ilink/bot/get_qrcode_status?qrcode=…  (long poll) -> bot_token, baseurl, ilink_user_id
  receive  POST ilink/bot/getupdates  {get_updates_buf}  (long poll, ~35 s)
  send     POST ilink/bot/sendmessage {msg: {to_user_id, item_list: [{type: 1, text_item: {text}}], context_token}}

The client declares itself honestly in base_info.bot_agent ("AgentCenter/1.0"), the field the protocol
provides for that. Only messages from the WeChat user who scanned the code are acted on.
This is not an officially supported client: Tencent may change or close the protocol at any time.
"""
from __future__ import annotations

import base64
import json
import os
import queue
import random
import shutil
import subprocess
import threading
import time
import urllib.error
import urllib.request
import uuid

from .wechat import chunks, plain

BASE = "https://ilinkai.weixin.qq.com"
PROTOCOL = "2.4.10"               # revision of the official channel this implements
BOT_AGENT = "AgentCenter/1.0"
STALE_TOKEN = -14
LOGIN_TTL = 480


def _client_version(v: str) -> int:
    major, minor, patch = (int(x) for x in (v.split(".") + ["0", "0"])[:3])
    return ((major & 0xFF) << 16) | ((minor & 0xFF) << 8) | (patch & 0xFF)


def qr_svg(text: str) -> str:
    """An SVG QR code, drawn by the qrencode program when it is installed."""
    if not shutil.which("qrencode"):
        return ""
    r = subprocess.run(["qrencode", "-t", "SVG", "-m", "2", "-s", "6", "-o", "-", text], capture_output=True, timeout=10)
    return r.stdout.decode("utf-8", "replace") if r.returncode == 0 else ""


class ClawBot:
    def __init__(self, brain, cfg: dict, save, data_dir: str):
        self.brain, self.cfg, self.save = brain, cfg, save
        self.sync_path = os.path.join(data_dir, "clawbot_sync.json")
        self.opener = urllib.request.build_opener(urllib.request.ProxyHandler({}))
        self.base = (cfg.get("api_base") or BASE).rstrip("/")      # override only for tests
        self.lock = threading.Lock()
        self.seen: dict[str, float] = {}
        self.out: queue.Queue = queue.Queue()
        self.login: dict | None = None
        self.state = "未连接"
        self.error = ""
        self.gen = 0                       # bumps when a new token replaces the old one, ending the old poll loop
        try:
            with open(self.sync_path) as f:
                self.sync = json.load(f)
        except (OSError, ValueError):
            self.sync = {"buf": "", "ctx": ""}
        brain.listeners.append(self._on_brain)
        threading.Thread(target=self._sender, daemon=True, name="clawbot-send").start()
        if self.cfg.get("token"):
            self._start_poll()

    # ---- HTTP -----------------------------------------------------------------
    def _headers(self, token: str | None) -> dict:
        h = {"Content-Type": "application/json", "iLink-App-Id": "bot",
             "iLink-App-ClientVersion": str(_client_version(PROTOCOL)),
             "X-WECHAT-UIN": base64.b64encode(str(random.getrandbits(32)).encode()).decode()}
        if token:
            h.update(AuthorizationType="ilink_bot_token", Authorization=f"Bearer {token}")
        return h

    def _call(self, base: str, endpoint: str, body: dict | None = None, token: str | None = None, timeout: float = 15) -> dict:
        url = base.rstrip("/") + "/" + endpoint
        data = None
        if body is not None:
            data = json.dumps({**body, "base_info": {"channel_version": PROTOCOL, "bot_agent": BOT_AGENT}},
                              ensure_ascii=False).encode("utf-8")
        req = urllib.request.Request(url, data=data, method="POST" if body is not None else "GET", headers=self._headers(token))
        with self.opener.open(req, timeout=timeout) as f:
            raw = f.read()
        return json.loads(raw) if raw.strip() else {}

    # ---- login ------------------------------------------------------------------
    def start_login(self) -> dict:
        r = self._call(self.base, "ilink/bot/get_bot_qrcode?bot_type=3",
                       {"local_token_list": [self.cfg["token"]] if self.cfg.get("token") else []})
        if not r.get("qrcode"):
            raise ValueError(f"拿不到登录二维码：{r}")
        with self.lock:
            self.login = {"qrcode": r["qrcode"], "url": r.get("qrcode_img_content", ""), "status": "wait", "message": "",
                          "base": self.base, "started": time.time(), "refreshes": 1, "verify": "", "id": uuid.uuid4().hex}
            self.login["svg"] = qr_svg(self.login["url"])
            login_id = self.login["id"]
        threading.Thread(target=self._login_poll, args=(login_id,), daemon=True, name="clawbot-login").start()
        return self.login_status()

    def login_status(self) -> dict:
        with self.lock:
            lg = dict(self.login) if self.login else None
        out = {"state": self.state, "error": self.error, "connected": bool(self.cfg.get("token")) and self.state == "已连接"}
        if lg:
            out["login"] = {k: lg.get(k) for k in ("status", "message", "svg", "url")}
        return out

    def verify(self, code: str):
        with self.lock:
            if not self.login:
                raise ValueError("没有进行中的登录")
            self.login["verify"] = code.strip()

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
                if time.time() - lg["started"] > LOGIN_TTL:
                    lg.update(status="timeout", message="二维码超时，请重新开始")
                    return
                base, qrcode, code = lg["base"], lg["qrcode"], lg["verify"]
            if lg["status"] == "need_verifycode" and not code:
                time.sleep(1)
                continue
            ep = f"ilink/bot/get_qrcode_status?qrcode={urllib.request.quote(qrcode)}"
            if code:
                ep += f"&verify_code={urllib.request.quote(code)}"
            try:
                r = self._call(base, ep, timeout=40)
            except (OSError, urllib.error.URLError, ValueError):
                time.sleep(2)
                continue
            st = r.get("status", "wait")
            if st == "scaned":
                self._set_login(status=st, message="已扫码，请在手机上确认", verify="")
            elif st == "scaned_but_redirect":
                if r.get("redirect_host"):
                    self._set_login(base=f"https://{r['redirect_host']}")
                self._set_login(status="scaned", message="已扫码，请在手机上确认")
            elif st == "need_verifycode":
                self._set_login(status=st, verify="", message="输入手机微信上显示的数字" + ("（上次输入不对）" if code else ""))
            elif st == "verify_code_blocked":
                self._set_login(status="failed", message="验证码错误次数太多，请稍后重试")
                return
            elif st == "expired":
                with self.lock:
                    n = self.login["refreshes"] + 1 if self.login else 99
                if n > 3:
                    self._set_login(status="failed", message="二维码多次过期，请重新开始")
                    return
                try:
                    q = self._call(self.base, "ilink/bot/get_bot_qrcode?bot_type=3", {"local_token_list": []})
                    self._set_login(qrcode=q["qrcode"], url=q.get("qrcode_img_content", ""), svg=qr_svg(q.get("qrcode_img_content", "")),
                                    status="wait", message="二维码已刷新，请重新扫描", refreshes=n, base=self.base)
                except (OSError, KeyError, ValueError, urllib.error.URLError) as e:
                    self._set_login(status="failed", message=f"刷新二维码失败：{e}")
                    return
            elif st == "binded_redirect":
                done = bool(self.cfg.get("token"))
                self._set_login(status="confirmed" if done else "failed",
                                message="这个微信已经连接过，沿用现有连接" if done else "这个微信已绑定到别的客户端，请先在微信里解除再试")
                return
            elif st == "confirmed":
                if not r.get("bot_token") or not r.get("ilink_bot_id"):
                    self._set_login(status="failed", message="登录失败：服务器没有返回令牌")
                    return
                self.cfg.update(token=r["bot_token"], base_url=r.get("baseurl") or self.base, bot_id=r["ilink_bot_id"],
                                owner=r.get("ilink_user_id") or "", enabled=True)
                self.save()
                self.sync = {"buf": "", "ctx": ""}
                self._save_sync()
                self._set_login(status="confirmed", message="已连接微信", svg="")
                print(f"[ClawBot] 已连接 bot={r['ilink_bot_id'][:8]}…")
                self._start_poll()
                return
            time.sleep(1)

    def logout(self):
        self.gen += 1
        for k in ("token", "bot_id", "owner"):
            self.cfg.pop(k, None)
        self.save()
        self.state, self.error = "未连接", ""

    # ---- receiving ----------------------------------------------------------------
    def _start_poll(self):
        self.gen += 1
        self.state, self.error = "已连接", ""
        threading.Thread(target=self._poll, args=(self.gen,), daemon=True, name="clawbot-poll").start()

    def _save_sync(self):
        tmp = self.sync_path + ".tmp"
        fd = os.open(tmp, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)
        with os.fdopen(fd, "w") as f:
            json.dump(self.sync, f)
        os.replace(tmp, self.sync_path)

    def _poll(self, gen: int):
        timeout, fails = 35.0, 0
        while gen == self.gen:
            try:
                r = self._call(self.cfg.get("base_url") or self.base, "ilink/bot/getupdates",
                               {"get_updates_buf": self.sync.get("buf", "")}, token=self.cfg.get("token"), timeout=timeout + 10)
            except (OSError, urllib.error.URLError, ValueError) as e:
                if isinstance(e, TimeoutError) or isinstance(getattr(e, "reason", None), TimeoutError):
                    continue                   # nothing arrived: a normal long-poll ending
                fails += 1
                self.error = f"连接微信出错：{e}"
                time.sleep(30 if fails >= 3 else 2)
                continue
            if gen != self.gen:
                return
            code = r.get("errcode") or r.get("ret") or 0
            if code == STALE_TOKEN:
                self.state, self.error = "登录失效", "微信登录已失效，请在网页上重新扫码连接"
                print("[ClawBot] 令牌失效，需要重新扫码")
                self.brain._show("system", "微信 ClawBot 登录已失效，请在网页「微信」里重新扫码")
                return
            if code:
                fails += 1
                self.error = f"微信接口返回 {code} {r.get('errmsg', '')}"
                time.sleep(30 if fails >= 3 else 2)
                continue
            fails, self.error, self.state = 0, "", "已连接"
            if r.get("longpolling_timeout_ms"):
                timeout = max(5.0, r["longpolling_timeout_ms"] / 1000)
            if r.get("get_updates_buf"):
                self.sync["buf"] = r["get_updates_buf"]
                self._save_sync()
            for m in r.get("msgs") or []:
                try:
                    self._inbound(m)
                except Exception as e:
                    print(f"[ClawBot] 处理消息出错：{type(e).__name__}: {e}")

    def _inbound(self, m: dict):
        if m.get("message_type") != 1:              # 1 = from a user; 2 = our own bot messages
            return
        mid = str(m.get("message_id") or m.get("client_id") or m.get("seq"))
        with self.lock:
            if mid in self.seen:
                return
            self.seen[mid] = time.time()
            if len(self.seen) > 500:
                for k in sorted(self.seen, key=self.seen.get)[:250]:
                    del self.seen[k]
        sender = m.get("from_user_id") or ""
        owner = self.cfg.get("owner") or ""
        if owner and sender != owner:
            print(f"[ClawBot] 忽略非本人消息 {sender[:6]}…")
            return
        if m.get("context_token"):
            self.sync["ctx"] = m["context_token"]
            self._save_sync()
        texts, other = [], []
        for it in m.get("item_list") or []:
            t = it.get("type")
            if t == 1 and (it.get("text_item") or {}).get("text"):
                texts.append(it["text_item"]["text"])
            elif t == 3:
                v = (it.get("voice_item") or {}).get("text")
                texts.append(v) if v else other.append("语音（没有识别出文字）")
            elif t in (2, 4, 5):
                other.append({2: "图片", 4: "文件", 5: "视频"}[t])
        text = "\n".join(x.strip() for x in texts if x.strip())
        if not text:
            if other:
                self.out.put(f"暂时只能处理文字和语音，收到的是：{'、'.join(other)}")
            return
        if text in ("/stop", "停", "停止", "打断"):
            self.brain.interrupt()
            self.out.put("已打断大脑。")
            return
        if text in ("/clear", "清空"):
            self.brain.submit("/clear")
            self.out.put("已清空大脑的对话。")
            return
        busy = self.brain.busy
        try:
            self.brain.submit(text, via="wechat")
        except ValueError as e:
            self.out.put(str(e))
            return
        if busy:
            self.out.put("大脑还在处理上一件事，这条已排队。")

    # ---- sending --------------------------------------------------------------------
    def _on_brain(self, role: str, text: str, via: str):
        if via in ("wechat", "event") and self.cfg.get("token") and self.cfg.get("owner"):
            self.out.put(plain(text) if role == "assistant" else "⚠ " + plain(text))

    def send(self, text: str):
        for part in chunks(text):
            r = self._call(self.cfg.get("base_url") or self.base, "ilink/bot/sendmessage", {"msg": {
                "from_user_id": "", "to_user_id": self.cfg["owner"], "client_id": f"ac-{uuid.uuid4().hex[:16]}",
                "message_type": 2, "message_state": 2, "item_list": [{"type": 1, "text_item": {"text": part}}],
                "context_token": self.sync.get("ctx") or None}}, token=self.cfg.get("token"))
            code = r.get("errcode") or r.get("ret") or 0
            if code:
                raise RuntimeError(f"{code} {r.get('errmsg', '')}")

    def _sender(self):
        while True:
            text = self.out.get()
            if not (self.cfg.get("token") and self.cfg.get("owner")):
                continue
            try:
                self.send(text)
            except (OSError, urllib.error.URLError, RuntimeError, ValueError) as e:
                print(f"[ClawBot] 发送失败：{e}")
                self.brain._show("system", f"微信发送失败：{e}")
