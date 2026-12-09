"""Newline-delimited JSON over a child process's stdio (JSON-RPC 2.0 or Claude's stream-json)."""
from __future__ import annotations

import json
import os
import subprocess
import threading
from typing import Callable


class RpcError(Exception):
    pass


class Proc:
    """A child process that speaks one JSON object per line on stdin/stdout."""

    def __init__(self, cmd: list[str], cwd: str, env: dict, on_line: Callable[[dict], None],
                 on_exit: Callable[[int, list[str]], None], name: str):
        self.name = name
        self.on_line = on_line
        self.on_exit = on_exit
        self.stderr: list[str] = []
        self._wlock = threading.Lock()
        self.closing = False
        # Its own process group (POSIX) / console group (Windows), so close() can end its children too.
        group = ({"creationflags": subprocess.CREATE_NEW_PROCESS_GROUP | subprocess.CREATE_NO_WINDOW}
                 if os.name == "nt" else {"start_new_session": True})
        self.p = subprocess.Popen(cmd, cwd=cwd, env=env, **group,
                                  stdin=subprocess.PIPE, stdout=subprocess.PIPE, stderr=subprocess.PIPE)
        threading.Thread(target=self._read_err, daemon=True, name=f"{name}-err").start()
        threading.Thread(target=self._read_out, daemon=True, name=f"{name}-out").start()

    @property
    def pid(self) -> int:
        return self.p.pid

    def alive(self) -> bool:
        return self.p.poll() is None

    def _debug(self, direction: str, raw):
        path = os.environ.get("CENTER_DEBUG")
        if path:
            with open(path, "a", encoding="utf-8") as f:
                f.write(f"{self.name}[{self.p.pid}] {direction} {raw if isinstance(raw, str) else raw.decode('utf-8', 'replace')}".rstrip()[:3000] + "\n")

    def write(self, obj: dict):
        data = (json.dumps(obj, ensure_ascii=False) + "\n").encode("utf-8")
        self._debug(">>", data)
        with self._wlock:
            if self.p.poll() is not None:
                raise RpcError(f"{self.name} 进程已退出")
            try:
                self.p.stdin.write(data)
                self.p.stdin.flush()
            except (BrokenPipeError, OSError) as e:
                raise RpcError(f"{self.name} 写入失败：{e}") from e

    def _read_err(self):
        for raw in self.p.stderr:
            line = raw.decode("utf-8", "replace").rstrip()
            if line:
                self.stderr.append(line)
                del self.stderr[:-60]

    def _read_out(self):
        for raw in self.p.stdout:
            self._debug("<<", raw)
            try:
                obj = json.loads(raw)
            except ValueError:
                continue
            if isinstance(obj, dict):
                try:
                    self.on_line(obj)
                except Exception as e:  # a bad event must not kill the reader
                    print(f"[{self.name}] handler error: {e!r}")
        code = self.p.wait()
        self.on_exit(code, list(self.stderr))

    def close(self, grace: float = 3.0):
        self.closing = True
        try:
            self.p.stdin.close()
        except OSError:
            pass
        try:
            self.p.wait(timeout=grace)
        except subprocess.TimeoutExpired:
            import signal
            if os.name == "nt":
                subprocess.run(["taskkill", "/T", "/F", "/PID", str(self.p.pid)], capture_output=True)
                return
            try:
                os.killpg(self.p.pid, signal.SIGTERM)
                self.p.wait(timeout=3)
            except (ProcessLookupError, subprocess.TimeoutExpired):
                try:
                    os.killpg(self.p.pid, signal.SIGKILL)
                except ProcessLookupError:
                    pass


class JsonRpc:
    """JSON-RPC 2.0 client over Proc. Server requests and notifications go to callbacks."""

    def __init__(self, cmd, cwd, env, name: str,
                 on_notify: Callable[[str, dict], None],
                 on_request: Callable[[object, str, dict], None],
                 on_exit: Callable[[int, list[str]], None]):
        self._next = 0
        self._lock = threading.Lock()
        self._waiters: dict[int, list] = {}
        self.on_notify = on_notify
        self.on_request = on_request
        self._on_exit = on_exit
        self.proc = Proc(cmd, cwd, env, self._line, self._exit, name)

    def _line(self, m: dict):
        if "method" in m:
            if "id" in m:
                self.on_request(m["id"], m["method"], m.get("params") or {})
            else:
                self.on_notify(m["method"], m.get("params") or {})
            return
        if "id" in m:
            with self._lock:
                w = self._waiters.pop(m["id"], None)
            if w:
                w[1] = m
                w[0].set()

    def _exit(self, code, stderr):
        with self._lock:
            waiters, self._waiters = self._waiters, {}
        for w in waiters.values():
            w[1] = {"error": {"message": "进程已退出：" + ("\n".join(stderr[-5:]) or f"退出码 {code}")}}
            w[0].set()
        self._on_exit(code, stderr)

    def call(self, method: str, params: dict, timeout: float | None = 60):
        with self._lock:
            self._next += 1
            rid = self._next
            w = [threading.Event(), None]
            self._waiters[rid] = w
        self.proc.write({"jsonrpc": "2.0", "id": rid, "method": method, "params": params})
        if not w[0].wait(timeout):
            with self._lock:
                self._waiters.pop(rid, None)
            raise RpcError(f"{method} 超时")
        m = w[1]
        if "error" in m:
            err = m["error"]
            raise RpcError(err.get("message") if isinstance(err, dict) else str(err))
        return m.get("result")

    def notify(self, method: str, params: dict):
        self.proc.write({"jsonrpc": "2.0", "method": method, "params": params})

    def reply(self, rid, result=None, error: str | None = None):
        msg = {"jsonrpc": "2.0", "id": rid}
        if error is not None:
            msg["error"] = {"code": -32601, "message": error}
        else:
            msg["result"] = result if result is not None else {}
        self.proc.write(msg)
