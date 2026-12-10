"""Long-lived connections to agent CLIs: streaming text, permission prompts, interrupts, models, usage.

Claude Code  claude -p --input-format stream-json   (SDK control protocol on stdio)
Codex        codex app-server                        (JSON-RPC 2.0 on stdio)
Antigravity  agy acp                                 (Agent Client Protocol, JSON-RPC 2.0 on stdio)

Claude and Codex write their own transcript files, which the watcher shows; drivers add the live parts
(text being written, permission prompts, usage). Antigravity has no readable transcript, so its driver
adds every message itself.
"""
from __future__ import annotations

import base64
import glob
import json
import mimetypes
import os
import platform
import re
import shutil
import sys
import threading
import time
import uuid

from .model import Session, Store, TOOL_TEXT_LIMIT, clip, home, now_ms, parse_ts
from .rpc import JsonRpc, Proc, RpcError
from .sources import tool_summary

MODES = ("readonly", "ask", "auto", "full")
DEFAULT_MODE = "full"     # mode for new sessions when none is given
AGENTS = {"claude": "Claude Code", "codex": "Codex", "agy": "Antigravity"}
IDLE_CLOSE = 15 * 60          # close a driver idle this long (it is reopened on the next message)
MAX_UPLOAD = 25 * 1024 * 1024

HUB_COMMANDS = [
    {"name": "model", "hint": "<模型>", "desc": "切换模型"},
    {"name": "effort", "hint": "<强度>", "desc": "切换推理强度"},
    {"name": "mode", "hint": "readonly | ask | auto | full", "desc": "切换权限模式"},
    {"name": "compact", "hint": "", "desc": "压缩上下文"},
    {"name": "clear", "hint": "", "desc": "开一个新会话（同目录、同设置）"},
    {"name": "stop", "hint": "", "desc": "打断当前这一轮"},
    {"name": "usage", "hint": "", "desc": "显示用量"},
]
MODE_ALIASES = {"readonly": "readonly", "只读": "readonly", "plan": "readonly", "ask": "ask", "default": "ask",
                "需确认": "ask", "auto": "auto", "自动": "auto", "自动编辑": "auto", "full": "full", "完全放行": "full",
                "bypass": "full"}


# ------------------------------------------------------------------ helpers
def _version_key(path: str):
    m = re.search(r"-(\d+(?:\.\d+)+)", path)
    return tuple(int(x) for x in m.group(1).split(".")) if m else ()


def _newest(pattern: str) -> str | None:
    found = [p for p in glob.glob(home(pattern)) if os.access(p, os.X_OK)]
    return max(found, key=_version_key) if found else None


def find_bins(config: dict) -> dict[str, str | None]:
    bins = config.get("bins") or {}
    win = os.name == "nt"
    exe = ".exe" if win else ""
    arch = {"amd64": "x86_64", "x64": "x86_64", "arm64": "aarch64"}.get(platform.machine().lower(), platform.machine().lower())
    plat = {"win32": "windows", "darwin": "macos"}.get(sys.platform, "linux") + "-" + arch
    agy_home = home(f".gemini/bin/agy{exe}")
    return {
        # The VS Code extensions ship newer CLIs than the ones on PATH; prefer them.
        "claude": bins.get("claude") or _newest(f".vscode/extensions/anthropic.claude-code-*/resources/native-binary/claude{exe}")
                  or shutil.which("claude"),
        "codex": bins.get("codex") or _newest(f".vscode/extensions/openai.chatgpt-*/bin/{plat}/codex{exe}")
                 or shutil.which("codex"),
        # ~/.gemini/bin/agy is the self-updating copy; older copies may sit on PATH.
        "agy": bins.get("agy") or (agy_home if os.access(agy_home, os.X_OK) else None) or shutil.which("agy"),
    }


def child_env(config: dict) -> dict:
    """The hub's environment minus variables that would make a child think it runs inside another agent."""
    env = {k: v for k, v in os.environ.items()
           if not (k.startswith("CLAUDE") or k.startswith("CODEX_INTERNAL") or k.startswith("CODEX_THREAD")
                   or k.startswith("CODEX_SANDBOX"))}
    env.update({k: str(v) for k, v in (config.get("env") or {}).items()})
    return env


def fmt_tokens(n) -> str:
    n = int(n or 0)
    if n >= 1_000_000:
        return f"{n / 1_000_000:.2f}M"
    if n >= 1000:
        return f"{n / 1000:.1f}k"
    return str(n)


class Attachment:
    def __init__(self, path: str, name: str, mime: str):
        self.id = uuid.uuid4().hex[:12]
        self.path, self.name, self.mime = path, name, mime
        self.image = mime.startswith("image/")

    def b64(self) -> str:
        with open(self.path, "rb") as f:
            return base64.b64encode(f.read()).decode("ascii")

    def info(self) -> dict:
        return {"id": self.id, "name": self.name, "mime": self.mime, "image": self.image, "path": self.path,
                "size": os.path.getsize(self.path)}


def files_note(atts: list[Attachment]) -> str:
    files = [a for a in atts if not a.image]
    if not files:
        return ""
    return "\n\n附件（本机文件，请直接读取）：\n" + "\n".join(f"- {a.path}" for a in files)


