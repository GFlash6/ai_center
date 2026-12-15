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
import hashlib
import json
import math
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
CDN = "https://novac2c.cdn.weixin.qq.com/c2c"
MAX_MEDIA = 25 * 1024 * 1024
MEDIA_KIND = {2: "图片", 4: "文件", 5: "视频"}
PENDING_TTL = 30 * 60             # a picture sent alone waits this long for the words that go with it
# WeChat lets the bot send at most this many messages per message you send it (each reply token is good for 10;
# after that sendmessage answers ret -2 "prepare failed", with or without a token). The last one is kept for
# telling you so; what does not fit waits in a backlog that goes out, merged, after your next message.
REPLY_QUOTA = 10
QUOTA_FULL = -2
BACKLOG_MAX = 40
PROTOCOL = "2.4.10"               # revision of the official channel this implements
BOT_AGENT = "AgentCenter/1.0"
STALE_TOKEN = -14
STALE_STATE = "登录失效"
LOGIN_TTL = 480


def _client_version(v: str) -> int:
    major, minor, patch = (int(x) for x in (v.split(".") + ["0", "0"])[:3])
    return ((major & 0xFF) << 16) | ((minor & 0xFF) << 8) | (patch & 0xFF)


def aes_ecb(data: bytes, key: bytes, decrypt: bool) -> bytes:
    """AES-128-ECB with PKCS7 padding, done by the openssl program (the standard library has no AES)."""
    r = subprocess.run(["openssl", "enc", "-aes-128-ecb", "-K", key.hex(), "-nosalt"] + (["-d"] if decrypt else []),
                       input=data, capture_output=True, timeout=60)
    if r.returncode:
        raise ValueError(f"openssl {'解密' if decrypt else '加密'}失败：{r.stderr.decode(errors='replace').strip()[:200]}")
    return r.stdout


