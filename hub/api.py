"""The hub's operations, shared by the local HTTP server and the uplink to a gateway.

Every operation is `Api.call(method, params)` and returns a JSON-able dict or raises ValueError
with a message for the user. Calls that arrive from a gateway pass `remote=True` and are held to
the node's own policy (allowed directories, highest permission mode): the gateway cannot override it.
"""
from __future__ import annotations

import os
import platform
import socket

from .drivers import HUB_COMMANDS, MODE_ALIASES, MODES, Drivers
from .model import Store
from .sources import Watcher

MODE_RANK = {m: i for i, m in enumerate(MODES)}     # readonly < ask < auto < full


class Api:
    def __init__(self, store: Store, watcher: Watcher, drivers: Drivers, config: dict):
        self.store, self.watcher, self.drivers = store, watcher, drivers
        up = config.get("uplink") or {}
        self.label = up.get("label") or socket.gethostname()
        dirs = up.get("allow_dirs") or ["~"]
        self.allow_dirs = [os.path.realpath(os.path.expanduser(d)) for d in dirs]
        self.max_mode = up.get("max_mode") or "auto"
        if self.max_mode not in MODES:
            raise SystemExit(f"uplink.max_mode 只能是 {'/'.join(MODES)}")

    # ---- node description ----------------------------------------------
    def node_info(self, remote: bool = False) -> dict:
        with self.store.lock:
            cwds: list[str] = []
            for s in sorted(self.store.sessions.values(), key=lambda s: -s.updated):
                if s.cwd and s.cwd not in cwds and os.path.isdir(s.cwd) and (not remote or self._dir_ok(s.cwd)):
                    cwds.append(s.cwd)
                if len(cwds) >= 20:
                    break
        info = {"label": self.label, "os": platform.system().lower(), "agents": self.drivers.available(),
                "cwds": cwds, "home": os.path.expanduser("~")}
        if remote:
            info.update(allowDirs=self.allow_dirs, maxMode=self.max_mode)
        return info

    # ---- policy for calls from a gateway ---------------------------------
    def _dir_ok(self, path: str) -> bool:
        real = os.path.realpath(os.path.expanduser(path or "~"))
        return any(real == d or real.startswith(d.rstrip(os.sep) + os.sep) for d in self.allow_dirs)

    def _check_dir(self, path: str):
        if not self._dir_ok(path):
            raise ValueError(f"这台电脑没有允许远程在这个目录工作：{path or '~'}（见 data/config.json 的 uplink.allow_dirs）")

    def _check_mode(self, mode: str | None):
        if mode and MODE_RANK.get(mode, 99) > MODE_RANK[self.max_mode]:
            raise ValueError(f"这台电脑只允许远程用到「{self.max_mode}」权限模式（见 uplink.max_mode）")

    def _check_session(self, key: str):
        with self.store.lock:
            s = self.store.sessions.get(key)
            cwd = s.cwd if s else ""
        if s is None:
            raise ValueError("会话不存在")
        self._check_dir(cwd)

    # ---- operations -------------------------------------------------------
    def call(self, method: str, p: dict, remote: bool = False) -> dict:
        d = self.drivers
        opt = lambda k: (p.get(k) or "").strip() or None  # noqa: E731
        if method == "sessions":
            return {"sessions": self.store.snapshot()}
        if method == "config":
            node = dict(self.node_info(remote), id="", online=True)
            return {"nodes": [node], "hubCommands": HUB_COMMANDS, "modes": list(MODES)}
        if method == "session":
            key = p.get("key", "")
            if key.startswith("agy:"):
                d.open_history(key)     # replays the conversation; may take a few seconds
            with self.store.lock:
                sess = self.store.sessions.get(key)
                if not sess:
                    raise ValueError("会话不存在")
                self.watcher.deep_load(sess)
                return {"session": sess.summary(), "messages": list(sess.messages), "stream": sess.stream}
        if method == "options":
            return d.options(p.get("agent", ""))
        if method == "task":
            agents = [a for a in (p.get("agents") or [p.get("agent")]) if a]
            mode = p.get("mode") or "ask"
            if remote:
                self._check_dir(p.get("cwd", ""))
                self._check_mode(mode)
            keys, errors = [], []
            single = len(agents) == 1
            for agent in agents:
                try:
                    keys.append(d.new_task(agent, p.get("cwd", ""), p.get("prompt", ""), p.get("attachments"), mode,
                                           opt("model") if single else None, opt("effort") if single else None))
                except ValueError as e:
                    errors.append(f"{agent}: {e}")
            if not keys:
                raise ValueError("；".join(errors) or "没有选择 Agent")
            return {"keys": keys, "errors": errors}
        if method == "upload":
            return d.upload(p.get("name", ""), p.get("mime", ""), p.get("data", ""))

        key = p.get("key", "")
        if remote:
            self._check_session(key)
            self._check_mode(p.get("mode"))
            text = (p.get("prompt") or "").strip()
            if method == "send" and text.lower().startswith("/mode"):
                self._check_mode(MODE_ALIASES.get(text[5:].strip().lower(), ""))
        if method == "send":
            return d.send(key, p.get("prompt", ""), p.get("attachments"), p.get("mode") or "ask", opt("model"), opt("effort"))
        if method == "interrupt":
            d.interrupt(key)
            return {"ok": True}
        if method == "respond":
            d.respond(key, str(p.get("id", "")), p.get("option", ""), p.get("text", ""), p.get("answers"))
            return {"ok": True}
        if method == "settings":
            return {"ok": True, "live": d.settings(key, opt("model"), opt("effort"), opt("mode"))}
        if method == "close":
            d.close(key)
            return {"ok": True}
        raise LookupError(method)