# ------------------------------------------------------------------ base
class Driver:
    agent = ""

    def __init__(self, mgr: "Drivers", cwd: str, mode: str, model: str, effort: str):
        self.mgr = mgr
        self.store: Store = mgr.store
        self.cwd = cwd
        self.mode = mode if mode in MODES else DEFAULT_MODE
        self.model = model or ""
        self.effort = effort or ""
        self.sid = ""
        self.key = ""
        self.alive = False
        self.busy = False
        self.pending: dict[str, dict] = {}
        self.commands: list[dict] = []
        self.models: list[dict] = []
        self.efforts: list[str] = []
        self.last_active = time.time()
        self.turn_started = 0.0
        self.pid = 0

    # ---- shown to the browser ------------------------------------------
    def info(self) -> dict:
        return {"model": self.model, "effort": self.effort, "mode": self.mode, "busy": self.busy,
                "commands": self.commands, "models": self.models, "efforts": self.efforts,
                "steer": self.agent != "agy"}

    def public_pending(self) -> list[dict]:
        return [p["public"] for p in self.pending.values()]

    # ---- store helpers --------------------------------------------------
    def _sess(self) -> Session | None:
        return self.store.sessions.get(self.key)

    def msg(self, role: str, text: str, **extra):
        with self.store.lock:
            s = self._sess()
            if s:
                self.store.add_msg(s, role, text, now_ms(), **extra)
        self.store.flush()

    def touch(self):
        self.last_active = time.time()
        with self.store.lock:
            s = self._sess()
            if s:
                self.store.touch(s)
        self.store.flush()

    def stream_delta(self, text: str):
        if not text:
            return
        self.last_active = time.time()
        with self.store.lock:
            s = self._sess()
            if s:
                s.stream += text
        self.store.push_now("stream", {"key": self.key, "delta": text})

    def stream_end(self):
        with self.store.lock:
            s = self._sess()
            had = bool(s and s.stream)
            if s:
                s.stream = ""
        if had:
            self.store.push_now("stream", {"key": self.key, "end": True})

    def set_usage(self, **kv):
        with self.store.lock:
            s = self._sess()
            if s:
                s.usage = {**s.usage, **{k: v for k, v in kv.items() if v is not None}}
                self.store.touch(s)

    def usage(self) -> dict:
        with self.store.lock:
            s = self._sess()
            return dict(s.usage) if s else {}

    def show_user(self, text: str, atts: list[Attachment]):
        """Show the message at once; the transcript copy is skipped when it arrives."""
        shown = ("[图片]" * sum(a.image for a in atts) + "\n" if any(a.image for a in atts) else "") + (text or "")
        shown += "".join(f"\n[附件] {a.name}" for a in atts if not a.image)
        with self.store.lock:
            s = self._sess()
            if s:
                if text.strip():
                    s.local_users.append(" ".join(text.split()))
                    del s.local_users[:-10]
                self.store.add_msg(s, "user", clip(shown.strip()), now_ms())
        self.store.flush()

    def set_error(self, text: str):
        with self.store.lock:
            s = self._sess()
            if s:
                s.error = text
                self.store.touch(s)

    def turn_summary(self, status: str = "", inp=None, out=None, cost=None):
        parts = [status] if status else []
        if self.turn_started:
            parts.append(f"{time.time() - self.turn_started:.1f}s")
        if inp:
            parts.append(f"输入 {fmt_tokens(inp)}")
        if out:
            parts.append(f"输出 {fmt_tokens(out)}")
        if cost:
            parts.append(f"${cost:.4f}")
        self.mgr.watcher.poll_now()        # show the turn's last messages before the summary
        self.msg("meta", " · ".join(parts))

    # ---- permission prompts -------------------------------------------
    def add_pending(self, pid: str, public: dict, resolve, auto_option: str | None = None):
        """Queue a prompt for the browser, or answer it at once in "full" mode."""
        if self.mode == "full" and auto_option and public.get("kind") != "question":
            resolve(auto_option, "", None)
            self.msg("system", f"已自动允许：{public.get('title', '')}")
            return
        public = {**public, "id": pid, "ts": now_ms()}
        self.pending[pid] = {"public": public, "resolve": resolve}
        self.touch()

    def respond(self, pid: str, option: str, text: str = "", answers: dict | None = None):
        entry = self.pending.pop(str(pid), None)
        if not entry:
            raise ValueError("这个请求已经处理过或已失效")
        try:
            entry["resolve"](option, text or "", answers)
        finally:
            self.touch()

    def drop_pending(self, pid: str):
        if self.pending.pop(str(pid), None):
            self.touch()

    # ---- lifecycle ------------------------------------------------------
    def attached(self):
        self.alive = True
        self.store.own_pids.add(self.pid)

    def exited(self, code: int, stderr: list[str], expected: bool, pid: int = 0):
        if pid and pid != self.pid:
            return              # an earlier process of this driver (restarted on purpose)
        self.alive = False
        self.busy = False
        self.pending.clear()
        self.stream_end()
        self.store.own_pids.discard(self.pid)
        if not expected:
            tail = "\n".join(stderr[-8:]) or f"退出码 {code}"
            self.set_error(f"{AGENTS[self.agent]} 进程意外退出：{tail}")
            self.msg("error", f"{AGENTS[self.agent]} 进程意外退出：{clip(tail, 1500)}")
        else:
            self.touch()

    # subclasses implement: start, submit, interrupt, set_model, set_effort, set_mode, compact, close


