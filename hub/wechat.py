"""Talk to the brain from WeChat, through an Official Account (a 公众号, or the free 接口测试号).

Tencent posts every message you send the account to http://<VPS>/wechat (port 80 is required for
plain-HTTP callbacks). Each request is signed with the token you set on the account page, so only
Tencent can post here; and only WeChat users who have bound themselves with the one-time code are
listened to. Replies go back through the customer-message API, which WeChat allows for 48 hours
after your last message: the brain's answers, and its reports when a task finishes or needs you.
"""
from __future__ import annotations

import hashlib
import hmac
import json
import queue
import re
import threading
import time
import urllib.error
import urllib.request
import xml.etree.ElementTree as ET
from collections import OrderedDict

API = "https://api.weixin.qq.com"
CHUNK_BYTES = 1800          # WeChat cuts text messages at about 2 KB
MAX_BIND_FAILS = 20


def plain(text: str) -> str:
    """WeChat shows no markdown: drop the markup, keep the words."""
    text = re.sub(r"```\w*\n?", "", text)
    text = re.sub(r"\*\*(.+?)\*\*|__(.+?)__", lambda m: m.group(1) or m.group(2), text)
    text = re.sub(r"`([^`]+)`", r"\1", text)
    text = re.sub(r"^#{1,6}\s*", "", text, flags=re.M)
    text = re.sub(r"\[([^\]]+)\]\((https?://[^)]+)\)", r"\1 \2", text)
    return text.strip()


def chunks(text: str) -> list[str]:
    out, cur = [], ""
    for line in text.split("\n"):
        while len(line.encode()) > CHUNK_BYTES:          # one very long line
            cut = len(line)
            while len(line[:cut].encode()) > CHUNK_BYTES:
                cut = cut * 3 // 4
            if cur:
                out.append(cur)
                cur = ""
            out.append(line[:cut])
            line = line[cut:]
        cand = f"{cur}\n{line}" if cur else line
        if len(cand.encode()) > CHUNK_BYTES:
            out.append(cur)
            cur = line
        else:
            cur = cand
    if cur.strip():
        out.append(cur)
    return [c for c in out if c.strip()]


def _cdata(s: str) -> str:
    return "<![CDATA[" + s.replace("]]>", "]]]]><![CDATA[>") + "]]>"


