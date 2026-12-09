"""Readers that follow each agent's own transcript files (read-only, nothing is changed)."""
from __future__ import annotations

import glob
import json
import os
import re
import time

from .model import Session, Store, TOOL_TEXT_LIMIT, clip, home, parse_ts

TAIL_INDEX = 256 * 1024        # bytes read per file when first indexing it
TAIL_DEEP = 4 * 1024 * 1024    # bytes read when a session is opened in the UI
MAX_LINE = 3 * 1024 * 1024     # lines longer than this are skipped (request blobs)


def read_lines(path: str, start: int, end: int, skip_partial: bool):
    """Complete lines in [start, end) and the offset just past the last one."""
    if end <= start:
        return [], start
    with open(path, "rb") as f:
        f.seek(start)
        data = f.read(end - start)
    base = start
    if skip_partial and start > 0:
        nl = data.find(b"\n")
        if nl < 0:
            return [], start
        data, base = data[nl + 1:], start + nl + 1
    last = data.rfind(b"\n")
    if last < 0:
        return [], base
    return data[: last + 1].splitlines(), base + last + 1


def tool_summary(name: str, inp) -> str:
    if isinstance(inp, str):
        try:
            inp = json.loads(inp)
        except ValueError:
            return clip(inp, TOOL_TEXT_LIMIT)
    if isinstance(inp, dict):
        for k in ("description", "command", "cmd", "CommandLine", "file_path", "path", "Path", "AbsolutePath", "TargetFile",
                  "pattern", "Query", "url", "Url", "query", "prompt", "skill", "toolSummary"):
            v = inp.get(k)
            if v:
                extra = ""
                if k == "description" and inp.get("command"):
                    extra = "\n$ " + str(inp["command"])
                return clip(f"{v}{extra}", TOOL_TEXT_LIMIT)
        return clip(json.dumps(inp, ensure_ascii=False), TOOL_TEXT_LIMIT)
    return clip(inp, TOOL_TEXT_LIMIT)


def block_text(content) -> str:
    if isinstance(content, str):
        return content
    if isinstance(content, list):
        out = []
        for b in content:
            if isinstance(b, dict):
                if b.get("type") in ("text", "input_text", "output_text"):
                    out.append(b.get("text", ""))
                elif b.get("type") in ("image", "input_image"):
                    out.append("[图片]")
            elif isinstance(b, str):
                out.append(b)
        return "\n".join(out)
    return "" if content is None else str(content)


# ============================================================ Claude Code
CLAUDE_KEEP = {b"user", b"assistant", b"ai-title", b"custom-title", b"summary", b"last-prompt", b"system"}
SYSTEM_TAGS = ("<command-name>", "<command-message>", "<local-command", "<system-reminder>", "<task-notification>",
               "Caveat:", "<user-prompt-submit-hook>", "<bash-")


def _win_alive(pid) -> bool:
    """Windows has no /proc: ask the kernel whether the process is still running."""
    import ctypes
    try:
        pid = int(pid)
    except (TypeError, ValueError):
        return False
    k32 = ctypes.windll.kernel32
    h = k32.OpenProcess(0x1000, False, pid)        # PROCESS_QUERY_LIMITED_INFORMATION
    if not h:
        return False
    try:
        code = ctypes.c_ulong()
        return bool(k32.GetExitCodeProcess(h, ctypes.byref(code))) and code.value == 259   # STILL_ACTIVE
    finally:
        k32.CloseHandle(h)