# ------------------------------------------------------------------ Claude Code
class ClaudeDriver(Driver):
    agent = "claude"
    PERM = {"readonly": "plan", "ask": "default", "auto": "acceptEdits", "full": "bypassPermissions"}
    EFFORTS = ["low", "medium", "high", "xhigh", "max"]

    def __init__(self, *a):
        super().__init__(*a)
        self.proc: Proc | None = None
        self._n = 0
        self._waiters: dict[str, list] = {}
        self.has_turn = False
        self.interrupting = False
        self.proc_cost = 0.0
        self.cost_base = 0.0
        self.efforts = self.EFFORTS
        self.models = self.mgr.claude_models()

    def start(self, resume_sid: str | None = None):
        self.sid = resume_sid or str(uuid.uuid4())
        self.key = f"claude:{self.sid}"
        self.has_turn = bool(resume_sid)
        self._spawn()

    def _spawn(self):
        cmd = [self.mgr.bins["claude"], "-p", "--input-format", "stream-json", "--output-format", "stream-json",
               "--verbose", "--include-partial-messages", "--permission-prompt-tool", "stdio", "--permission-prompts", "host",
               "--permission-mode", self.PERM[self.mode],
               # only lets the hub switch to bypass mode later; it bypasses nothing by itself
               "--allow-dangerously-skip-permissions"]
        if self.model:
            cmd += ["--model", self.model]
        if self.effort:
            cmd += ["--effort", self.effort]
        cmd += ["--resume", self.sid] if self.has_turn else ["--session-id", self.sid]
        proc = Proc(cmd, self.cwd, self.mgr.env, self._on_line, lambda c, e: self.exited(c, e, proc.closing, proc.pid), "claude")
        self.proc = proc
        self.pid = proc.pid
        self.attached()
        self.proc_cost = 0.0
        self.cost_base = float(self.usage().get("cost") or 0)     # cost before this process
        resp = self._control({"subtype": "initialize", "hooks": None}, timeout=90)
        cmds = resp.get("commands") if isinstance(resp, dict) else None
        if isinstance(cmds, list):
            self.commands = [{"name": c.get("name"), "desc": c.get("description", ""), "hint": c.get("argumentHint", "")}
                             for c in cmds if isinstance(c, dict) and c.get("name")]

    def _control(self, request: dict, timeout: float = 30) -> dict:
        self._n += 1
        rid = f"hub_{self._n}"
        w = [threading.Event(), None]
        self._waiters[rid] = w
        self.proc.write({"type": "control_request", "request_id": rid, "request": request})
        if not w[0].wait(timeout):
            self._waiters.pop(rid, None)
            raise RpcError(f"Claude 没有响应 {request.get('subtype')}")
        resp = w[1] or {}
        if resp.get("subtype") == "error":
            raise RpcError(resp.get("error") or "Claude 返回错误")
        return resp.get("response") or {}

    def _reply(self, rid: str, response: dict):
        self.proc.write({"type": "control_response",
                         "response": {"subtype": "success", "request_id": rid, "response": response}})

    def _reply_error(self, rid: str, error: str):
        self.proc.write({"type": "control_response", "response": {"subtype": "error", "request_id": rid, "error": error}})

    # ---- events ---------------------------------------------------------
    def _on_line(self, ev: dict):
        t = ev.get("type")
        if t == "control_response":
            resp = ev.get("response") or {}
            w = self._waiters.pop(resp.get("request_id"), None)
            if w:
                w[1] = resp
                w[0].set()
            return
        if t == "control_request":
            req = ev.get("request") or {}
            if req.get("subtype") == "can_use_tool":
                self._permission(ev["request_id"], req)
            else:
                self._reply_error(ev["request_id"], f"AI 中控台不支持 {req.get('subtype')}")
            return
        if t == "control_cancel_request":
            self.drop_pending(ev.get("request_id"))
            return
        if t == "stream_event":
            if ev.get("parent_tool_use_id") is None:
                e = ev.get("event") or {}
                d = e.get("delta") or {}
                if e.get("type") == "content_block_delta" and d.get("type") == "text_delta":
                    self.stream_delta(d.get("text", ""))
            return
        if t == "assistant" and ev.get("parent_tool_use_id") is None:
            m = ev.get("message") or {}
            u = m.get("usage") or {}
            ctx = (u.get("input_tokens") or 0) + (u.get("cache_read_input_tokens") or 0) + (u.get("cache_creation_input_tokens") or 0)
            if ctx:
                self.set_usage(context=ctx, model=m.get("model"))
            if any(isinstance(b, dict) and b.get("type") == "text" for b in m.get("content") or []):
                self.mgr.watcher.poll_now()
                self.stream_end()
            self.last_active = time.time()
            return
        if t == "system" and ev.get("subtype") == "init":
            self.model = ev.get("model") or self.model
            self.touch()
            return
        if t == "result":
            self._result(ev)

    def _result(self, ev: dict):
        self.busy = False
        self.stream_end()
        u = ev.get("usage") or {}
        inp = (u.get("input_tokens") or 0) + (u.get("cache_read_input_tokens") or 0) + (u.get("cache_creation_input_tokens") or 0)
        out = u.get("output_tokens") or 0
        total = float(ev.get("total_cost_usd") or 0)       # cumulative for this process
        turn_cost = max(0.0, total - self.proc_cost)
        self.proc_cost = total
        old = self.usage()
        self.set_usage(cost=round(self.cost_base + total, 6), input=(old.get("input") or 0) + inp,
                       output=(old.get("output") or 0) + out, turns=(old.get("turns") or 0) + 1)
        status = ""
        if self.interrupting:
            status = "已打断"
        elif ev.get("is_error") or ev.get("subtype") not in (None, "success"):
            status = "出错"
            detail = ev.get("result") or ev.get("subtype") or "执行出错"
            self.msg("error", clip(detail, 2000))
        self.interrupting = False
        denied = ev.get("permission_denials") or []
        if denied and self.mode != "full":
            names = sorted({d.get("tool_name", "?") for d in denied if isinstance(d, dict)})
            self.msg("system", f"有 {len(denied)} 次工具调用被权限模式拦下（{', '.join(names)}）")
        self.turn_summary(status, inp, out, turn_cost)

    def _permission(self, rid: str, req: dict):
        tool = req.get("tool_name", "")
        inp = req.get("input") or {}
        suggestions = req.get("permission_suggestions") or []

        def resolve(option, text, answers):
            if option in ("allow", "always"):
                resp = {"behavior": "allow", "updatedInput": inp}
                if option == "always" and suggestions:
                    resp["updatedPermissions"] = suggestions
            elif option == "answer":
                flat = {k: ", ".join(v) if isinstance(v, list) else str(v) for k, v in (answers or {}).items()}
                resp = {"behavior": "allow", "updatedInput": {**inp, "answers": flat}}
            else:
                resp = {"behavior": "deny", "message": text or "用户在 AI 中控台拒绝了这个操作"}
            self._reply(rid, resp)

        if tool == "AskUserQuestion":
            qs = [{"id": q.get("question", ""), "header": q.get("header", ""), "question": q.get("question", ""),
                   "multi": bool(q.get("multiSelect")),
                   "options": [{"label": o.get("label", ""), "desc": o.get("description", "")} for o in q.get("options") or []]}
                  for q in inp.get("questions") or []]
            public = {"kind": "question", "title": "Claude 在问你", "questions": qs,
                      "options": [{"id": "deny", "label": "不回答", "style": "danger"}]}
        elif tool == "ExitPlanMode":
            public = {"kind": "plan", "title": "Claude 的计划，批准后开始执行", "detail": clip(inp.get("plan", ""), 6000),
                      "options": [{"id": "allow", "label": "批准计划", "style": "primary"},
                                  {"id": "deny", "label": "继续修改计划", "style": "danger", "feedback": True}]}
        else:
            opts = [{"id": "allow", "label": "允许", "style": "primary"}]
            if suggestions:
                opts.append({"id": "always", "label": "总是允许", "hint": self._describe_rules(suggestions)})
            opts.append({"id": "deny", "label": "拒绝", "style": "danger", "feedback": True})
            reason = req.get("decision_reason") if isinstance(req.get("decision_reason"), str) else ""
            public = {"kind": "tool", "title": tool, "detail": self._describe_input(tool, inp),
                      "reason": reason or (f"路径：{req['blocked_path']}" if req.get("blocked_path") else ""), "options": opts}
        self.add_pending(rid, public, resolve, auto_option="allow")

    @staticmethod
    def _describe_input(tool: str, inp: dict) -> str:
        if tool == "Bash":
            return clip(f"{inp.get('description', '')}\n$ {inp.get('command', '')}".strip(), 4000)
        if tool in ("Edit", "MultiEdit"):
            edits = inp.get("edits") or [inp]
            out = [inp.get("file_path", "")]
            for e in edits[:6]:
                out.append("- " + clip(e.get("old_string", ""), 800).replace("\n", "\n- "))
                out.append("+ " + clip(e.get("new_string", ""), 800).replace("\n", "\n+ "))
            return clip("\n".join(out), 6000)
        if tool == "Write":
            return clip(f"{inp.get('file_path', '')}\n\n{inp.get('content', '')}", 4000)
        return clip(json.dumps(inp, ensure_ascii=False, indent=1), 4000)

    @staticmethod
    def _describe_rules(suggestions) -> str:
        out = []
        for s in suggestions:
            if not isinstance(s, dict):
                continue
            for r in s.get("rules") or []:
                if isinstance(r, dict):
                    out.append(r.get("toolName", "") + (f"({r['ruleContent']})" if r.get("ruleContent") else ""))
            if s.get("mode"):
                out.append(f"切到 {s['mode']} 模式")
            if s.get("directories"):
                out.append("目录 " + ", ".join(s["directories"]))
        return "；".join(out)

    # ---- commands from the hub ------------------------------------------
    def submit(self, text: str, atts: list[Attachment]):
        blocks = [{"type": "image", "source": {"type": "base64", "media_type": a.mime, "data": a.b64()}} for a in atts if a.image]
        body = (text or "") + files_note(atts)
        if body.strip():
            blocks.append({"type": "text", "text": body})
        if not blocks:
            raise ValueError("消息是空的")
        self.show_user(text, atts)
        self.proc.write({"type": "user", "message": {"role": "user", "content": blocks},
                         "parent_tool_use_id": None, "session_id": self.sid})
        if not self.busy:
            self.turn_started = time.time()
        self.busy = True
        self.has_turn = True
        self.mgr.error_clear(self.key)
        self.touch()

    def interrupt(self):
        if not self.busy:
            return
        self.interrupting = True
        self._control({"subtype": "interrupt"}, timeout=15)

    def set_model(self, model: str):
        self._control({"subtype": "set_model", "model": model})
        self.model = model
        self.touch()

    def set_mode(self, mode: str):
        self._control({"subtype": "set_permission_mode", "mode": self.PERM[mode]})
        self.mode = mode
        self.touch()

    def set_effort(self, effort: str):
        if self.busy:
            raise ValueError("Claude 正在运行，这一轮结束后再改推理强度")
        self.effort = effort
        self.proc.close()          # effort is a start-up flag: reopen the same session with it
        self._spawn()
        self.touch()

    def compact(self):
        self.submit("/compact", [])

    def close(self):
        if self.proc:
            self.proc.close()


