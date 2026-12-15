"""The hub's operations, shared by the local HTTP server and the uplink to a gateway.

Every operation is `Api.call(method, params)` and returns a JSON-able dict or raises ValueError
with a message for the user. Calls that arrive from a gateway pass `remote=True` and are held to
the node's own policy (allowed directories, highest permission mode): the gateway cannot override it.
"""
from __future__ import annotations

import base64
import mimetypes
import os
import platform
import re
import socket

from . import __version__
from .drivers import DEFAULT_MODE, HUB_COMMANDS, MODE_ALIASES, MODES, Drivers
from .filexfer import Transfers
from .model import Store
from .sources import Watcher

MODE_RANK = {m: i for i, m in enumerate(MODES)}     # readonly < ask < auto < full
MAX_READ = 25 * 1024 * 1024
MAX_DOC = 2 * 1024 * 1024          # documents shown in the page (markdown viewer)


def doc_text(r: dict) -> dict:
    """A read_file result as text for the document viewer: UTF-8 (or GB18030, common on Chinese Windows)."""
    if r.get("size", 0) > MAX_DOC:
        raise ValueError(f"文档太大（{r['size'] / 1048576:.1f} MB，网页里最多看 2 MB）：{r.get('path', '')}")
    data = base64.b64decode(r.get("data") or "")
    if b"\0" in data[:8192]:
        raise ValueError(f"这不是文本文件：{r.get('path', '')}")
    for enc in ("utf-8-sig", "gb18030"):
        try:
            text = data.decode(enc)
            break
        except UnicodeDecodeError:
            continue
    else:
        text = data.decode("utf-8", errors="replace")
    return {"name": r.get("name", ""), "path": r.get("path", ""), "size": r.get("size", len(data)), "text": text}
# Never sent off the computer, even from an allowed directory.
SECRET_PARTS = re.compile(r"^(\.ssh|\.gnupg|\.aws|\.kube|\.docker|\.password-store|\.env(\..*)?|id_(rsa|dsa|ecdsa|ed25519)(\.pub)?|"
                          r".*\.(pem|key|p12|pfx|keystore|kdbx)|credentials.*|secrets?(\..*)?|\.netrc|\.npmrc|\.pypirc|config\.json)$", re.I)


class Api:
    def __init__(self, store: Store, watcher: Watcher, drivers: Drivers, config: dict):
        self.store, self.watcher, self.drivers = store, watcher, drivers
        up = config.get("uplink") or {}
        self.label = up.get("label") or socket.gethostname()
        dirs = up.get("allow_dirs") or ["~"]
        self.allow_dirs = [os.path.realpath(os.path.expanduser(d)) for d in dirs]
        self.max_mode = up.get("max_mode") or "full"
        if self.max_mode not in MODES:
            raise SystemExit(f"uplink.max_mode 只能是 {'/'.join(MODES)}")
        self.xfer = Transfers(self, os.path.dirname(drivers.upload_dir))     # direct file transfer (IPv6)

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
            info.update(allowDirs=self.allow_dirs, maxMode=self.max_mode, version=__version__, xfer=self.xfer.info())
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

    def _read_file(self, path: str, limit: int = MAX_READ, remote: bool = True) -> dict:
        """A file for the gateway to pass on (e.g. to your WeChat): allowed directories only, no secrets.
        remote=False (this computer's own page): any directory, still no secrets."""
        full = os.path.expanduser((path or "").strip())
        if not os.path.isabs(full):
            raise ValueError(f"要写完整路径：{path}")
        real = os.path.realpath(full)
        if remote:
            self._check_dir(real)
            rel = os.path.relpath(real, next(d for d in self.allow_dirs if real == d or real.startswith(d.rstrip(os.sep) + os.sep)))
        else:
            rel = real
        if any(SECRET_PARTS.match(part) for part in re.split(r"[\\/]", rel)):
            raise ValueError(f"这个文件看起来是密钥或配置，不允许远程取走：{path}")
        if not os.path.isfile(real):
            raise ValueError(f"文件不存在：{path}")
        size = os.path.getsize(real)
        if size > limit:
            raise ValueError(f"文件太大（{size / 1048576:.1f} MB，上限 {limit // 1048576} MB）：{path}")
        with open(real, "rb") as f:
            data = f.read()
        return {"name": os.path.basename(real), "size": size, "path": real,
                "mime": mimetypes.guess_type(real)[0] or "application/octet-stream", "data": base64.b64encode(data).decode()}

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
            mode = p.get("mode") or DEFAULT_MODE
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
        if method == "read_file":
            return self._read_file(p.get("path", ""), MAX_READ, remote)
        if method == "doc":
            return doc_text(self._read_file(p.get("path", ""), MAX_DOC, remote))
        if method.startswith("xfer_"):
            if not remote:
                raise ValueError("文件直传只能经网关发起")
            x = self.xfer
            if method == "xfer_info":
                return x.info()
            if method == "xfer_stat":
                return x.stat(p.get("path", ""))
            if method == "xfer_cert":
                return x.install_cert(str(p.get("pem", "")))
            if method == "xfer_listen":
                return x.listen(p)
            if method == "xfer_connect":
                return x.connect(p, p.get("peer") or {})
            if method == "xfer_cancel":
                return x.cancel(str(p.get("xid", "")))

        key = p.get("key", "")
        if remote:
            self._check_session(key)
            self._check_mode(p.get("mode"))
            text = (p.get("prompt") or "").strip()
            if method == "send" and text.lower().startswith("/mode"):
                self._check_mode(MODE_ALIASES.get(text[5:].strip().lower(), ""))
        if method == "send":
            return d.send(key, p.get("prompt", ""), p.get("attachments"), p.get("mode") or DEFAULT_MODE, opt("model"), opt("effort"))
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