class ClaudeSource:
    agent = "claude"

    def __init__(self, store: Store):
        self.store = store
        self.root = home(".claude", "projects")
        self.reg_dir = home(".claude", "sessions")
        self.files: dict[str, Session] = {}

    # ---- live process registry -----------------------------------------
    @staticmethod
    def _alive(pid, proc_start) -> bool:
        if os.name == "nt":
            return _win_alive(pid)
        try:
            with open(f"/proc/{int(pid)}/stat") as f:
                stat = f.read()
        except (OSError, ValueError):
            return False
        fields = stat[stat.rindex(")") + 2:].split()
        return not proc_start or (len(fields) > 19 and fields[19] == str(proc_start))

    def poll_registry(self):
        live: dict[str, dict] = {}
        for path in glob.glob(os.path.join(self.reg_dir, "*.json")):
            try:
                with open(path) as f:
                    d = json.load(f)
            except (OSError, ValueError):
                continue
            sid = d.get("sessionId")
            if d.get("pid") in self.store.own_pids:
                continue          # started by the hub itself, not an IDE or terminal session
            if sid and self._alive(d.get("pid"), d.get("procStart")):
                prev = live.get(sid)
                if not prev or d.get("updatedAt", 0) > prev.get("updatedAt", 0):
                    live[sid] = d
        st = self.store
        for sess in [s for s in st.sessions.values() if s.agent == "claude"]:
            if sess.reg and sess.id not in live:
                sess.reg = None
                st.touch(sess)
        for sid, d in live.items():
            sess = st.get("claude", sid)
            old = sess.reg
            sess.reg = d
            sess.name = d.get("name") or sess.name
            sess.surface = d.get("entrypoint") or sess.surface
            sess.cwd = sess.cwd or d.get("cwd", "")
            sess.updated = max(sess.updated, int(d.get("statusUpdatedAt") or d.get("updatedAt") or 0))
            if not old or old.get("status") != d.get("status") or old.get("name") != d.get("name"):
                st.touch(sess)

    # ---- transcripts ----------------------------------------------------
    def poll_files(self):
        for path in glob.glob(os.path.join(self.root, "*", "*.jsonl")):
            try:
                stt = os.stat(path)
            except OSError:
                continue
            sess = self.files.get(path)
            if sess is None:
                sid = os.path.basename(path)[:-6]
                existed = f"claude:{sid}" in self.store.sessions
                sess = self.store.get("claude", sid)
                if existed:
                    sess.gen += 1        # a browser may already show this session: make it reload
                sess.path = path
                self.files[path] = sess
                lines, sess.offset = read_lines(path, max(0, stt.st_size - TAIL_INDEX), stt.st_size, True)
                self._parse(sess, lines, live=False)
                sess.deep = sess.deep or stt.st_size <= TAIL_INDEX
                sess.mtime = stt.st_mtime
                sess.updated = max(sess.updated, int(stt.st_mtime * 1000))
                self.store.touch(sess)
            elif stt.st_size > sess.offset:
                lines, sess.offset = read_lines(path, sess.offset, stt.st_size, False)
                self._parse(sess, lines, live=True)
                sess.mtime = stt.st_mtime
            elif stt.st_size < sess.offset:      # rewritten: start over
                sess.offset = 0
                sess.reset_messages()

    def deep_load(self, sess: Session):
        if sess.deep or not sess.path:
            return
        sess.reset_messages()
        lines, _ = read_lines(sess.path, max(0, sess.offset - TAIL_DEEP), sess.offset, True)
        self._parse(sess, lines, live=False)
        sess.deep = True
        self.store.touch(sess)

    def _parse(self, sess: Session, lines, live: bool):
        add = self.store.add_msg if live else (lambda s, *a, **k: s.add(*a, **k))
        for raw in lines:
            if len(raw) > MAX_LINE:
                continue
            if raw.startswith(b'{"type":"'):
                t = raw[9: raw.find(b'"', 9)]
                if t not in CLAUDE_KEEP:
                    continue
            try:
                d = json.loads(raw)
            except ValueError:
                continue
            self._line(sess, d, add)

    def _line(self, sess: Session, d: dict, add):
        t = d.get("type")
        if t == "ai-title":
            sess.ai_title = d.get("aiTitle") or sess.ai_title
            return
        if t == "custom-title":
            sess.custom_title = d.get("customTitle") or sess.custom_title
            return
        if t == "summary":
            sess.title = d.get("summary") or sess.title
            return
        if t == "last-prompt":
            sess.last_prompt = d.get("lastPrompt") or sess.last_prompt
            return
        if d.get("isSidechain"):
            return
        ts = parse_ts(d.get("timestamp"))
        if d.get("cwd"):
            sess.cwd = d["cwd"]
        if t == "system":
            sub = d.get("subtype")
            if sub == "compact_boundary":
                add(sess, "system", "上下文已压缩", ts)
            elif sub == "api_error" or d.get("level") == "error":
                add(sess, "error", clip(d.get("content") or d.get("error") or "API 错误", 800), ts)
            return
        msg = d.get("message") or {}
        content = msg.get("content")
        blocks = [{"type": "text", "text": content}] if isinstance(content, str) else (content or [])
        if t == "user":
            texts, images = [], 0
            for b in blocks:
                if not isinstance(b, dict):
                    continue
                bt = b.get("type")
                if bt == "text":
                    text = b.get("text", "")
                    if d.get("isMeta") or text.lstrip().startswith(SYSTEM_TAGS):
                        if "<command-name>" in text:
                            add(sess, "system", clip(text, 300), ts)
                        continue
                    texts.append(text)
                elif bt == "tool_result":
                    out = clip(block_text(b.get("content")), TOOL_TEXT_LIMIT)
                    add(sess, "result", out, ts, error=bool(b.get("is_error")) or None)
                elif bt == "image":
                    images += 1
            if texts or images:
                text = ("[图片]" * images + "\n" if images else "") + "\n".join(texts)
                if not sess.seen_local(text):
                    add(sess, "user", clip(text.strip()), ts)
        elif t == "assistant":
            u = msg.get("usage")
            if isinstance(u, dict) and msg.get("model") != "<synthetic>":
                ctx = (u.get("input_tokens") or 0) + (u.get("cache_read_input_tokens") or 0) + (u.get("cache_creation_input_tokens") or 0)
                if ctx:
                    sess.usage = {**sess.usage, "context": ctx, "model": msg.get("model") or sess.usage.get("model")}
            for b in blocks:
                if not isinstance(b, dict):
                    continue
                bt = b.get("type")
                if bt == "text" and b.get("text", "").strip():
                    add(sess, "assistant", clip(b["text"]), ts)
                elif bt == "tool_use":
                    add(sess, "tool", tool_summary(b.get("name", ""), b.get("input")), ts, name=b.get("name"))