class WeChat:
    def __init__(self, brain, cfg: dict, save):
        self.brain, self.cfg, self.save = brain, cfg, save
        self.api = (cfg.get("api_base") or API).rstrip("/")
        self.opener = urllib.request.build_opener(urllib.request.ProxyHandler({}))
        self.seen: OrderedDict[str, float] = OrderedDict()
        self.lock = threading.Lock()
        self.token, self.token_exp = "", 0.0
        self.out: queue.Queue = queue.Queue()
        brain.listeners.append(self._on_brain)
        threading.Thread(target=self._sender, daemon=True, name="wechat-send").start()

    # ---- inbound ------------------------------------------------------------
    def signed(self, q: dict) -> bool:
        parts = sorted([self.cfg.get("token", ""), q.get("timestamp", ""), q.get("nonce", "")])
        return hmac.compare_digest(hashlib.sha1("".join(parts).encode()).hexdigest(), q.get("signature", ""))

    def _dupe(self, key: str) -> bool:
        """Tencent retries a message three times if it does not hear back within 5 s."""
        with self.lock:
            if key in self.seen:
                return True
            self.seen[key] = time.time()
            while len(self.seen) > 500:
                self.seen.popitem(last=False)
            return False

    def handle(self, body: bytes) -> str:
        """Answer one (already signature-checked) message: a reply XML, or "success" for none."""
        try:
            x = ET.fromstring(body)
        except ET.ParseError:
            return "success"
        g = lambda k: (x.findtext(k) or "").strip()  # noqa: E731
        me, user, kind = g("ToUserName"), g("FromUserName"), g("MsgType")
        if self._dupe(g("MsgId") or f"{user}:{g('CreateTime')}:{g('Event')}"):
            return "success"
        reply = lambda t: self._xml(user, me, t)  # noqa: E731
        bound = user in (self.cfg.get("openids") or [])
        if kind == "event":
            if g("Event") == "subscribe":
                return reply("这里是 AI 中控台的大脑。" + ("直接发消息给我就行。" if bound else "先发送「绑定 绑定码」完成绑定，绑定码在网关上用 python3 gateway.py wechat 生成。"))
            return "success"
        if kind == "voice":
            text = g("Recognition")
            if not text:
                return reply("没收到语音识别结果。请在测试号页面开启“接收语音识别结果”，或者直接打字。")
        elif kind == "text":
            text = g("Content")
        else:
            return reply("目前只支持文字和语音。")
        if not bound:
            return reply(self._bind(user, text))
        t = text.strip()
        if t in ("/stop", "停", "停止", "打断"):
            self.brain.interrupt()
            return reply("已打断大脑。")
        if t in ("/clear", "清空"):
            self.brain.submit("/clear")
            return reply("已清空大脑的对话。")
        busy = self.brain.busy
        try:
            self.brain.submit(t, via="wechat")
        except ValueError as e:
            return reply(str(e))
        return reply("大脑还在处理上一件事，这条已排队。") if busy else "success"

    def _bind(self, user: str, text: str) -> str:
        m = re.fullmatch(r"\s*绑定\s*([A-Za-z0-9]{6,16})\s*", text)
        code = self.cfg.get("bind_code") or ""
        if not m:
            return "这个微信号还没有绑定。请发送「绑定 绑定码」。"
        if not code or self.cfg.get("bind_fails", 0) >= MAX_BIND_FAILS:
            return "现在不能绑定：先在网关上运行 python3 gateway.py wechat --rebind 生成新的绑定码。"
        if not hmac.compare_digest(m.group(1).upper(), code.upper()):
            self.cfg["bind_fails"] = self.cfg.get("bind_fails", 0) + 1
            self.save()
            return "绑定码不对。"
        self.cfg.setdefault("openids", []).append(user)
        self.cfg["bind_code"], self.cfg["bind_fails"] = "", 0
        self.save()
        print(f"[微信] 已绑定 {user[:6]}…")
        return "绑定成功。之后直接发消息就是在跟大脑说话；发「停」打断，发「清空」清空对话。"

    @staticmethod
    def _xml(to: str, me: str, text: str) -> str:
        return (f"<xml><ToUserName>{_cdata(to)}</ToUserName><FromUserName>{_cdata(me)}</FromUserName>"
                f"<CreateTime>{int(time.time())}</CreateTime><MsgType>{_cdata('text')}</MsgType>"
                f"<Content>{_cdata(text)}</Content></xml>")

    # ---- outbound ------------------------------------------------------------
    def _on_brain(self, role: str, text: str, via: str):
        if via not in ("wechat", "event"):
            return                      # conversations on the web page stay on the web page
        msg = plain(text) if role == "assistant" else "⚠ " + plain(text)
        for openid in self.cfg.get("openids") or []:
            self.out.put((openid, msg))

    def _post(self, path: str, body: dict) -> dict:
        req = urllib.request.Request(self.api + path, data=json.dumps(body, ensure_ascii=False).encode("utf-8"),
                                     headers={"Content-Type": "application/json"})
        with self.opener.open(req, timeout=20) as f:
            return json.loads(f.read() or b"{}")

    def _access_token(self, force: bool = False) -> str:
        if force or not self.token or time.time() > self.token_exp:
            r = self._post("/cgi-bin/stable_token", {"grant_type": "client_credential", "appid": self.cfg.get("appid", ""),
                                                     "secret": self.cfg.get("secret", ""), "force_refresh": force})
            if not r.get("access_token"):
                raise RuntimeError(f"拿不到 access_token：{r.get('errcode')} {r.get('errmsg')}")
            self.token, self.token_exp = r["access_token"], time.time() + int(r.get("expires_in", 7200)) - 300
        return self.token

    def send(self, openid: str, text: str):
        for part in chunks(text):
            for attempt in (1, 2):
                r = self._post(f"/cgi-bin/message/custom/send?access_token={self._access_token(attempt == 2)}",
                               {"touser": openid, "msgtype": "text", "text": {"content": part}})
                code = r.get("errcode", 0)
                if code in (40001, 40014, 42001) and attempt == 1:
                    continue                     # token expired or revoked: refresh once
                if code == 45015:
                    raise RuntimeError("超过 48 小时没在微信里给公众号发过消息，微信不允许主动推送；发一条任意消息即可恢复")
                if code:
                    raise RuntimeError(f"{code} {r.get('errmsg')}")
                break

    def _sender(self):
        while True:
            openid, text = self.out.get()
            try:
                self.send(openid, text)
            except (OSError, urllib.error.URLError, RuntimeError, ValueError) as e:
                print(f"[微信] 推送失败：{e}")
                self.brain._show("system", f"微信推送失败：{e}")