# ------------------------------------------------------------------ Codex
class CodexDriver(Driver):
    agent = "codex"
    APPROVAL = {"readonly": "on-request", "ask": "untrusted", "auto": "on-request", "full": "never"}
    SANDBOX = {"readonly": "read-only", "ask": "workspace-write", "auto": "workspace-write", "full": "danger-full-access"}
    POLICY = {"readonly": {"type": "readOnly"}, "ask": {"type": "workspaceWrite"}, "auto": {"type": "workspaceWrite"},
              "full": {"type": "dangerFullAccess"}}

    def __init__(self, *a):
        super().__init__(*a)
        self.rpc: JsonRpc | None = None
        self.turn_id = ""
        self.items: dict[str, dict] = {}
        self.model_efforts: dict[str, list[str]] = {}
        self.interrupting = False

    def start(self, resume_sid: str | None = None):
        rpc = JsonRpc([self.mgr.bins["codex"], "app-server"], self.cwd, self.mgr.env, "codex",
                      self._notify, self._request, lambda c, e: self.exited(c, e, rpc.proc.closing, rpc.proc.pid))
        self.rpc = rpc
        self.pid = rpc.proc.pid
        self.attached()
        rpc.call("initialize", {"clientInfo": {"name": "agent-center", "title": "AI 中控台", "version": "1.0"}}, timeout=60)
        rpc.notify("initialized", {})
        params = {"cwd": self.cwd, "approvalPolicy": self.APPROVAL[self.mode], "sandbox": self.SANDBOX[self.mode]}
        if self.model:
            params["model"] = self.model
        if resume_sid:
            r = rpc.call("thread/resume", {"threadId": resume_sid, "excludeTurns": True, **params}, timeout=120)
        else:
            r = rpc.call("thread/start", params, timeout=120)
        self.sid = r["thread"]["id"]
        self.key = f"codex:{self.sid}"
        self.model = r.get("model") or self.model
        self.effort = self.effort or r.get("reasoningEffort") or ""
        self.path = r["thread"].get("path")
        try:
            self._load_models(rpc.call("model/list", {}, timeout=30))
        except RpcError:
            pass

    def _load_models(self, res):
        data = (res or {}).get("data") or []
        self.models = [{"id": m["id"], "label": m.get("displayName") or m["id"]} for m in data if not m.get("hidden")]
        self.model_efforts = {m["id"]: [e.get("reasoningEffort") for e in m.get("supportedReasoningEfforts") or []] for m in data}
        self.efforts = self.model_efforts.get(self.model) or ["low", "medium", "high", "xhigh"]
        self.mgr.codex_cache = {"models": self.models, "efforts": self.model_efforts}

    # ---- events ---------------------------------------------------------
    def _notify(self, method: str, p: dict):
        if p.get("threadId") and self.sid and p["threadId"] != self.sid:
            return
        if method == "turn/started":
            self.busy = True
            self.turn_id = (p.get("turn") or {}).get("id", "")
            self.turn_started = self.turn_started or time.time()
            self.touch()
        elif method == "turn/completed":
            turn = p.get("turn") or {}
            self.busy = False
            self.stream_end()
            st = turn.get("status")
            err = turn.get("error")
            if err:
                self.msg("error", clip(err.get("message") if isinstance(err, dict) else err, 2000))
            last = getattr(self, "_last_usage", {}) or {}
            label = {"interrupted": "已打断", "failed": "失败"}.get(st, "")
            self.interrupting = False
            old = self.usage()
            self.set_usage(turns=(old.get("turns") or 0) + 1)
            self.turn_summary(label, last.get("inputTokens"), (last.get("outputTokens") or 0) + (last.get("reasoningOutputTokens") or 0))
            self.turn_started = 0
            self._last_usage = {}
        elif method == "item/agentMessage/delta":
            self.stream_delta(p.get("delta", ""))
        elif method == "item/started":
            it = p.get("item") or {}
            if it.get("type") == "fileChange":
                self.items[it.get("id")] = it
        elif method == "item/completed":
            it = p.get("item") or {}
            if it.get("type") == "agentMessage":
                threading.Timer(0.6, self._settle).start()
        elif method == "thread/tokenUsage/updated":
            tu = p.get("tokenUsage") or {}
            tot, last = tu.get("total") or {}, tu.get("last") or {}
            acc = getattr(self, "_last_usage", {}) or {}
            self._last_usage = {k: (acc.get(k) or 0) + (last.get(k) or 0) for k in ("inputTokens", "outputTokens", "reasoningOutputTokens")}
            self.set_usage(input=tot.get("inputTokens"), cached=tot.get("cachedInputTokens"),
                           output=(tot.get("outputTokens") or 0) + (tot.get("reasoningOutputTokens") or 0),
                           context=last.get("inputTokens"), window=tu.get("modelContextWindow"), model=self.model)
            self.store.flush()
        elif method == "error":
            e = p.get("error") or p
            self.msg("error", clip(e.get("message") if isinstance(e, dict) else e, 2000))
        elif method == "serverRequest/resolved":
            self.drop_pending(str(p.get("requestId")))

    def _settle(self):
        self.mgr.watcher.poll_now()
        self.stream_end()

    def _request(self, rid, method: str, p: dict):
        pid = str(rid)
        approve_opts = [{"id": "accept", "label": "允许", "style": "primary"},
                        {"id": "acceptForSession", "label": "本会话都允许"},
                        {"id": "decline", "label": "拒绝", "style": "danger"},
                        {"id": "cancel", "label": "拒绝并停止本轮", "style": "danger"}]

        def decision(option, text, answers):
            self.rpc.reply(rid, {"decision": option})

        if method == "item/commandExecution/requestApproval":
            detail = f"$ {p.get('command') or ''}\n目录：{p.get('cwd') or self.cwd}"
            self.add_pending(pid, {"kind": "tool", "title": "执行命令", "detail": clip(detail, 4000),
                                   "reason": p.get("reason") or "", "options": approve_opts}, decision, "acceptForSession")
        elif method == "item/fileChange/requestApproval":
            it = self.items.get(p.get("itemId")) or {}
            diffs = [f"{c.get('kind', {}).get('type', '') if isinstance(c.get('kind'), dict) else c.get('kind', '')} {c.get('path', '')}\n{c.get('diff', '')}"
                     for c in it.get("changes") or []]
            self.add_pending(pid, {"kind": "tool", "title": "修改文件", "detail": clip("\n\n".join(diffs) or "（没有拿到改动内容）", 6000),
                                   "reason": p.get("reason") or "", "options": approve_opts}, decision, "acceptForSession")
        elif method in ("execCommandApproval", "applyPatchApproval"):
            legacy = {"accept": "approved", "acceptForSession": "approved_for_session", "decline": "denied", "cancel": "abort"}
            detail = " ".join(p.get("command") or []) if method == "execCommandApproval" else json.dumps(p.get("fileChanges") or {}, ensure_ascii=False)
            self.add_pending(pid, {"kind": "tool", "title": "执行命令" if method == "execCommandApproval" else "修改文件",
                                   "detail": clip(detail, 6000), "reason": p.get("reason") or "", "options": approve_opts},
                             lambda o, t, a: self.rpc.reply(rid, {"decision": legacy.get(o, "denied")}), "acceptForSession")
        elif method == "item/permissions/requestApproval":
            perms = p.get("permissions") or {}

            def grant(option, text, answers):
                if option in ("turn", "session"):
                    self.rpc.reply(rid, {"permissions": perms, "scope": option})
                else:
                    self.rpc.reply(rid, {"permissions": {}})
            self.add_pending(pid, {"kind": "tool", "title": "申请额外权限",
                                   "detail": clip(json.dumps(perms, ensure_ascii=False, indent=1), 3000),
                                   "reason": p.get("reason") or "",
                                   "options": [{"id": "turn", "label": "本轮允许", "style": "primary"},
                                               {"id": "session", "label": "本会话允许"},
                                               {"id": "deny", "label": "拒绝", "style": "danger"}]}, grant, "session")
        elif method == "item/tool/requestUserInput":
            qs = [{"id": q.get("id"), "header": q.get("header", ""), "question": q.get("question", ""), "multi": False,
                   "other": bool(q.get("isOther")),
                   "options": [{"label": o.get("label", ""), "desc": o.get("description", "")} for o in q.get("options") or []]}
                  for q in p.get("questions") or []]

            def answer(option, text, answers):
                ans = {k: {"answers": v if isinstance(v, list) else [v]} for k, v in (answers or {}).items()}
                self.rpc.reply(rid, {"answers": ans})
            self.add_pending(pid, {"kind": "question", "title": "Codex 在问你", "questions": qs, "options": []}, answer)
        elif method == "mcpServer/elicitation/request":
            self.rpc.reply(rid, {"action": "decline"})
            self.msg("system", "一个 MCP 服务请求填写表单，中控台已拒绝（暂不支持）")
        else:
            self.rpc.reply(rid, error=f"AI 中控台不支持 {method}")

    # ---- commands from the hub ------------------------------------------
    def _inputs(self, text: str, atts: list[Attachment]) -> list[dict]:
        items = [{"type": "localImage", "path": a.path} for a in atts if a.image]
        body = (text or "") + files_note(atts)
        if body.strip():
            items.append({"type": "text", "text": body, "text_elements": []})
        if not items:
            raise ValueError("消息是空的")
        return items

    def submit(self, text: str, atts: list[Attachment]):
        inputs = self._inputs(text, atts)
        self.show_user(text, atts)
        if self.busy and self.turn_id:
            self.rpc.call("turn/steer", {"threadId": self.sid, "expectedTurnId": self.turn_id, "input": inputs})
            self.msg("system", "已插话：Codex 会在当前这一轮里接着处理")
            return
        params = {"threadId": self.sid, "input": inputs, "approvalPolicy": self.APPROVAL[self.mode],
                  "sandboxPolicy": self.POLICY[self.mode]}
        if self.model:
            params["model"] = self.model
        if self.effort:
            params["effort"] = self.effort
        self.turn_started = time.time()
        r = self.rpc.call("turn/start", params)
        self.turn_id = ((r or {}).get("turn") or {}).get("id", "")
        self.busy = True
        self.mgr.error_clear(self.key)
        self.touch()

    def interrupt(self):
        if self.busy and self.turn_id:
            self.interrupting = True
            self.rpc.call("turn/interrupt", {"threadId": self.sid, "turnId": self.turn_id})

    def set_model(self, model: str):
        self.model = model
        self.efforts = self.model_efforts.get(model) or self.efforts
        self.touch()

    def set_effort(self, effort: str):
        self.effort = effort
        self.touch()

    def set_mode(self, mode: str):
        self.mode = mode
        self.touch()

    def compact(self):
        self.turn_started = time.time()
        self.rpc.call("thread/compact/start", {"threadId": self.sid})
        self.busy = True
        self.touch()

    def close(self):
        if self.rpc:
            self.rpc.proc.close()