# ============================================================ Codex
CODEX_SKIP_USER = ("<environment_context>", "<user_instructions>", "<permissions", "# AGENTS.md", "<turn_aborted>",
                   "<user_shell_command>", "<INSTRUCTIONS>", "<app-context>", "<skill", "<external_")


IMAGE_TAG = re.compile(r"<image\b[^>]*>.*?</image>", re.S)


class CodexSource:
    agent = "codex"

    def __init__(self, store: Store):
        self.store = store
        self.root = home(".codex", "sessions")
        self.index = home(".codex", "session_index.jsonl")
        self.hint = home(".codex", "agent-status.json")
        self.files: dict[str, Session] = {}
        self.index_mtime = 0.0
        self.names: dict[str, str] = {}

    def poll(self):
        self._poll_index()
        for path in glob.glob(os.path.join(self.root, "*", "*", "*", "rollout-*.jsonl")):
            try:
                stt = os.stat(path)
            except OSError:
                continue
            sess = self.files.get(path)
            if sess is None:
                sid = os.path.basename(path)[-42:-6]
                existed = f"codex:{sid}" in self.store.sessions
                sess = self.store.get("codex", sid)
                if existed:
                    sess.gen += 1        # a browser may already show this session: make it reload
                sess.path = path
                self.files[path] = sess
                self._head(sess)
                lines, sess.offset = read_lines(path, max(0, stt.st_size - TAIL_INDEX), stt.st_size, True)
                self._parse(sess, lines, live=False)
                sess.deep = sess.deep or stt.st_size <= TAIL_INDEX
                sess.mtime = stt.st_mtime
                sess.updated = max(sess.updated, int(stt.st_mtime * 1000))
                sess.title = self.names.get(sid, sess.title)
                self.store.touch(sess)
            elif stt.st_size > sess.offset:
                lines, sess.offset = read_lines(path, sess.offset, stt.st_size, False)
                self._parse(sess, lines, live=True)
                sess.mtime = stt.st_mtime
        self._poll_hint()

    def _poll_index(self):
        try:
            m = os.path.getmtime(self.index)
        except OSError:
            return
        if m == self.index_mtime:
            return
        self.index_mtime = m
        try:
            with open(self.index, encoding="utf-8") as f:
                for line in f:
                    try:
                        d = json.loads(line)
                    except ValueError:
                        continue
                    if d.get("id") and d.get("thread_name"):
                        self.names[d["id"]] = d["thread_name"]
        except OSError:
            return
        for sid, name in self.names.items():
            sess = self.store.sessions.get(f"codex:{sid}")
            if sess and sess.title != name:
                sess.title = name
                self.store.touch(sess)

    def _poll_hint(self):
        try:
            with open(self.hint) as f:
                d = json.load(f)
        except (OSError, ValueError):
            d = {}
        target = d.get("session_id")
        waiting = d.get("event") == "PermissionRequest" or d.get("state") in ("confirming", "waiting")
        for sess in self.files.values():
            w = bool(waiting and sess.id == target and sess.turn_open)
            if w != sess.waiting_hint:
                sess.waiting_hint = w
                self.store.touch(sess)

    def _head(self, sess: Session):
        try:
            with open(sess.path, "rb") as f:
                first = f.readline(8 * 1024 * 1024)
            p = json.loads(first).get("payload", {})
        except (OSError, ValueError):
            return
        sess.cwd = p.get("cwd") or sess.cwd
        sess.surface = p.get("originator") or p.get("source") or ""

    def deep_load(self, sess: Session):
        if sess.deep or not sess.path:
            return
        sess.reset_messages()
        lines, _ = read_lines(sess.path, max(0, sess.offset - TAIL_DEEP), sess.offset, True)
        self._parse(sess, lines, live=False)
        sess.deep = True
        self.store.touch(sess)

    def _parse(self, sess: Session, lines, live: bool):
        add = self.store.add_msg if live else (lambda s, *a, **k: s.add(*a, **k))
        for raw in lines:
            if len(raw) > MAX_LINE:
                continue
            try:
                d = json.loads(raw)
            except ValueError:
                continue
            self._line(sess, d, add, live)

    def _line(self, sess: Session, d: dict, add, live: bool):
        t = d.get("type")
        p = d.get("payload") or {}
        ts = parse_ts(d.get("timestamp"))
        if t == "session_meta":
            sess.cwd = p.get("cwd") or sess.cwd
            sess.surface = p.get("originator") or sess.surface
        elif t == "turn_context":
            sess.cwd = p.get("cwd") or sess.cwd
            if p.get("model"):
                sess.usage = {**sess.usage, "model": p["model"], "effort": p.get("effort") or sess.usage.get("effort")}
        elif t == "event_msg":
            pt = p.get("type", "")
            if pt == "task_started":
                sess.turn_open = True
                sess.error = ""
            elif pt in ("task_complete", "turn_aborted", "shutdown_complete"):
                sess.turn_open = False
                if pt == "turn_aborted":
                    add(sess, "system", "本轮已中止", ts)
            elif pt in ("error", "stream_error"):
                add(sess, "error", clip(p.get("message") or p, 800), ts)
            elif pt == "token_count" and isinstance(p.get("info"), dict):
                info = p["info"]
                tot = info.get("total_token_usage") or {}
                last = info.get("last_token_usage") or {}
                sess.usage = {**sess.usage, "input": tot.get("input_tokens", 0), "cached": tot.get("cached_input_tokens", 0),
                              "output": tot.get("output_tokens", 0) + tot.get("reasoning_output_tokens", 0),
                              "context": last.get("input_tokens") or sess.usage.get("context"),
                              "window": info.get("model_context_window") or sess.usage.get("window")}
            if live:
                self.store.touch(sess)
        elif t == "response_item":
            pt = p.get("type")
            if pt == "message":
                role = p.get("role")
                text = block_text(p.get("content"))
                if role == "user":
                    if text.lstrip().startswith(CODEX_SKIP_USER):
                        return
                    text = IMAGE_TAG.sub("[图片]", text).replace("[图片]\n[图片]", "[图片]").strip()
                    if not sess.seen_local(text):
                        add(sess, "user", clip(text), ts)
                elif role == "assistant" and text.strip():
                    add(sess, "assistant", clip(text), ts)
            elif pt in ("function_call", "custom_tool_call"):
                add(sess, "tool", tool_summary(p.get("name", ""), p.get("arguments") or p.get("input")), ts, name=p.get("name"))
            elif pt == "local_shell_call":
                cmd = (p.get("action") or {}).get("command")
                add(sess, "tool", clip(" ".join(cmd) if isinstance(cmd, list) else cmd, TOOL_TEXT_LIMIT), ts, name="shell")
            elif pt in ("function_call_output", "custom_tool_call_output", "local_shell_call_output"):
                out = p.get("output")
                if isinstance(out, dict):
                    out = out.get("output") or out.get("content") or json.dumps(out, ensure_ascii=False)
                add(sess, "result", clip(block_text(out), TOOL_TEXT_LIMIT), ts)
            elif pt == "web_search_call":
                add(sess, "tool", tool_summary("web_search", p.get("action")), ts, name="web_search")


class Watcher:
    """Polls every source once a second and pushes changes to subscribers."""

    def __init__(self, store: Store, interval: float = 1.0):
        self.store = store
        self.interval = interval
        self.claude = ClaudeSource(store)
        self.codex = CodexSource(store)

    def tick(self):
        with self.store.lock:
            for step in (self.claude.poll_files, self.claude.poll_registry, self.codex.poll):
                try:
                    step()
                except Exception as e:  # one broken file must not stop the hub
                    print(f"[watcher] {step.__qualname__}: {e!r}")
        self.store.flush()

    def poll_now(self):
        """Read new transcript lines right away (drivers call this before showing a turn summary)."""
        with self.store.lock:
            try:
                self.claude.poll_files()
                self.codex.poll()
            except Exception as e:
                print(f"[watcher] poll_now: {e!r}")

    def deep_load(self, sess: Session):
        src = {"claude": self.claude, "codex": self.codex}.get(sess.agent)
        if src:
            src.deep_load(sess)

    def run(self):
        while True:
            started = time.time()
            self.tick()
            time.sleep(max(0.2, self.interval - (time.time() - started)))
