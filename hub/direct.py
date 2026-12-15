"""Direct mode: talk to one agent session straight through, without the brain in between.

    /进 关键词     enter (also /进入 /go). The keyword can be a list number, part of a title, a computer,
                  an agent, a folder; local scoring first, the brain's model only when that finds nothing
    /退           leave (also /退出 /back)
    /会话          numbered list of recent sessions (also /ls)
    /历史          the last 10 rounds again
    /停           interrupt the agent (outside direct mode: the brain)
    /允许 [n]      answer the session's permission prompt; /拒绝 [n] [理由]
    /状态 /帮助

While inside, plain messages go to the session as they are and its replies come back as they are;
"/..." never reaches the agent. Rules for time: after an hour of silence the next message still goes
through, with a reminder; after 12 hours the next message first ends direct mode and goes to the brain.
A finished or failed turn is reported but does not end direct mode; a session that disappears does.

The web page's brain chat, WeChat and Feishu all use this; replies go to whichever of them spoke last.
"""
from __future__ import annotations

import json
import os
import queue
import re
import threading
import time

from .drivers import DEFAULT_MODE


ENTER = {"/进", "/进入", "/go", "/enter"}
EXIT = {"/退", "/退出", "/back", "/exit"}
LIST = {"/会话", "/ls", "/列表"}
HIST = {"/历史", "/history"}
STOP = {"/停", "/stop", "停", "停止", "打断"}
ALLOW = {"/允许", "/allow", "/y"}
DENY = {"/拒绝", "/deny", "/n"}
STATUS = {"/状态", "/status"}
HELP = {"/帮助", "/help", "/?"}
DOC = {"/看", "/文档", "/doc"}
REMIND_IDLE = 3600
EXIT_IDLE = 12 * 3600
ROUNDS = 10
MERGE = 1.5                     # agent text arriving within this many seconds goes out as one message
AGENT = {"claude": "Claude", "codex": "Codex", "agy": "Antigravity"}
AGENT_WORDS = {"claude": ("claude", "cc", "克劳德"), "codex": ("codex",), "agy": ("agy", "antigravity", "反重力")}
ATT_LINE = re.compile(r"^\[附件 #([0-9a-f]{6})[^\]]*\]$")
HELP_TEXT = """直连模式：绕过大脑，直接和某个会话对话。
/进 关键词 — 进入（关键词可以是 /会话 列表里的序号、标题片段、电脑名、Agent 名、目录名）
/退 — 回到大脑
/会话 — 列出最近的会话
/历史 — 再看一遍最近 10 轮
/停 — 打断（直连时打断那个 Agent，平时打断大脑）
/允许 [序号]、/拒绝 [序号] [理由] — 答复直连会话的权限确认
/看 路径 — 显示一个 Markdown 文档（直连时相对路径按会话目录算；不在直连时交给大脑去找）
/状态 — 现在在哪个模式"""


def short(text: str, n: int) -> str:
    text = (text or "").strip()
    return text if len(text) <= n else text[: n - 1] + "…"


def _ago(ms) -> str:
    m = int((time.time() * 1000 - (ms or 0)) / 60000)
    return f"{m} 分钟前" if m < 120 else f"{m // 60} 小时前" if m < 2880 else f"{m // 1440} 天前"


def _bigrams(s: str) -> set:
    s = re.sub(r"\s+", "", s.lower())
    return {s[i:i + 2] for i in range(len(s) - 1)} or ({s} if s else set())