def parse_key(item: dict, media: dict) -> bytes | None:
    """Images may carry a hex key of their own; otherwise media.aes_key is base64 of 16 raw bytes or of 32 hex chars."""
    if item.get("aeskey"):
        return bytes.fromhex(item["aeskey"])
    raw = base64.b64decode(media.get("aes_key") or "") if media.get("aes_key") else b""
    if len(raw) == 16:
        return raw
    if len(raw) == 32:
        return bytes.fromhex(raw.decode("ascii"))
    return None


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
        self.base = (cfg.get("api_base") or BASE).rstrip("/")      # overrides only for tests
        self.cdn = (cfg.get("cdn_base") or CDN).rstrip("/")
        self.pending: list[tuple[float, str]] = []                   # (time, attachment line) waiting for words
        self.media_busy = threading.Semaphore(4)
        self.downloads = 0
        self.dl_cond = threading.Condition()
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

    @property
    def connected(self) -> bool:
        """Logged in and able to send. A token WeChat has expired (-14) stays stored but is not usable."""
        return bool(self.cfg.get("token") and self.cfg.get("owner")) and self.state != STALE_STATE

    def _stale(self):
        """WeChat said the login is gone: stop using it until you scan the QR code again."""
        if self.state != STALE_STATE:
            self.state, self.error = STALE_STATE, "微信登录已失效，请在网页上重新扫码连接"
            print("[ClawBot] 令牌失效，需要重新扫码")
            self.brain._show("system", "微信 ClawBot 登录已失效，请在网页「微信」里重新扫码")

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
                self._stale()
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
            with self.lock:
                fresh = m["context_token"] != self.sync.get("ctx")
                self.sync["ctx"] = m["context_token"]
                if fresh:
                    self.sync.update(used=0, told=False)
                backlog = self.sync.pop("backlog", []) if fresh else []
                self._save_sync()
            if backlog:                  # what could not be sent before goes out first, merged
                self.out.put(f"你不在时有 {len(backlog)} 条消息没能发出（微信限制每条消息最多回 {REPLY_QUOTA} 条），补发如下：\n\n"
                             + "\n\n———\n\n".join(backlog))
        texts, media = [], []
        for it in m.get("item_list") or []:
            t = it.get("type")
            if t == 1 and (it.get("text_item") or {}).get("text"):
                texts.append(it["text_item"]["text"])
            elif t == 3:
                v = (it.get("voice_item") or {}).get("text")
                if v:
                    texts.append(v)
                else:
                    self.out.put("这条语音没有识别出文字，请再说一次或打字。")
            elif t in MEDIA_KIND:
                media.append(it)
        text = "\n".join(x.strip() for x in texts if x.strip())
        if media:
            with self.dl_cond:
                self.downloads += 1
            threading.Thread(target=self._receive_media, args=(media, text), daemon=True, name="clawbot-media").start()
            return
        if text:
            self._dispatch(text)

    def _dispatch(self, text: str, refs: list[str] | None = None):
        # a picture sent just before belongs to these words (people send the screenshot, then say what to do)
        with self.dl_cond:
            self.dl_cond.wait_for(lambda: self.downloads == 0, timeout=60)
            now = time.time()
            refs = [r for ts, r in self.pending if now - ts < PENDING_TTL] + (refs or [])
            self.pending.clear()
        if refs:
            text = text + "\n" + "\n".join(refs)
        busy = self.brain.busy
        try:
            r = self.brain.submit(text, via="wechat")
        except ValueError as e:
            self.out.put(str(e))
            return
        if busy and r.get("queued"):
            self.out.put("大脑还在处理上一件事，这条已排队。")

    # ---- media in -------------------------------------------------------------------
    def download(self, item: dict) -> tuple[str, bytes]:
        """(file name, plaintext) of an image, file or video item."""
        t = item.get("type")
        body = item.get({2: "image_item", 4: "file_item", 5: "video_item"}[t]) or {}
        media = body.get("media") or {}
        url = media.get("full_url") or (f"{self.cdn}/download?encrypted_query_param={urllib.request.quote(media['encrypt_query_param'])}"
                                         if media.get("encrypt_query_param") else "")
        if not url:
            raise ValueError("消息里没有下载地址")
        declared = int(body.get("len") or body.get("video_size") or body.get("hd_size") or 0)
        if declared > MAX_MEDIA:
            raise ValueError(f"太大了（{declared // 1048576} MB，上限 25 MB）")
        with self.media_busy, self.opener.open(urllib.request.Request(url), timeout=120) as f:
            data = f.read(MAX_MEDIA + 64)
        if len(data) > MAX_MEDIA + 32:
            raise ValueError("太大了（上限 25 MB）")
        key = parse_key(body, media)
        if key:
            data = aes_ecb(data, key, decrypt=True)
        name = body.get("file_name") or {2: "微信图片", 5: "微信视频"}[t]
        if "." not in name:
            name += ".mp4" if t == 5 else (".png" if data[:8] == b"\x89PNG\r\n\x1a\n" else ".gif" if data[:4] == b"GIF8" else ".jpg")
        return name, data

    def _receive_media(self, items: list[dict], text: str):
        refs, failed = [], []
        try:
            for it in items:
                try:
                    name, data = self.download(it)
                    refs.append(self.brain.add_file(name, data, "微信"))
                except Exception as e:
                    failed.append(f"{MEDIA_KIND.get(it.get('type'), '附件')}：{e}")
                    print(f"[ClawBot] 下载附件失败：{type(e).__name__}: {e}")
        finally:
            with self.dl_cond:
                self.downloads -= 1
                if not text:
                    self.pending += [(time.time(), r) for r in refs]
                self.dl_cond.notify_all()
        if failed:
            self.out.put("有附件没收下来：" + "；".join(failed))
        if text:
            self._dispatch(text, refs)
        elif refs:
            self.out.put(f"收到{'、'.join(MEDIA_KIND.get(it.get('type'), '附件') for it in items)}。接下来告诉我要拿它做什么"
                         "（比如“让台式机上的 Claude 看看这个报错”）。")

    # ---- sending --------------------------------------------------------------------
    def _on_brain(self, role: str, text: str, via: str):
        if via in ("wechat", "event") and self.connected:
            self.out.put(plain(text) if role == "assistant" else "⚠ " + plain(text))

    def _send_item(self, item: dict) -> int:
        r = self._call(self.cfg.get("base_url") or self.base, "ilink/bot/sendmessage", {"msg": {
            "from_user_id": "", "to_user_id": self.cfg["owner"], "client_id": f"ac-{uuid.uuid4().hex[:16]}",
            "message_type": 2, "message_state": 2, "item_list": [item],
            "context_token": self.sync.get("ctx") or None}}, token=self.cfg.get("token"))
        code = r.get("errcode") or r.get("ret") or 0
        if code == STALE_TOKEN:
            self._stale()
            raise RuntimeError("微信登录已失效，需要在网页「微信」里重新扫码")
        if code and code != QUOTA_FULL:
            raise RuntimeError(f"{code} {r.get('errmsg', '')}")
        if not code:
            with self.lock:
                self.sync["used"] = self.sync.get("used", 0) + 1
                self._save_sync()
        return code

    def _hold(self, text: str):
        """Keep a message for after your next one, and (once) use the last slot to say so."""
        with self.lock:
            backlog = self.sync.setdefault("backlog", [])
            backlog.append(text)
            del backlog[:-BACKLOG_MAX]
            tell = not self.sync.get("told") and self.sync.get("used", 0) < REPLY_QUOTA
            self.sync["told"] = True
            self._save_sync()
        if tell:
            note = (f"（微信限制：你每发一条消息，我最多能回 {REPLY_QUOTA} 条，这次的额度用完了。"
                    "后面的通知先存着，你随便发一条消息就会补发给你。）")
            if self._send_item({"type": 1, "text_item": {"text": note}}) == QUOTA_FULL:
                print("[ClawBot] 额度已满，提示也没发出去")
            self.brain._show("system", "微信回复额度用完，之后的通知会在你下次发微信消息时补发")

    def send(self, text: str):
        parts = chunks(text)
        for i, part in enumerate(parts):
            if self.sync.get("used", 0) >= REPLY_QUOTA - 1 or self.sync.get("told"):
                return self._hold("\n".join(parts[i:]))
            if self._send_item({"type": 1, "text_item": {"text": part}}) == QUOTA_FULL:
                with self.lock:
                    self.sync["used"] = REPLY_QUOTA     # the server's count says we are out
                return self._hold("\n".join(parts[i:]))

    def send_file(self, name: str, data: bytes, caption: str = ""):
        """Encrypt, upload to the WeChat CDN and send as a picture (images) or a file (everything else)."""
        if not self.connected:
            raise ValueError("微信登录已失效，需要在网页「微信」里重新扫码" if self.state == STALE_STATE else "微信 ClawBot 没有连接")
        if len(data) > MAX_MEDIA:
            raise ValueError("文件太大（上限 25 MB）")
        lower = name.lower()
        image = lower.endswith((".png", ".jpg", ".jpeg", ".gif", ".webp", ".bmp"))
        key, filekey = os.urandom(16), os.urandom(16).hex()
        base = self.cfg.get("base_url") or self.base
        token = self.cfg.get("token")
        up = self._call(base, "ilink/bot/getuploadurl", {
            "filekey": filekey, "media_type": 1 if image else 3, "to_user_id": self.cfg["owner"],
            "rawsize": len(data), "rawfilemd5": hashlib.md5(data).hexdigest(),
            "filesize": math.ceil((len(data) + 1) / 16) * 16, "no_need_thumb": True, "aeskey": key.hex()}, token=token)
        url = (up.get("upload_full_url") or "").strip() or (
            f"{self.cdn}/upload?encrypted_query_param={urllib.request.quote(up['upload_param'])}&filekey={filekey}"
            if up.get("upload_param") else "")
        if not url:
            if (up.get("errcode") or up.get("ret")) == STALE_TOKEN:
                self._stale()
                raise RuntimeError("微信登录已失效，需要在网页「微信」里重新扫码")
            raise RuntimeError(f"微信拿不到上传地址：{up.get('errcode') or up.get('ret')} {up.get('errmsg', '')}")
        cipher = aes_ecb(data, key, decrypt=False)
        for attempt in range(3):
            try:
                req = urllib.request.Request(url, data=cipher, method="POST", headers={"Content-Type": "application/octet-stream"})
                with self.opener.open(req, timeout=120) as f:
                    param = f.headers.get("x-encrypted-param")
                if not param:
                    raise RuntimeError("CDN 没有返回 x-encrypted-param")
                break
            except urllib.error.HTTPError as e:
                if 400 <= e.code < 500 or attempt == 2:
                    raise RuntimeError(f"上传失败 HTTP {e.code}：{e.headers.get('x-error-message') or ''}") from None
            except (OSError, urllib.error.URLError):
                if attempt == 2:
                    raise
        ref = {"encrypt_query_param": param, "aes_key": base64.b64encode(key.hex().encode()).decode(), "encrypt_type": 1}
        item = ({"type": 2, "image_item": {"media": ref, "mid_size": len(cipher)}} if image else
                {"type": 4, "file_item": {"media": ref, "file_name": name, "len": str(len(data))}})
        if self.sync.get("used", 0) + (2 if caption else 1) > REPLY_QUOTA - 1 or self.sync.get("told"):
            raise ValueError(f"微信回复额度用完了（每条消息最多回 {REPLY_QUOTA} 条）。在微信里发任意一条消息后再让我发")
        if caption:
            self.send(caption)
        if self._send_item(item) == QUOTA_FULL:
            raise ValueError("微信回复额度用完了。在微信里发任意一条消息后再让我发")

    def _sender(self):
        while True:
            text = self.out.get()
            if not self.connected:
                continue
            try:
                self.send(text)
            except (OSError, urllib.error.URLError, RuntimeError, ValueError) as e:
                print(f"[ClawBot] 发送失败：{e}")
                self.brain._show("system", f"微信发送失败：{e}")
