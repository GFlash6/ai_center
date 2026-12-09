"""Shared session model and the in-memory store that pushes changes to the browser."""
from __future__ import annotations

import os
import queue
import re
import threading
import time
from datetime import datetime

MAX_MESSAGES = 800          # messages kept per session in memory
TEXT_LIMIT = 8000           # longest text kept for one message
TOOL_TEXT_LIMIT = 2000      # longest tool input/output kept

STATUS_ORDER = {"waiting": 0, "busy": 1, "failed": 2, "idle": 3, "done": 4}


def now_ms() -> int:
    return int(time.time() * 1000)


_FRACTION = re.compile(r"(\.\d{1,6})\d*")


def parse_ts(value) -> int:
    """ISO-8601 string or epoch number -> epoch milliseconds (0 when unknown)."""
    if value is None:
        return 0
    if isinstance(value, (int, float)):
        return int(value if value > 1e11 else value * 1000)
    try:
        text = _FRACTION.sub(r"\1", str(value).replace("Z", "+00:00"), count=1)
        return int(datetime.fromisoformat(text).timestamp() * 1000)
    except ValueError:
        return 0


def clip(text, limit: int = TEXT_LIMIT) -> str:
    text = "" if text is None else str(text)
    if len(text) <= limit:
        return text
    return text[:limit] + f"\n…（已截断，共 {len(text)} 字）"


class Session:
    def __init__(self, agent: str, sid: str):
        self.agent = agent
        self.id = sid
        self.key = f"{agent}:{sid}"
        self.title = ""
        self.ai_title = ""
        self.custom_title = ""
        self.last_prompt = ""
        self.first_prompt = ""
        self.cwd = ""
        self.surface = ""
        self.name = ""
        self.updated = 0
        self.messages: list[dict] = []
        self.seq = 0
        self.gen = 0               # bumps when messages are reloaded from scratch
        self.last_user = ""
        self.last_reply = ""
        # file following
        self.path: str | None = None
        self.offset = 0
        self.mtime = 0.0
        self.deep = False
        # live state seen in files and registries
        self.reg: dict | None = None       # Claude live-process registry entry (an IDE or terminal)
        self.turn_open = False             # Codex: a turn started and has not finished
        self.waiting_hint = False          # Codex: hook says it waits for approval
        self.error = ""                    # last failure reported by the hub
        self.status = "done"
        # hub-driven state
        self.driver = None                 # hub.drivers.Driver while the hub runs this session
        self.stream = ""                   # text the agent is writing right now
        self.usage: dict = {}              # model, context, window, input, output, cached, cost
        self.history_only = False          # known from a listing; messages not loaded yet
        self.local_users: list[str] = []   # messages the hub sent, not yet seen in the transcript file

    def seen_local(self, text: str) -> bool:
        """True (and forget it) when a transcript user message is one the hub already showed."""
        norm = " ".join(text.split())
        for i, lt in enumerate(self.local_users):
            if lt and lt in norm:
                del self.local_users[i]
                return True
        return False

    # ---- messages -------------------------------------------------------
    def add(self, role: str, text: str, ts: int = 0, **extra) -> dict:
        msg = {"seq": self.seq, "role": role, "text": text, "ts": ts or 0}
        msg.update({k: v for k, v in extra.items() if v not in (None, "")})
        self.seq += 1
        self.messages.append(msg)
        if len(self.messages) > MAX_MESSAGES:
            del self.messages[: len(self.messages) - MAX_MESSAGES]
        if ts:
            self.updated = max(self.updated, ts)
        if role == "user":
            self.last_user = text
            if not self.first_prompt:
                self.first_prompt = text
        elif role == "assistant" and text.strip():
            self.last_reply = text
        return msg

    def reset_messages(self):
        self.messages = []
        self.seq = 0
        self.gen += 1

    # ---- status ---------------------------------------------------------
    def compute_status(self) -> str:
        d = self.driver
        if d is not None and d.alive:
            if d.pending:
                return "waiting"
            if d.busy:
                return "busy"
        if self.reg:
            st = self.reg.get("status")
            if st == "waiting":
                return "waiting"
            if st == "busy":
                return "busy"
        if self.agent == "codex" and d is None:
            if self.waiting_hint:
                return "waiting"
            if self.turn_open and time.time() - self.mtime < 900:
                return "busy"
        if self.error:
            return "failed"
        if self.reg or (d is not None and d.alive):
            return "idle"
        return "done"

    def display_title(self) -> str:
        for t in (self.custom_title, self.ai_title, self.title, self.name):
            if t:
                return t
        prompt = self.first_prompt or self.last_prompt
        lines = [ln.strip() for ln in prompt.splitlines() if ln.strip() and ln.strip().replace("[图片]", "")]
        return (lines[0][:60] if lines else "") or self.id[:8]

    def summary(self) -> dict:
        d = self.driver if self.driver is not None and self.driver.alive else None
        return {
            "key": self.key,
            "agent": self.agent,
            "id": self.id,
            "title": self.display_title(),
            "name": self.name,
            "cwd": self.cwd,
            "surface": self.surface,
            "status": self.status,
            "live": bool(self.reg),
            "pid": (self.reg or {}).get("pid"),
            "updated": self.updated,
            "lastUser": clip(self.last_user, 200),
            "lastReply": clip(self.last_reply, 300),
            "count": self.seq,
            "gen": self.gen,
            "error": clip(self.error, 400),
            "drv": d.info() if d else None,
            "pending": d.public_pending() if d else [],
            "usage": self.usage,
        }