# ------------------------------------------------------------------ Antigravity
class AgyDriver(Driver):
    agent = "agy"
    MODE = {"readonly": "plan", "ask": "default", "auto": "accept-edits", "full": "auto"}

    def __init__(self, *a):
        super().__init__(*a)
        self.rpc: JsonRpc | None = None
        self.buf_role = ""
        self.buf = ""
        self.replaying = False
        self.interrupting = False

    def start(self, resume_sid: str | None = None):
        rpc = JsonRpc([self.mgr.bins["agy"], "acp"], self.cwd, self.mgr.env, "agy",
                      self._notify, self._request, lambda c, e: self.exited(c, e, rpc.proc.closing, rpc.proc.pid))
        self.rpc = rpc
        self.pid = rpc.proc.pid
        self.attached()
        rpc.call("initialize", {"protocolVersion": 1,
                                "clientCapabilities": {"fs": {"readTextFile": False, "writeTextFile": False}, "terminal": False},
                                "clientInfo": {"name": "agent-center", "title": "AI 中控台", "version": "1.0"}}, timeout=60)
        if resume_sid:
            self.sid = resume_sid
            self.key = f"agy:{resume_sid}"
            with self.store.lock:
                s = self.store.get("agy", resume_sid)
                s.reset_messages()
                s.cwd = s.cwd or self.cwd
            self.replaying = True
            try:
                r = rpc.call("session/load", {"sessionId": resume_sid, "cwd": self.cwd, "mcpServers": []}, timeout=180)
            finally:
                self._flush()
                self.replaying = False
            with self.store.lock:
                s = self.store.sessions.get(self.key)
                if s:
                    s.deep = True
                    s.history_only = False
        else:
            r = rpc.call("session/new", {"cwd": self.cwd, "mcpServers": []}, timeout=120)
            self.sid = r["sessionId"]
            self.key = f"agy:{self.sid}"
        self._options(r or {})
        want_mode, want_model, want_effort = self.mode, self.model, self.effort
        if self.current_mode != self.MODE[want_mode]:
            self.set_mode(want_mode)
        if want_model and want_model != self.current_model:
            self.set_model(want_model)
        if want_effort and want_effort != self.current_effort:
            self.set_effort(want_effort)

    def _options(self, r: dict):
        self.current_mode = ((r.get("modes") or {}).get("currentModeId")) or ""
        self.current_model = ""
        self.current_effort = ""
        for opt in r.get("configOptions") or []:
            if opt.get("id") == "model":
                self.models = [{"id": o["value"], "label": o.get("name") or o["value"]} for o in opt.get("options") or []]
                self.current_model = opt.get("currentValue") or ""
            elif opt.get("id") == "thought_level":
                self.efforts = [o["value"] for o in opt.get("options") or []]
                self.current_effort = opt.get("currentValue") or ""
        self.model = self.model or self.current_model
        self.effort = self.effort or self.current_effort
        if self.models:
            self.mgr.agy_cache = {"models": self.models, "efforts": self.efforts}

    # ---- events ---------------------------------------------------------
    def _flush(self):
        text, role = self.buf, self.buf_role
        self.buf, self.buf_role = "", ""
        if text.strip() and role:
            self.msg(role, clip(text.strip()))
            if role == "assistant" and not self.replaying:
                self.stream_end()

    def _append(self, role: str, text: str):
        if self.buf_role != role:
            self._flush()
            self.buf_role = role
        self.buf += text

    def _notify(self, method: str, p: dict):
        if method != "session/update":
            return
        u = p.get("update") or {}
        k = u.get("sessionUpdate")
        content = u.get("content")
        if k == "user_message_chunk":
            if self.replaying:
                self._append("user", (content or {}).get("text", "") if isinstance(content, dict) else "")
        elif k == "agent_message_chunk":
            text = (content or {}).get("text", "") if isinstance(content, dict) else ""
            self._append("assistant", text)
            if not self.replaying:
                self.stream_delta(text)
        elif k == "tool_call":
            self._flush()
            name = u.get("name") or u.get("kind") or "tool"
            args = u.get("args") or u.get("rawInput")
            detail = (u.get("title") or "") + ("\n" + tool_summary(name, args) if args else "")
            self.msg("tool", clip(detail.strip() or name, TOOL_TEXT_LIMIT), name=name)
        elif k == "tool_call_update" and u.get("status") in ("completed", "failed"):
            out = []
            for c in u.get("content") or []:
                if not isinstance(c, dict):
                    continue
                if c.get("type") == "content":
                    out.append(((c.get("content") or {}).get("text")) or "")
                elif c.get("type") == "diff":
                    out.append(f"改动 {c.get('path', '')}")
            text = "\n".join(x for x in out if x)
            if text or u.get("status") == "failed":
                self.msg("result", clip(text or "失败", TOOL_TEXT_LIMIT), error=u.get("status") == "failed" or None)
        elif k == "plan":
            entries = [e.get("content", "") for e in u.get("entries") or [] if isinstance(e, dict)]
            if entries and not self.replaying:
                self.msg("system", "计划：\n" + "\n".join(f"· {e}" for e in entries))
        elif k == "available_commands_update":
            self.commands = [{"name": c.get("name"), "desc": c.get("description", ""), "hint": ""}
                             for c in u.get("availableCommands") or [] if isinstance(c, dict)]
            self.touch()
        elif k == "usage_update":
            self.set_usage(context=u.get("used"), window=u.get("size"))
            self.store.flush()
        elif k == "session_info_update" and u.get("title"):
            with self.store.lock:
                s = self.store.sessions.get(self.key)
                if s:
                    s.title = u["title"]
                    self.store.touch(s)
        elif k == "current_mode_update":
            rev = {v: k2 for k2, v in self.MODE.items()}
            self.current_mode = u.get("currentModeId") or self.current_mode
            self.mode = rev.get(self.current_mode, self.mode) if self.mode != "full" else "full"
            self.touch()

    def _request(self, rid, method: str, p: dict):
        if method != "session/request_permission":
            self.rpc.reply(rid, error=f"AI 中控台不支持 {method}")
            return
        tc = p.get("toolCall") or {}
        opts = p.get("options") or []
        args = tc.get("rawInput") or tc.get("args")
        detail = tool_summary(tc.get("name") or tc.get("kind") or "", args) if args else ""
        for c in tc.get("content") or []:
            if isinstance(c, dict) and c.get("type") == "diff":
                detail += f"\n改动 {c.get('path', '')}\n" + clip(c.get("newText", ""), 1500)

        def choose(option, text, answers):
            if option == "__cancel":
                self.rpc.reply(rid, {"outcome": {"outcome": "cancelled"}})
            else:
                self.rpc.reply(rid, {"outcome": {"outcome": "selected", "optionId": option}})
        style = {"allow_once": "primary", "reject_once": "danger", "reject_always": "danger"}
        public = {"kind": "tool", "title": tc.get("title") or tc.get("kind") or "需要确认", "detail": clip(detail, 4000),
                  "options": [{"id": o.get("optionId"), "label": o.get("name") or o.get("optionId"),
                               "style": style.get(o.get("kind"), "")} for o in opts]}
        auto = next((o.get("optionId") for o in opts if o.get("kind") == "allow_always"),
                    next((o.get("optionId") for o in opts if o.get("kind") == "allow_once"), None))
        self.add_pending(str(rid), public, choose, auto)

    # ---- commands from the hub ------------------------------------------
    def submit(self, text: str, atts: list[Attachment]):
        if self.busy:
            # ACP has no way to add to a running turn: stop it, then send.
            def later():
                self.interrupt()
                for _ in range(300):
                    if not self.busy:
                        break
                    time.sleep(0.1)
                self.submit(text, atts)
            threading.Thread(target=later, daemon=True).start()
            self.msg("system", "Antigravity 不能中途插话：先打断这一轮，再发送新消息")
            return
        blocks = [{"type": "image", "mimeType": a.mime, "data": a.b64()} for a in atts if a.image]
        blocks += [{"type": "resource_link", "uri": "file://" + a.path, "name": a.name, "mimeType": a.mime} for a in atts if not a.image]
        if text.strip():
            blocks.append({"type": "text", "text": text})
        if not blocks:
            raise ValueError("消息是空的")
        self._flush()
        self.show_user(text, atts)
        with self.store.lock:
            s = self._sess()
            if s:
                s.local_users.clear()      # Antigravity has no transcript file to match against
        self.busy = True
        self.turn_started = time.time()
        self.mgr.error_clear(self.key)
        self.touch()
        threading.Thread(target=self._prompt, args=(blocks,), daemon=True).start()

    def _prompt(self, blocks):
        status = ""
        r = {}
        try:
            r = self.rpc.call("session/prompt", {"sessionId": self.sid, "prompt": blocks}, timeout=None) or {}
            if r.get("stopReason") == "cancelled" or self.interrupting:
                status = "已打断"
            elif r.get("stopReason") not in (None, "end_turn"):
                status = {"max_tokens": "达到输出上限", "max_turn_requests": "达到步数上限", "refusal": "拒绝回答"}.get(r["stopReason"], r["stopReason"])
        except RpcError as e:
            status = "出错"
            self.msg("error", clip(str(e), 2000))
        self._flush()
        self.busy = False
        self.interrupting = False
        u = r.get("usage") or {}
        old = self.usage()
        inp = (u.get("inputTokens") or 0) + (u.get("cachedReadTokens") or 0)
        out = (u.get("outputTokens") or 0) + (u.get("thoughtTokens") or 0)
        self.set_usage(input=(old.get("input") or 0) + inp, output=(old.get("output") or 0) + out,
                       cached=(old.get("cached") or 0) + (u.get("cachedReadTokens") or 0),
                       turns=(old.get("turns") or 0) + 1, model=self.model)
        self.turn_summary(status, inp, out)

    def interrupt(self):
        if not self.busy:
            return
        self.interrupting = True
        for pid in list(self.pending):
            try:
                self.respond(pid, "__cancel")
            except ValueError:
                pass
        self.rpc.notify("session/cancel", {"sessionId": self.sid})

    def set_model(self, model: str):
        self.rpc.call("session/set_config_option", {"sessionId": self.sid, "configId": "model", "value": model})
        self.model = self.current_model = model
        self.touch()

    def set_effort(self, effort: str):
        self.rpc.call("session/set_config_option", {"sessionId": self.sid, "configId": "thought_level", "value": effort})
        self.effort = self.current_effort = effort
        self.touch()

    def set_mode(self, mode: str):
        self.rpc.call("session/set_mode", {"sessionId": self.sid, "modeId": self.MODE[mode]})
        self.mode = mode
        self.current_mode = self.MODE[mode]
        self.touch()

    def compact(self):
        self.submit("/compact", [])

    def close(self):
        if self.rpc:
            self.rpc.proc.close()