class Direct:
    def __init__(self, brain, saved: dict | None):
        self.brain, self.gw = brain, brain.gw
        saved = saved or {}
        self.state: dict | None = saved.get("state")      # {key, label, agent, since, last, via, sent}
        self.last_list: list[str] = saved.get("list", [])
        self.lock = threading.RLock()
        self.prev_status = None
        self.notified: set = set()
        self.buf: list[str] = []
        self.flush_at = 0.0
        self.turn_meta = ""
        threading.Thread(target=self._watch, daemon=True, name="direct").start()

    # ---- state ------------------------------------------------------------------
    def export(self) -> dict:
        with self.lock:
            return {"state": dict(self.state) if self.state else None, "list": list(self.last_list)}

    @property
    def active(self) -> bool:
        return self.state is not None

    @property
    def label(self) -> str:
        return self.state["label"] if self.state else ""

    def _say(self, text: str, via: str | None = None, who: str = "中控"):
        self.brain.say(text, via or (self.state or {}).get("via") or "web", who)

    def _session(self, key: str) -> dict | None:
        return next((s for s in self.gw.snapshot() if s.get("key") == key), None)

    # ---- input --------------------------------------------------------------------
    def handle(self, text: str, via: str) -> bool:
        """True if direct mode took this message; False hands it to the brain."""
        t = (text or "").strip()
        first, _, rest = t.partition(" ") if t else ("", "", "")
        first, rest = first.lower(), rest.strip()
        lines = [x for x in t.splitlines() if x.strip()]
        if lines and len(lines) > 1 and ATT_LINE.match(lines[-1].strip()):
            first = lines[0].split(" ")[0].lower()          # "/进 xx" followed by attachment lines
        with self.lock:
            if self.state and time.time() - self.state.get("last", 0) > EXIT_IDLE and first not in ENTER | EXIT:
                old = self.label
                self._leave(f"超过 12 小时没有使用，已自动退出和「{old}」的直连。这条消息交给大脑处理。", via)
                if not t.startswith("/"):
                    return False
        if first in HELP:
            self._show_user(t, via)
            self._say(HELP_TEXT, via)
            return True
        if first in LIST:
            self._show_user(t, via)
            self._list(via)
            return True
        if first in ENTER:
            self._show_user(t, via)
            self.enter(rest, via)
            return True
        if first in EXIT:
            self._show_user(t, via)
            with self.lock:
                if self.state:
                    self._leave(f"已退出和「{self.label}」的直连，回到大脑。", via)
                else:
                    self._say("现在不在直连模式，消息本来就是发给大脑的。", via)
            return True
        if first in STATUS:
            self._show_user(t, via)
            with self.lock:
                if self.state:
                    s = self._session(self.state["key"]) or {}
                    self._say(f"直连中：「{self.label}」，会话状态 {s.get('status', '未知')}，已发 {self.state.get('sent', 0)} 条。/退 回到大脑。", via)
                else:
                    self._say("现在是大脑调度模式。/进 关键词 可以直连某个会话。", via)
            return True
        if not self.active:
            if first in ALLOW | DENY | HIST:
                self._show_user(t, via)
                self._say("这个命令只在直连时可用。先 /进 某个会话。", via)
                return True
            return False                                  # the brain's business (including /停 /清空)
        self._show_user(t, via, forwarded=not t.startswith("/") and first not in STOP)
        if first in HIST:
            self._history(self.state["key"], via)
        elif first in STOP:
            self._call("interrupt", {"key": self.state["key"]}, via, "已打断。")
        elif first in ALLOW or first in DENY:
            self._respond(first in ALLOW, rest, via)
        elif first in DOC:
            self._doc(rest, via)
        elif t.startswith("/"):
            self._say(f"直连时 / 开头的消息由中控处理，不会发给 Agent。\n{HELP_TEXT}", via)
        else:
            self._forward(t, via)
        return True

    def _doc(self, path: str, via: str):
        """/看 path: a document from the connected session's computer; relative paths start at its folder."""
        if not path:
            return self._say("用法：/看 路径，比如 /看 README.md 或 /看 ~/project/docs/设计.md", via)
        key = self.state["key"]
        s = self._session(key) or {}
        path = path.strip().strip("`'\"“”")
        cwd = s.get("cwd") or ""
        if cwd and not re.match(r"^(/|~|[A-Za-z]:[\\/]|\\\\)", path):
            sep = "\\" if "\\" in cwd and "/" not in cwd else "/"
            path = cwd.rstrip("/\\") + sep + path
        try:
            self.brain.show_doc(key.split("/", 1)[0], path, via)
        except (ValueError, TimeoutError) as e:
            self._say(f"打不开文档：{e}", via)

    def _show_user(self, text: str, via: str, forwarded: bool = False):
        tag = {"wechat": "微信", "feishu": "飞书"}.get(via, "")
        if forwarded:
            tag = (tag + " → " if tag else "→ ") + self.label
        self.brain._show("user", text, via=tag or None)

    # ---- entering and leaving ------------------------------------------------------
    def _list(self, via: str):
        rows = [s for s in self.gw.snapshot() if s.get("agent") != "brain"]
        rows.sort(key=lambda s: (s.get("status") not in ("busy", "waiting", "idle"), -(s.get("updated") or 0)))
        rows = rows[:15]
        with self.lock:
            self.last_list = [s["key"] for s in rows]
        self.brain._save()
        if not rows:
            return self._say("还没有会话。", via)
        self._say("最近的会话（/进 序号 直连）：\n" + "\n".join(self._line(i, s) for i, s in enumerate(rows, 1)), via)

    @staticmethod
    def _line(i: int, s: dict) -> str:
        st = {"busy": "运行中", "waiting": "等你确认", "idle": "空闲", "failed": "失败", "done": "已结束"}.get(s.get("status"), "")
        off = "（电脑离线）" if s.get("nodeOnline") is False else ""
        return f"{i}. {s.get('nodeLabel', '')}{off} · {AGENT.get(s.get('agent'), s.get('agent'))} ·「{short(s.get('title'), 28)}」{st} · {_ago(s.get('updated'))}"

    def enter(self, arg: str, via: str):
        if not arg:
            return self._list(via)
        cands = self.match(arg)
        if not cands:
            return self._say(f"没找到和「{arg}」对得上的会话。发 /会话 看列表，再用 /进 序号。", via)
        if len(cands) > 1:
            with self.lock:
                self.last_list = [s["key"] for s in cands]
            self.brain._save()
            return self._say(f"「{arg}」对得上 {len(cands)} 个会话，发 /进 序号 选一个：\n"
                             + "\n".join(self._line(i, s) for i, s in enumerate(cands, 1)), via)
        self._enter(cands[0], via)

    def _enter(self, s: dict, via: str):
        key = s["key"]
        try:
            r = self.gw.call("session", {"key": key})
        except Exception as e:
            return self._say(f"打不开这个会话：{e}", via)
        s = r.get("session") or s
        with self.lock:
            if self.state and self.state["key"] != key:
                self._leave("", via, quiet=True)
            label = f"{s.get('nodeLabel') or s.get('node')} · {AGENT.get(s.get('agent'), s.get('agent'))} · {short(s.get('title'), 24)}"
            now = time.time()
            self.state = {"key": key, "label": label, "agent": s.get("agent"), "since": now, "last": now, "via": via, "sent": 0}
            self.prev_status, self.notified, self.buf = s.get("status"), set(), []
            self.brain.watch.pop(key, None)            # direct mode reports it; no second report from the brain
        self.brain._save()
        self.brain._publish()
        self._say(f"已进入「{label}」（{s.get('status')}）。\n" + self._rounds(r.get("messages") or [], s.get("agent"))
                  + "\n\n现在发的消息会直接交给它，它的回复原样转给你。/退 回到大脑，/帮助 看命令。", via)
        self._pending(s, force=True)

    def _leave(self, text: str, via: str, quiet: bool = False):
        st = self.state
        if not st:
            return
        self.state = None
        self.buf = []
        self.brain.note(f"用户刚才绕过你，直接和会话 {st['key']}（{st['label']}）对话，发了 {st.get('sent', 0)} 条消息；现在已回到你这里。")
        self.brain._save()
        self.brain._publish()
        if not quiet and text:
            self._say(text, via)

    # ---- matching ---------------------------------------------------------------
    def match(self, arg: str) -> list[dict]:
        rows = [s for s in self.gw.snapshot() if s.get("agent") != "brain"]
        arg = arg.strip()
        if arg.isdigit():
            i = int(arg) - 1
            with self.lock:
                keys = list(self.last_list)
            if 0 <= i < len(keys):
                s = next((x for x in rows if x["key"] == keys[i]), None)
                return [s] if s else []
        exact = [s for s in rows if s["key"] == arg or s["key"].endswith(arg) or (len(arg) >= 6 and s.get("id", "").startswith(arg))]
        if len(exact) == 1:
            return exact
        tokens = [x for x in re.split(r"[\s,，、/]+", arg.lower()) if x]
        scored = []
        for s in rows:
            fields = [(s.get("title") or "", 3), (s.get("name") or "", 3), (s.get("nodeLabel") or "", 2), (s.get("node") or "", 2),
                      (os.path.basename((s.get("cwd") or "").rstrip("/\\")), 2), (s.get("cwd") or "", 1),
                      (s.get("lastUser") or "", 1), (s.get("lastReply") or "", 1)]
            total = 0.0
            for tok in tokens:
                best = 0.0
                if tok in AGENT_WORDS.get(s.get("agent"), ()):
                    best = 2
                for text, w in fields:
                    low = text.lower()
                    if tok in low:
                        best = max(best, w)
                    elif len(tok) >= 3 and w >= 2:
                        a, b = _bigrams(tok), _bigrams(low)
                        if a and len(a & b) / len(a) >= 0.6:
                            best = max(best, w * 0.6)
                if not best:
                    total = 0
                    break
                total += best
            if total:
                live = s.get("status") in ("busy", "waiting", "idle")
                recent = max(0.0, 1 - (time.time() * 1000 - (s.get("updated") or 0)) / (7 * 86400e3))
                scored.append((total + 0.5 * live + 0.5 * recent, s))
        scored.sort(key=lambda x: -x[0])
        if scored:
            top = scored[0][0]
            if len(scored) == 1 or top >= scored[1][0] * 1.5:
                return [scored[0][1]]
            return [s for sc, s in scored if sc >= top * 0.67][:5]
        return self._ask_model(arg, rows)

    def _ask_model(self, arg: str, rows: list[dict]) -> list[dict]:
        """Nothing matched word for word: let the brain's model read the list and guess."""
        rows = sorted(rows, key=lambda s: -(s.get("updated") or 0))[:40]
        one = lambda x, n: short((x or "").replace("\n", " "), n)  # noqa: E731
        listing = "\n".join(f"{s['key']} | {s.get('nodeLabel')} | {s.get('agent')} | {s.get('status')} | {one(s.get('title'), 40)} | "
                            f"{s.get('cwd')} | {_ago(s.get('updated'))} | {one(s.get('lastUser'), 50)} | {one(s.get('lastReply'), 60)}" for s in rows)
        prompt = (f"用户想直连一个会话，他的描述是「{arg}」。描述可能不准确：可能是话题、项目、电脑、时间、做过的事的大概印象。\n"
                  f"下面是最近的会话（key | 电脑 | Agent | 状态 | 标题 | 目录 | 更新 | 最近用户消息 | 最近回复）。"
                  f"按意思挑最接近的，只输出 JSON：{{\"keys\": [...]}}，最多 5 个，最可能的在前。"
                  f"有大致相关的就列出来让用户选，不要因为不完全一致就留空；只有完全无关时才输出空数组。\n\n{listing}")
        try:
            r = self.brain.llm.chat([{"role": "user", "content": prompt}], lambda _t: None, threading.Event(), tools=None)
            m = re.search(r"\{.*\}", r.get("content") or "", re.S)
            keys = json.loads(m.group(0)).get("keys", []) if m else []
        except Exception as e:
            print(f"[直连] 模型匹配失败：{type(e).__name__}: {e}")
            return []
        by = {s["key"]: s for s in rows}
        return [by[k] for k in keys if k in by][:5]

    # ---- inside ---------------------------------------------------------------------
    def _rounds(self, msgs: list[dict], agent: str | None) -> str:
        rounds: list[dict] = []
        for m in msgs:
            role, text = m.get("role"), (m.get("text") or "").strip()
            if role == "user":
                rounds.append({"user": text, "reply": []})
            elif role == "assistant" and text:
                if not rounds:
                    rounds.append({"user": "", "reply": []})
                rounds[-1]["reply"].append(text)
        if not rounds:
            return "（这个会话还没有对话记录）"
        name = AGENT.get(agent, "Agent")
        out = [f"最近 {min(ROUNDS, len(rounds))} 轮："]
        for i, r in enumerate(rounds[-ROUNDS:], 1):
            out.append(f"{i}. 你：{short(r['user'].replace(chr(10), ' '), 120) or '—'}")
            out.append(f"   {name}：{short(' '.join(r['reply']).replace(chr(10), ' '), 280) or '（没有文字回复）'}")
        return "\n".join(out)

    def _history(self, key: str, via: str):
        try:
            r = self.gw.call("session", {"key": key})
            self._say(self._rounds(r.get("messages") or [], (r.get("session") or {}).get("agent")), via)
        except Exception as e:
            self._say(f"读不到历史：{e}", via)

    def _call(self, method: str, params: dict, via: str, ok: str):
        try:
            self.gw.call(method, params)
            if ok:
                self._say(ok, via)
        except Exception as e:
            self._say(f"⚠ {e}", via)

    def _forward(self, text: str, via: str):
        with self.lock:
            st = self.state
            idle = time.time() - st.get("last", 0)
            st.update(last=time.time(), via=via)
            key = st["key"]
        if idle > REMIND_IDLE:
            self._say(f"（提醒：你仍在直连「{self.label}」，这条直接发给它。/退 回到大脑）", via)
        ids, body = [], []
        for line in text.splitlines():
            m = ATT_LINE.match(line.strip())
            (ids.append(m.group(1)) if m else body.append(line))
        s = self._session(key)
        if not s:
            node = getattr(self.gw, "nodes", {}).get(key.split("/", 1)[0])
            if node is not None and not node.online:      # e.g. just after a restart, before the computer reconnects
                return self._say(f"「{node.label}」还没连上网关，这条没发出去。等几秒再发；仍在直连「{self.label}」。", via)
            return self._say("找不到这个会话了。/退 回到大脑。", via)
        if s.get("nodeOnline") is False:
            return self._say(f"「{s.get('nodeLabel')}」现在离线，发不出去。等它连上再发，或 /退 回到大脑。", via)
        try:
            atts = self.brain._upload(key.split("/", 1)[0], ids)
            self.gw.call("send", {"key": key, "prompt": "\n".join(body).strip(), "attachments": atts,
                                  "mode": (s.get("drv") or {}).get("mode") or DEFAULT_MODE})
        except Exception as e:
            return self._say(f"⚠ 没发出去：{e}", via)
        with self.lock:
            if self.state and self.state["key"] == key:
                self.state["sent"] = self.state.get("sent", 0) + 1
        self.brain._save()

    def _respond(self, allow: bool, arg: str, via: str):
        s = self._session(self.state["key"]) or {}
        pend = [p for p in s.get("pending") or [] if p.get("kind") != "question"]
        if not pend:
            asks = [p for p in s.get("pending") or [] if p.get("kind") == "question"]
            return self._say("它在问你问题，请到网页上回答。" if asks else "现在没有需要确认的操作。", via)
        n, _, reason = arg.partition(" ") if arg[:1].isdigit() else ("1", "", arg)
        i = int(n) - 1 if n.isdigit() else 0
        if not 0 <= i < len(pend):
            return self._say(f"没有第 {n} 个确认，现在有 {len(pend)} 个。", via)
        p = pend[i]
        opt = next((o for o in p.get("options") or [] if o.get("style") == ("primary" if allow else "danger")), None)
        if not opt:
            return self._say("这个确认没有对应的选项，请到网页上处理。", via)
        self._call("respond", {"key": self.state["key"], "id": p["id"], "option": opt["id"], "text": reason.strip()},
                   via, f"已{opt.get('label') or ('允许' if allow else '拒绝')}：{short(p.get('title'), 40)}")

    # ---- what the session does -----------------------------------------------------------
    def _pending(self, s: dict, force: bool = False):
        pend = s.get("pending") or []
        new = [p for p in pend if force or p.get("id") not in self.notified]
        if not new:
            return
        self.notified |= {p.get("id") for p in pend}
        self._flush()
        lines = []
        for i, p in enumerate(pend, 1):
            if p.get("kind") == "question":
                lines.append(f"{i}. 它在问你：{short(p.get('title'), 80)} —— 请到网页上回答")
                continue
            body = short(p.get("detail"), 600)
            lines.append(f"{i}. {p.get('title') or '需要确认'}" + (f"\n{body}" if body else "")
                         + (f"\n原因：{short(p['reason'], 160)}" if p.get("reason") else ""))
        tail = "回复 /允许 同意，/拒绝 [理由] 拒绝" + ("（多个时加序号，如 /允许 2）" if len(pend) > 1 else "")
        self._say("⏳ 需要你确认：\n" + "\n".join(lines) + "\n" + tail, who=self.label)

    def _flush(self):
        if self.buf:
            text, self.buf = "\n\n".join(self.buf), []
            self._say(text, who=self.label)

    def _watch(self):
        q = self.gw.subscribe()
        while True:
            try:
                ev, d = q.get(timeout=0.5)
            except queue.Empty:
                with self.lock:
                    if self.buf and time.time() >= self.flush_at:
                        self._flush()
                continue
            try:
                with self.lock:
                    if self.state:
                        self._event(ev, d)
            except Exception as e:
                print(f"[直连] 处理事件出错：{type(e).__name__}: {e}")

    def _event(self, ev: str, d: dict):
        key = self.state["key"]
        if ev == "msgs" and d.get("key") == key:
            for m in d.get("msgs") or []:
                role, text = m.get("role"), (m.get("text") or "").strip()
                if role == "assistant" and text:
                    self.buf.append(text)
                elif role == "error" and text:
                    self._flush()
                    self._say("⚠ " + text, who=self.label)
                elif role == "meta":
                    self.turn_meta = text
                elif role == "system" and text and not text.startswith("已切换"):
                    self.buf.append(f"（{text}）")
            self.flush_at = time.time() + MERGE
        elif ev == "upsert":
            for s in d.get("sessions") or []:
                if s.get("key") != key:
                    continue
                prev, cur = self.prev_status, s.get("status")
                self.prev_status = cur
                if cur == "waiting":
                    self._pending(s)
                elif prev in ("busy", "waiting") and cur in ("idle", "done"):
                    self._flush()
                    meta, self.turn_meta = self.turn_meta, ""
                    self._say("✅ 这一轮结束了" + (f"（{meta}）" if meta else "") + "。继续发消息，或 /退 回到大脑。", who=self.label)
                elif cur == "failed" and prev != "failed":
                    self._flush()
                    self._say(f"❌ 出错了：{short(s.get('error'), 300) or '（没有详情）'}", who=self.label)
                if s.get("nodeOnline") is False and prev is not None and cur == prev and not self.state.get("offline_told"):
                    self.state["offline_told"] = True
                    self._say(f"「{s.get('nodeLabel')}」离线了，它的回复要等电脑重新连上才能收到。", who="中控")
                elif s.get("nodeOnline") is not False:
                    self.state.pop("offline_told", None)
        elif ev == "remove" and key in (d.get("keys") or []):
            self._leave(f"会话「{self.label}」已经不存在，已退出直连，回到大脑。", self.state.get("via") or "web")