class Store:
    """All sessions plus a publish/subscribe channel for server-sent events."""

    def __init__(self):
        self.lock = threading.RLock()
        self.sessions: dict[str, Session] = {}
        self.own_pids: set[int] = set()     # processes the hub started (not IDE sessions)
        self._subs: set[queue.Queue] = set()
        self._dirty: set[str] = set()
        self._new_msgs: dict[str, list[dict]] = {}
        self._removed: list[str] = []
        self._extra: list[tuple[str, dict]] = []

    # ---- sessions -------------------------------------------------------
    def get(self, agent: str, sid: str, create: bool = True) -> Session | None:
        key = f"{agent}:{sid}"
        sess = self.sessions.get(key)
        if sess is None and create:
            sess = self.sessions[key] = Session(agent, sid)
            self._dirty.add(key)
        return sess

    def add_msg(self, sess: Session, role: str, text: str, ts: int = 0, **extra):
        msg = sess.add(role, text, ts or now_ms(), **extra)
        self._new_msgs.setdefault(sess.key, []).append(msg)
        self._dirty.add(sess.key)

    def touch(self, sess: Session):
        self._dirty.add(sess.key)

    def remove(self, key: str):
        if self.sessions.pop(key, None) is not None:
            self._removed.append(key)
            self._dirty.discard(key)
            self._new_msgs.pop(key, None)

    def emit(self, event: str, data: dict):
        self._extra.append((event, data))

    def refresh_status(self, sess: Session):
        st = sess.compute_status()
        if st != sess.status:
            sess.status = st
            self._dirty.add(sess.key)

    def snapshot(self) -> list[dict]:
        with self.lock:
            return [s.summary() for s in self.sessions.values()]

    # ---- pub/sub --------------------------------------------------------
    def subscribe(self) -> queue.Queue:
        q: queue.Queue = queue.Queue(maxsize=5000)
        with self.lock:
            self._subs.add(q)
        return q

    def unsubscribe(self, q: queue.Queue):
        with self.lock:
            self._subs.discard(q)

    def push_now(self, event: str, data: dict):
        """Send one event right away, outside the batched flush (used for streaming text)."""
        with self.lock:
            subs = list(self._subs)
        for q in subs:
            try:
                q.put_nowait((event, data))
            except queue.Full:
                pass

    def flush(self):
        with self.lock:
            for sess in self.sessions.values():
                self.refresh_status(sess)
            events: list[tuple[str, dict]] = []
            if self._removed:
                events.append(("remove", {"keys": self._removed}))
            # messages before summaries, so a client sees the text before the status changes
            for key, msgs in self._new_msgs.items():
                sess = self.sessions.get(key)
                if sess:
                    events.append(("msgs", {"key": key, "gen": sess.gen, "msgs": msgs}))
            if self._dirty:
                events.append(("upsert", {"sessions": [self.sessions[k].summary() for k in self._dirty if k in self.sessions]}))
            events.extend(self._extra)
            self._removed, self._dirty, self._new_msgs, self._extra = [], set(), {}, []
            subs = list(self._subs)
        for q in subs:
            for ev in events:
                try:
                    q.put_nowait(ev)
                except queue.Full:
                    pass


def home(*parts: str) -> str:
    return os.path.join(os.path.expanduser("~"), *parts)