DRIVERS = {"claude": ClaudeDriver, "codex": CodexDriver, "agy": AgyDriver}


# ------------------------------------------------------------------ manager
class Drivers:
    def __init__(self, store: Store, watcher, config: dict, data_dir: str):
        self.store = store
        self.watcher = watcher
        self.config = config
        self.bins = find_bins(config)
        self.env = child_env(config)
        self.upload_dir = os.path.join(data_dir, "uploads")
        os.makedirs(self.upload_dir, exist_ok=True)
        self.uploads: dict[str, Attachment] = {}
        self.codex_cache: dict = {}
        self.agy_cache: dict = {}
        self._open_lock = threading.Lock()
        self._agy_index: JsonRpc | None = None
        threading.Thread(target=self._reaper, daemon=True, name="driver-reaper").start()
        if self.bins.get("agy"):
            threading.Thread(target=self._agy_history, daemon=True, name="agy-history").start()

    # ---- info -----------------------------------------------------------
    def available(self) -> dict:
        return {a: {"label": AGENTS[a], "bin": self.bins.get(a), "ok": bool(self.bins.get(a))} for a in AGENTS}

    def claude_models(self) -> list[dict]:
        models = [{"id": "opus", "label": "Opus（最新）"}, {"id": "sonnet", "label": "Sonnet（最新）"},
                  {"id": "haiku", "label": "Haiku（最新）"}, {"id": "fable", "label": "Fable（最新）"}]
        try:
            with open(home(".claude", "settings.json"), encoding="utf-8") as f:
                ids = list((json.load(f).get("modelSettings") or {}).keys())
        except (OSError, ValueError):
            ids = []
        models += [{"id": i, "label": i} for i in ids]
        return models

    def options(self, agent: str) -> dict:
        if agent == "claude":
            return {"models": self.claude_models(), "efforts": ClaudeDriver.EFFORTS}
        if agent == "codex":
            if not self.codex_cache and self.bins.get("codex"):
                self._fetch_codex_models()
            c = self.codex_cache or {}
            effs = sorted({e for v in (c.get("efforts") or {}).values() for e in v if e},
                          key=lambda e: ["minimal", "low", "medium", "high", "xhigh", "max", "ultra"].index(e)
                          if e in ["minimal", "low", "medium", "high", "xhigh", "max", "ultra"] else 99)
            return {"models": c.get("models") or [], "efforts": effs or ["low", "medium", "high", "xhigh"],
                    "perModel": c.get("efforts") or {}}
        if agent == "agy":
            c = self.agy_cache or {}
            return {"models": c.get("models") or [{"id": "gemini-4-hydrogen", "label": "Gemini 4 Hydrogen"}],
                    "efforts": c.get("efforts") or ["low", "medium", "high", "xhigh"]}
        raise ValueError(agent)

    def _fetch_codex_models(self):
        rpc = None
        try:
            rpc = JsonRpc([self.bins["codex"], "app-server"], home(), self.env, "codex-models",
                          lambda m, p: None, lambda rid, m, p: None, lambda c, e: None)
            rpc.call("initialize", {"clientInfo": {"name": "agent-center", "version": "1.0"}}, timeout=30)
            rpc.notify("initialized", {})
            res = rpc.call("model/list", {}, timeout=30) or {}
            data = res.get("data") or []
            self.codex_cache = {"models": [{"id": m["id"], "label": m.get("displayName") or m["id"]} for m in data if not m.get("hidden")],
                                "efforts": {m["id"]: [e.get("reasoningEffort") for e in m.get("supportedReasoningEfforts") or []] for m in data}}
        except (RpcError, OSError) as e:
            print(f"[drivers] codex model list: {e}")
        finally:
            if rpc:
                rpc.proc.close(grace=1)

    # ---- drivers ----------------------------------------------------------
    def _driver(self, key: str) -> Driver | None:
        s = self.store.sessions.get(key)
        d = s.driver if s else None
        return d if d is not None and d.alive else None

    def _attach(self, d: Driver):
        with self.store.lock:
            s = self.store.get(d.agent, d.sid)
            s.driver = d
            s.cwd = s.cwd or d.cwd
            s.surface = s.surface or "hub"
            s.updated = max(s.updated, now_ms())
            s.error = ""
            self.store.touch(s)
        self.store.flush()

    def error_clear(self, key: str):
        with self.store.lock:
            s = self.store.sessions.get(key)
            if s and s.error:
                s.error = ""
                self.store.touch(s)

    def open(self, agent: str, cwd: str, mode: str, model: str, effort: str, resume: str | None = None) -> Driver:
        if agent not in DRIVERS:
            raise ValueError(f"未知的 Agent：{agent}")
        if not self.bins.get(agent):
            raise ValueError(f"没找到 {AGENTS[agent]} 的命令行程序")
        if mode not in MODES:
            raise ValueError(f"未知的权限模式：{mode}")
        cwd = os.path.expanduser(cwd or "~")
        if not os.path.isdir(cwd):
            raise ValueError(f"工作目录不存在：{cwd}")
        d = DRIVERS[agent](self, cwd, mode, model, effort)
        if agent == "agy" and resume:
            # the replayed history needs the session to point at this driver already
            with self.store.lock:
                s = self.store.get("agy", resume)
                s.driver = d
        try:
            d.start(resume)
        except Exception as e:
            d.close()
            raise ValueError(f"{AGENTS[agent]} 启动失败：{e}") from e
        self._attach(d)
        return d

    def ensure(self, key: str, mode: str, model: str, effort: str) -> Driver:
        """The session's driver, opening one that resumes it if needed."""
        with self._open_lock:
            d = self._driver(key)
            if d:
                return d
            with self.store.lock:
                s = self.store.sessions.get(key)
                if not s:
                    raise ValueError("会话不存在")
                agent, sid, cwd = s.agent, s.id, s.cwd
                if s.reg and s.reg.get("status") in ("busy", "waiting"):
                    raise ValueError("这个会话正在 IDE 里运行，等它停下来再发")
                if agent == "codex" and s.turn_open and time.time() - s.mtime < 120:
                    raise ValueError("这个 Codex 会话正在别处运行，等它停下来再发")
            return self.open(agent, cwd, mode, model, effort, resume=sid)

    def open_history(self, key: str):
        """Antigravity keeps no readable transcript: replay one through ACP when it is opened."""
        with self.store.lock:
            s = self.store.sessions.get(key)
            if not s or s.agent != "agy" or s.deep or (s.driver is not None and s.driver.alive):
                return
            cwd, sid = s.cwd, s.id
        with self._open_lock:
            if self._driver(key):
                return
            try:
                self.open("agy", cwd if os.path.isdir(cwd or "") else home(), DEFAULT_MODE, "", "", resume=sid)
            except ValueError as e:
                with self.store.lock:
                    s = self.store.sessions.get(key)
                    if s:
                        s.error = str(e)
                        s.deep = True

    # ---- requests from the browser ----------------------------------------
    def attachments(self, ids) -> list[Attachment]:
        out = []
        for i in ids or []:
            a = self.uploads.get(i)
            if not a:
                raise ValueError("附件已失效，请重新添加")
            out.append(a)
        return out

    def new_task(self, agent: str, cwd: str, prompt: str, att_ids, mode: str, model: str, effort: str) -> str:
        atts = self.attachments(att_ids)
        if not prompt.strip() and not atts:
            raise ValueError("任务内容为空")
        d = self.open(agent, cwd, mode, model, effort)
        d.submit(prompt, atts)
        return d.key

    def send(self, key: str, prompt: str, att_ids, mode: str, model: str, effort: str) -> dict:
        atts = self.attachments(att_ids)
        text = (prompt or "").strip()
        if text.startswith("/") and not atts:
            done = self._slash(key, text, mode, model, effort)
            if done is not None:
                return done
        if not text and not atts:
            raise ValueError("消息是空的")
        d = self.ensure(key, mode, model, effort)
        self.apply(d, model, effort, mode)
        d.submit(prompt, atts)
        return {"key": d.key}

    def apply(self, d: Driver, model: str | None, effort: str | None, mode: str | None):
        if mode and mode != d.mode:
            if mode not in MODES:
                raise ValueError(f"未知的权限模式：{mode}")
            d.set_mode(mode)
        if model and model != d.model:
            d.set_model(model)
        if effort and effort != d.effort:
            d.set_effort(effort)

    def _slash(self, key: str, text: str, mode, model, effort) -> dict | None:
        name, _, arg = text[1:].partition(" ")
        name, arg = name.strip().lower(), arg.strip()
        with self.store.lock:
            s = self.store.sessions.get(key)
            if not s:
                raise ValueError("会话不存在")
            agent, cwd = s.agent, s.cwd
        if name == "stop":
            self.interrupt(key)
            return {"key": key}
        if name == "usage":
            u = dict(s.usage)
            parts = [f"模型 {u['model']}" if u.get("model") else "",
                     f"上下文 {fmt_tokens(u.get('context'))}" + (f" / {fmt_tokens(u['window'])}" if u.get("window") else "") if u.get("context") else "",
                     f"累计输入 {fmt_tokens(u.get('input'))}" if u.get("input") else "",
                     f"累计输出 {fmt_tokens(u.get('output'))}" if u.get("output") else "",
                     f"费用 ${u['cost']:.4f}" if u.get("cost") else ""]
            with self.store.lock:
                self.store.add_msg(s, "meta", " · ".join(p for p in parts if p) or "还没有用量数据")
            self.store.flush()
            return {"key": key}
        if name == "clear":
            d = self.open(agent, cwd, mode or DEFAULT_MODE, model, effort)
            return {"key": d.key, "redirect": True}
        if name in ("model", "effort", "mode"):
            if not arg:
                raise ValueError(f"用法：/{name} <值>")
            d = self.ensure(key, mode, model, effort)
            if name == "mode":
                m = MODE_ALIASES.get(arg.lower())
                if not m:
                    raise ValueError("模式只能是 readonly / ask / auto / full")
                self.apply(d, None, None, m)
            else:
                self.apply(d, arg if name == "model" else None, arg if name == "effort" else None, None)
            d.msg("system", f"已切换{ {'model': '模型', 'effort': '推理强度', 'mode': '权限模式'}[name] }：{arg}")
            return {"key": key}
        if name == "compact":
            d = self.ensure(key, mode, model, effort)
            d.compact()
            return {"key": key}
        if agent == "codex":
            raise ValueError(f"Codex 不支持 /{name}；可用：/model /effort /mode /compact /clear /stop /usage")
        return None        # Claude and Antigravity run their own slash commands

    def interrupt(self, key: str):
        d = self._driver(key)
        if not d:
            raise ValueError("这个会话不是由中控台运行的，无法打断")
        d.interrupt()

    def respond(self, key: str, pid: str, option: str, text: str, answers: dict | None):
        d = self._driver(key)
        if not d:
            raise ValueError("会话已不在运行")
        d.respond(pid, option, text, answers)

    def settings(self, key: str, model, effort, mode):
        d = self._driver(key)
        if not d:
            return False         # applied when the next message opens the session
        self.apply(d, model, effort, mode)
        return True

    def close(self, key: str):
        d = self._driver(key)
        if d:
            d.close()

    def upload(self, name: str, mime: str, data_b64: str) -> dict:
        try:
            raw = base64.b64decode(data_b64, validate=True)
        except ValueError as e:
            raise ValueError("附件数据损坏") from e
        if len(raw) > MAX_UPLOAD:
            raise ValueError("附件太大（上限 25 MB）")
        safe = re.sub(r"[^\w.\-一-鿿]+", "_", os.path.basename(name or "file"))[:80] or "file"
        mime = mime or mimetypes.guess_type(safe)[0] or "application/octet-stream"
        a = Attachment("", safe, mime)
        a.path = os.path.join(self.upload_dir, f"{a.id}-{safe}")
        with open(a.path, "wb") as f:
            f.write(raw)
        self.uploads[a.id] = a
        return a.info()

    def shutdown(self):
        with self.store.lock:
            drivers = [s.driver for s in self.store.sessions.values() if s.driver is not None and s.driver.alive]
        threads = [threading.Thread(target=d.close, daemon=True) for d in drivers]
        for t in threads:
            t.start()
        for t in threads:
            t.join(timeout=6)
        if self._agy_index:
            self._agy_index.proc.close(grace=1)

    # ---- background ---------------------------------------------------------
    def _reaper(self):
        while True:
            time.sleep(30)
            with self.store.lock:
                drivers = [s.driver for s in self.store.sessions.values() if s.driver is not None and s.driver.alive]
            for d in drivers:
                if not d.busy and not d.pending and time.time() - d.last_active > IDLE_CLOSE:
                    try:
                        d.close()
                    except Exception as e:
                        print(f"[drivers] close {d.key}: {e!r}")

    def _agy_history(self):
        """List Antigravity conversations every 30 s through one idle ACP connection."""
        while True:
            try:
                if self._agy_index is None or not self._agy_index.proc.alive():
                    rpc = JsonRpc([self.bins["agy"], "acp"], home(), self.env, "agy-index",
                                  lambda m, p: None, lambda rid, m, p: rpc.reply(rid, error="unsupported"), lambda c, e: None)
                    rpc.call("initialize", {"protocolVersion": 1, "clientCapabilities": {},
                                            "clientInfo": {"name": "agent-center", "version": "1.0"}}, timeout=60)
                    self._agy_index = rpc
                cursor, rows = None, []
                for _ in range(20):
                    res = self._agy_index.call("session/list", {"cursor": cursor} if cursor else {}, timeout=60) or {}
                    rows += res.get("sessions") or []
                    cursor = res.get("nextCursor")
                    if not cursor:
                        break
                with self.store.lock:
                    for r in rows:
                        sid = r.get("sessionId")
                        if not sid:
                            continue
                        s = self.store.get("agy", sid)
                        ts = parse_ts(r.get("updatedAt"))
                        changed = (s.title != (r.get("title") or s.title)) or ts > s.updated or not s.cwd
                        s.title = r.get("title") or s.title
                        s.cwd = s.cwd or r.get("cwd") or ""
                        s.updated = max(s.updated, ts)
                        if s.surface == "":
                            s.surface = "agy"
                        if not s.deep and s.driver is None:
                            s.history_only = True
                        if changed:
                            self.store.touch(s)
                self.store.flush()
            except (RpcError, OSError) as e:
                print(f"[drivers] agy history: {e}")
                if self._agy_index:
                    self._agy_index.proc.close(grace=1)
                self._agy_index = None
            time.sleep(30)
