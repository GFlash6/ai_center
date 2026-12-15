"""Direct file transfer between two nodes over IPv6. The gateway only does the signalling.

How one attempt goes (the gateway's hub/xferhub.py drives it):
  1. One node is asked to listen (`listen`): it finds its stable public IPv6 address right now (never a
     cached one), binds a random high port on it, and answers with address, port, a one-time token and the
     SHA256 fingerprint of its TLS certificate. The listener accepts exactly one authorised peer and closes
     as soon as that peer is in, or after LISTEN_TTL seconds.
  2. The other node is asked to connect (`connect`): TCP + TLS within CONNECT_TIMEOUT, checks the
     certificate fingerprint the gateway passed on, sends the token.
  3. Then the roles take over, whichever side connected: the receiver says from which offset it needs data
     (its verified, fsynced part on disk), the sender streams CHUNK-sized pieces, each with its SHA256,
     and at the end the SHA256 of the whole file. The receiver keeps its own running SHA256; the transfer
     only counts as done when both whole-file hashes are equal. Then the part file gets its final name.

The receiver keeps "<name>.acpart" plus "<name>.acpart.json" (source identity and verified offset) next to
the final file, so a later attempt, or a new transfer of the same unchanged source, continues from there.
Progress and results go out as "xfer" events on the node's normal event stream.
"""
from __future__ import annotations

import hashlib
import json
import os
import re
import secrets
import shutil
import socket
import ssl
import subprocess
import sys
import threading
import time

CHUNK = 8 * 1024 * 1024          # unit of verification and of the saved resume offset
SLICE = 1024 * 1024              # unit of one sendall, so a slow link does not look like a stall
SYNC_EVERY = 8                   # chunks between fsync + saving the resume offset (64 MB)
CONNECT_TIMEOUT = 8.0            # TCP connect + TLS handshake + token, per attempt
LISTEN_TTL = 45.0                # how long a one-time listener waits for its peer
STALL_TIMEOUT = 120.0            # no progress for this long during the transfer: the attempt fails
PREFIX_TIMEOUT = 4 * 3600.0      # on resume both sides re-hash what is already there; the sender waits this long for "ready"
PORTS = (40000, 60999)
PART, STATE = ".acpart", ".acpart.json"
PROGRESS_EVERY = 1.0
DEFAULT_DEST = "AgentCenter-传输"


# ------------------------------------------------------------------ addresses
def _gua(addr: str) -> bool:
    """Global unicast (2000::/3), so not link-local fe80::, not ULA fd00::/8."""
    try:
        first = int(addr.split(":", 1)[0] or "0", 16)
    except ValueError:
        return False
    return 0x2000 <= first <= 0x3FFF


def stable_ipv6() -> tuple[str, str]:
    """(address, "") for the stable public IPv6 of this computer, or ("", why not). Looked up afresh each time."""
    try:
        if sys.platform.startswith("linux"):
            # /proc/net/if_inet6: addr ifindex prefixlen scope flags ifname. flags: 0x01 temporary,
            # 0x08 dadfailed, 0x20 deprecated, 0x40 tentative. Temporary (privacy) addresses change often.
            found = []
            with open("/proc/net/if_inet6") as f:
                for line in f:
                    hx, _, _, scope, flags, ifname = line.split()[:6]
                    addr = ":".join(hx[i:i + 4] for i in range(0, 32, 4))
                    addr = socket.inet_ntop(socket.AF_INET6, socket.inet_pton(socket.AF_INET6, addr))
                    if scope != "00" or int(flags, 16) & (0x01 | 0x08 | 0x20 | 0x40) or not _gua(addr):
                        continue
                    found.append((ifname.startswith(("docker", "br-", "veth", "virbr", "Meta", "tun", "wg")), addr))
            if found:
                return sorted(found)[0][1], ""
            return "", "没有公网 IPv6 地址（只有链路本地或内网地址）"
        if os.name == "nt":
            ps = ("Get-NetIPAddress -AddressFamily IPv6 -AddressState Preferred -ErrorAction SilentlyContinue | "
                  "Where-Object { $_.SuffixOrigin -ne 'Random' } | ForEach-Object { $_.IPAddress + ' ' + $_.InterfaceAlias }")
            out = subprocess.run(["powershell.exe", "-NoProfile", "-NonInteractive", "-Command", ps], capture_output=True,
                                 text=True, timeout=20, creationflags=0x08000000).stdout
            for line in out.splitlines():
                parts = line.split(" ", 1)
                if parts and _gua(parts[0].split("%")[0]):
                    return parts[0].split("%")[0], ""
            return "", "没有公网 IPv6 地址"
        return "", "这个系统还不支持文件直传"
    except (OSError, ValueError, subprocess.SubprocessError) as e:
        return "", f"查不到 IPv6 地址：{e}"


def firewall_rule_present() -> bool | None:
    """Windows only: whether the inbound rule from docs/file-transfer.md exists. None elsewhere or if unknown."""
    if os.name != "nt":
        return None
    try:
        r = subprocess.run(["netsh", "advfirewall", "firewall", "show", "rule", "name=AgentCenter 文件直传"],
                           capture_output=True, timeout=10, creationflags=0x08000000)
        return r.returncode == 0
    except (OSError, subprocess.SubprocessError):
        return None


def fmt_size(n: float) -> str:
    for unit in ("B", "KB", "MB", "GB", "TB"):
        if n < 1024 or unit == "TB":
            return f"{n:.0f} {unit}" if unit == "B" else f"{n:.1f} {unit}"
        n /= 1024
    return str(n)


class Fail(Exception):
    """An attempt that failed. kind: connect (could not reach / authenticate the peer), data (broke off
    mid-transfer: worth resuming), fatal (retrying will not help), cancel."""

    def __init__(self, kind: str, msg: str):
        super().__init__(msg)
        self.kind = kind


# ------------------------------------------------------------------ the engine
class Transfers:
    def __init__(self, api, data_dir: str):
        self.api = api
        self.cert = os.path.join(data_dir, "xfer.pem")
        self.lock = threading.Lock()
        self.cancelled: set[str] = set()
        self.socks: dict[str, list] = {}         # xid -> sockets to close on cancel

    # ---- description, for the gateway ------------------------------------
    def info(self) -> dict:
        addr, why = stable_ipv6()
        out = {"ok": bool(addr), "v6": addr, "reason": why, "cert": os.path.exists(self.cert)}
        fw = firewall_rule_present()
        if fw is not None:
            out["fwRule"] = fw
        return out

    def install_cert(self, pem: str) -> dict:
        tmp = self.cert + ".tmp"
        fd = os.open(tmp, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)
        with os.fdopen(fd, "w") as f:
            f.write(pem)
        ssl.SSLContext(ssl.PROTOCOL_TLS_SERVER).load_cert_chain(tmp)      # refuse a broken one before using it
        os.replace(tmp, self.cert)
        return {"ok": True, "fp": self._fingerprint()}

    def _fingerprint(self) -> str:
        pem = open(self.cert).read()
        cert = pem[pem.index("-----BEGIN CERTIFICATE-----"):]
        return hashlib.sha256(ssl.PEM_cert_to_DER_cert(cert)).hexdigest()

    # ---- policy -------------------------------------------------------------
    def stat(self, path: str) -> dict:
        """A file this computer may send: inside the allowed directories, not a secret, a regular file."""
        from .api import SECRET_PARTS
        real = os.path.realpath(os.path.expanduser(path or ""))
        self.api._check_dir(real)
        base = next(d for d in self.api.allow_dirs if real == d or real.startswith(d.rstrip(os.sep) + os.sep))
        if any(SECRET_PARTS.match(p) for p in re.split(r"[\\/]", os.path.relpath(real, base))):
            raise ValueError(f"这个文件看起来是密钥或配置，不允许传出：{path}")
        if not os.path.isfile(real):
            raise ValueError(f"文件不存在或不是普通文件：{path}")
        st = os.stat(real)
        return {"name": os.path.basename(real), "size": st.st_size, "mtime": st.st_mtime_ns, "path": real}

    def _dest(self, meta: dict) -> tuple[str, int]:
        """(part file path, verified offset) on the receiving side; checks the directory, the name, free space."""
        dest_dir = meta.get("dest_dir") or os.path.join(self.api.allow_dirs[0], DEFAULT_DEST)
        dest_dir = os.path.realpath(os.path.expanduser(dest_dir))
        self.api._check_dir(dest_dir)
        name = os.path.basename(str(meta.get("name") or "").replace("\\", "/"))
        name = re.sub(r"[\x00-\x1f<>:\"|?*]", "_", name).strip(" .")
        if not name:
            raise ValueError("文件名不对")
        os.makedirs(dest_dir, exist_ok=True)
        src = meta["src"]
        # an unfinished copy of this same, unchanged source: continue it
        for f in os.listdir(dest_dir):
            if f.endswith(STATE):
                try:
                    with open(os.path.join(dest_dir, f), encoding="utf-8") as fh:
                        st = json.load(fh)
                except (OSError, ValueError):
                    continue
                part = os.path.join(dest_dir, f[: -len(".json")])
                if st.get("src") == src and os.path.exists(part):
                    off = min(int(st.get("offset") or 0), os.path.getsize(part), int(src["size"]))
                    self._need_space(dest_dir, int(src["size"]) - off)
                    return part, off - off % CHUNK if off < int(src["size"]) else off
        final, n = os.path.join(dest_dir, name), 1
        stem, ext = os.path.splitext(name)
        while os.path.exists(final) or os.path.exists(final + PART):
            final = os.path.join(dest_dir, f"{stem} ({n}){ext}")
            n += 1
        self._need_space(dest_dir, int(src["size"]))
        part = final + PART
        with open(part, "wb"):
            pass
        self._save_state(part, src, 0)
        return part, 0

    @staticmethod
    def _need_space(d: str, n: int):
        free = shutil.disk_usage(d).free
        if free < n + 64 * 1024 * 1024:
            raise ValueError(f"目标磁盘空间不够：还需要 {fmt_size(n)}，只剩 {fmt_size(free)}")

    @staticmethod
    def _save_state(part: str, src: dict, offset: int):
        tmp = part + STATE + ".tmp"
        with open(tmp, "w", encoding="utf-8") as f:
            json.dump({"src": src, "offset": offset, "final": part[: -len(PART)]}, f, ensure_ascii=False)
            f.flush()
            os.fsync(f.fileno())
        os.replace(tmp, part + STATE)

    # ---- the two ways into an attempt ------------------------------------
    def listen(self, meta: dict) -> dict:
        if not os.path.exists(self.cert):
            raise ValueError("NEED_CERT：这台电脑还没有直传证书")
        addr, why = stable_ipv6()
        if not addr:
            raise ValueError(f"这台电脑{why}，不能做文件直传")
        prep = self._prepare(meta)
        ls = socket.socket(socket.AF_INET6, socket.SOCK_STREAM)
        for _ in range(20):
            port = secrets.randbelow(PORTS[1] - PORTS[0]) + PORTS[0]
            try:
                ls.bind((addr, port, 0, 0))
                break
            except OSError:
                continue
        else:
            ls.close()
            raise ValueError("找不到空闲端口")
        ls.listen(4)
        token = secrets.token_urlsafe(32)
        self._track(meta["xid"], ls)
        threading.Thread(target=self._serve, args=(meta, prep, ls, token), daemon=True, name="xfer-listen").start()
        print(f"[文件传输] {meta['xid']} 等待对方连入 [{addr}]:{port}（{LISTEN_TTL:.0f} 秒内有效，一次性）")
        return {"addr": addr, "port": port, "token": token, "fp": self._fingerprint(), "ttl": LISTEN_TTL,
                "offset": prep.get("offset", 0)}

    def connect(self, meta: dict, peer: dict) -> dict:
        prep = self._prepare(meta)
        threading.Thread(target=self._dial, args=(meta, prep, peer), daemon=True, name="xfer-connect").start()
        return {"ok": True, "offset": prep.get("offset", 0)}

    def cancel(self, xid: str) -> dict:
        with self.lock:
            self.cancelled.add(xid)
            socks = self.socks.pop(xid, [])
        for s in socks:
            try:
                s.close()
            except OSError:
                pass
        return {"ok": True}

    def _prepare(self, meta: dict) -> dict:
        with self.lock:
            self.cancelled.discard(meta["xid"])
        if meta["role"] == "send":
            st = self.stat(meta["src"]["path"])
            if st["size"] != meta["src"]["size"] or st["mtime"] != meta["src"]["mtime"]:
                raise ValueError("源文件在传输期间被改动了，请重新发起")
            return {"path": st["path"]}
        part, off = self._dest(meta)
        return {"part": part, "offset": off}

    def _track(self, xid: str, s):
        with self.lock:
            self.socks.setdefault(xid, []).append(s)

    # ---- listener and dialer ----------------------------------------------
    def _serve(self, meta: dict, prep: dict, ls: socket.socket, token: str):
        xid, deadline, conn = meta["xid"], time.time() + LISTEN_TTL, None
        ctx = ssl.SSLContext(ssl.PROTOCOL_TLS_SERVER)
        ctx.minimum_version = ssl.TLSVersion.TLSv1_2
        ctx.load_cert_chain(self.cert)
        ls.settimeout(1.0)
        try:
            while time.time() < deadline and xid not in self.cancelled and conn is None:
                try:
                    raw, peer = ls.accept()
                except socket.timeout:
                    continue
                except OSError:
                    break
                try:
                    raw.settimeout(CONNECT_TIMEOUT)
                    c = ctx.wrap_socket(raw, server_side=True)
                    hello = json.loads(_readline(c, 4096))
                    if hello.get("xid") != xid or not secrets.compare_digest(str(hello.get("token", "")), token):
                        raise ValueError("bad token")
                    c.sendall(b'{"ok": true}\n')
                    conn = c
                    print(f"[文件传输] {xid} 对方已连入：{peer[0]}")
                except (OSError, ValueError, ssl.SSLError):
                    try:
                        raw.close()
                    except OSError:
                        pass
        finally:
            ls.close()                     # one peer only: the port closes right away
        if conn is None:
            if xid not in self.cancelled:
                self._event(meta, "failed", kind="connect", error="等了 %d 秒没有对方连入" % LISTEN_TTL)
            return
        self._run(meta, prep, conn)

    def _dial(self, meta: dict, prep: dict, peer: dict):
        xid = meta["xid"]
        target = f"[{peer['addr']}]:{peer['port']}"
        self._event(meta, "connecting", target=target)
        raw = None
        try:
            raw = socket.create_connection((peer["addr"], int(peer["port"])), timeout=CONNECT_TIMEOUT)
            self._track(xid, raw)
            ctx = ssl.SSLContext(ssl.PROTOCOL_TLS_CLIENT)
            ctx.minimum_version = ssl.TLSVersion.TLSv1_2
            ctx.check_hostname = False
            ctx.verify_mode = ssl.CERT_NONE           # verified below by the fingerprint the gateway passed on
            c = ctx.wrap_socket(raw, server_hostname=None)
            fp = hashlib.sha256(c.getpeercert(binary_form=True)).hexdigest()
            if not secrets.compare_digest(fp, str(peer.get("fp", ""))):
                c.close()
                return self._event(meta, "failed", kind="fatal", error=f"对方证书指纹不符（{target}），已中止：可能连到了别的机器")
            c.sendall((json.dumps({"xid": xid, "token": peer["token"]}) + "\n").encode())
            ok = json.loads(_readline(c, 4096))
            if not ok.get("ok"):
                raise OSError("对方拒绝了令牌")
        except (OSError, ValueError, ssl.SSLError) as e:
            if raw is not None:
                try:
                    raw.close()
                except OSError:
                    pass
            if xid in self.cancelled:
                return self._event(meta, "cancelled")
            why = "超时" if isinstance(e, (socket.timeout, TimeoutError)) else f"{type(e).__name__}: {e}"
            return self._event(meta, "failed", kind="connect", error=f"连不上 {target}（{why}）")
        self._run(meta, prep, c)

    # ---- the data phase -------------------------------------------------------
    def _run(self, meta: dict, prep: dict, c: ssl.SSLSocket):
        xid = meta["xid"]
        self._track(xid, c)
        c.settimeout(STALL_TIMEOUT)
        try:
            if meta["role"] == "send":
                self._send(meta, prep, c)
            else:
                self._recv(meta, prep, c)
        except Fail as e:
            self._event(meta, "cancelled" if e.kind == "cancel" else "failed", kind=e.kind, error=str(e))
        except (OSError, ssl.SSLError, ValueError) as e:
            if xid in self.cancelled:
                self._event(meta, "cancelled")
            else:
                stall = isinstance(e, (socket.timeout, TimeoutError))
                self._event(meta, "failed", kind="data",
                            error=f"传输中断（{'%d 秒没有进展' % STALL_TIMEOUT if stall else type(e).__name__ + ': ' + str(e)}）")
        finally:
            try:
                c.close()
            except OSError:
                pass
            with self.lock:
                self.socks.pop(xid, None)

    def _check_cancel(self, xid: str):
        if xid in self.cancelled:
            raise Fail("cancel", "已取消")

    def _send(self, meta: dict, prep: dict, c):
        xid, size = meta["xid"], int(meta["src"]["size"])
        want = json.loads(_readline(c, 4096))
        off = int(want.get("offset", 0))
        if not 0 <= off <= size:
            raise Fail("fatal", f"对方要的偏移不对：{off}")
        h = hashlib.sha256()
        with open(prep["path"], "rb") as f:
            if off:      # both sides hash what the receiver already has, at the same time
                self._event(meta, "hashing", offset=off)
                left = off
                while left:
                    self._check_cancel(xid)
                    b = f.read(min(CHUNK, left))
                    if not b:
                        raise Fail("fatal", "源文件比记录的短，可能被改过")
                    h.update(b)
                    left -= len(b)
            c.settimeout(PREFIX_TIMEOUT)
            if not json.loads(_readline(c, 4096)).get("ready"):
                raise Fail("fatal", "对方没有准备好")
            c.settimeout(STALL_TIMEOUT)
            print(f"[文件传输] {xid} 发送 {prep['path']}，从 {fmt_size(off)} 处开始（共 {fmt_size(size)}）")
            self._event(meta, "running", offset=off)
            pos = off
            while pos < size:
                self._check_cancel(xid)
                b = f.read(min(CHUNK, size - pos))
                if not b:
                    raise Fail("fatal", "源文件比记录的短，可能被改过")
                h.update(b)
                c.sendall((json.dumps({"o": pos, "n": len(b), "h": hashlib.sha256(b).hexdigest()}) + "\n").encode())
                for i in range(0, len(b), SLICE):
                    c.sendall(b[i:i + SLICE])
                pos += len(b)
        full = h.hexdigest()
        c.sendall((json.dumps({"end": True, "sha256": full}) + "\n").encode())
        self._event(meta, "verifying", sha256=full)
        res = json.loads(_readline(c, 4096))
        if res.get("ok") and res.get("sha256") == full:
            print(f"[文件传输] {xid} 发送完成，两端 SHA256 一致：{full}")
            self._event(meta, "done", sha256=full, peerSha256=res.get("sha256"))
        else:
            raise Fail("fatal", f"校验不一致：本端 {full}，对端 {res.get('sha256')}（{res.get('error', '')}）")

    def _recv(self, meta: dict, prep: dict, c):
        xid, size, src, part = meta["xid"], int(meta["src"]["size"]), meta["src"], prep["part"]
        off = prep["offset"]
        h = hashlib.sha256()
        with open(part, "r+b") as f:
            c.sendall((json.dumps({"offset": off}) + "\n").encode())
            if off:
                self._event(meta, "hashing", offset=off, dest=part[: -len(PART)])
                left = off
                while left:
                    self._check_cancel(xid)
                    b = f.read(min(CHUNK, left))
                    if not b:
                        raise Fail("fatal", "本地半成品比记录的短")
                    h.update(b)
                    left -= len(b)
            f.seek(off)
            f.truncate()                       # anything after the verified offset is redone
            c.sendall(b'{"ready": true}\n')
            print(f"[文件传输] {xid} 接收到 {part[: -len(PART)]}，从 {fmt_size(off)} 处开始（共 {fmt_size(size)}）")
            self._event(meta, "running", offset=off, dest=part[: -len(PART)])
            pos, chunks, t_last, b_last, rate = off, 0, time.time(), off, 0.0
            t_start = time.time()
            rf = c.makefile("rb")
            while True:
                self._check_cancel(xid)
                head = json.loads(_readline(c, 4096, rf))
                if head.get("end"):
                    break
                n = int(head["n"])
                if head.get("o") != pos or not 0 < n <= CHUNK or pos + n > size:
                    raise Fail("fatal", f"收到的块位置不对：{head}")
                b = rf.read(n)
                if len(b) != n:
                    raise OSError("连接断开")
                if hashlib.sha256(b).hexdigest() != head.get("h"):
                    raise Fail("data", f"第 {pos // CHUNK} 块校验失败，丢弃这一块后重传")
                f.write(b)
                h.update(b)
                pos += n
                chunks += 1
                if chunks % SYNC_EVERY == 0:
                    f.flush()
                    os.fsync(f.fileno())
                    self._save_state(part, src, pos)
                now = time.time()
                if now - t_last >= PROGRESS_EVERY:
                    inst = (pos - b_last) / (now - t_last)
                    rate = inst if rate == 0 else rate * 0.7 + inst * 0.3
                    t_last, b_last = now, pos
                    self._event(meta, "running", bytes=pos, offset=off, rate=rate, avg=(pos - off) / max(now - t_start, 1e-6),
                                dest=part[: -len(PART)])
            f.flush()
            os.fsync(f.fileno())
            self._save_state(part, src, pos)
        full = h.hexdigest()
        if pos != size or head.get("sha256") != full:
            c.sendall((json.dumps({"ok": False, "sha256": full, "error": f"收到 {pos}/{size} 字节"}) + "\n").encode())
            # a mismatch over data that passed every chunk check means the source changed: start over next time
            os.remove(part + STATE)
            raise Fail("fatal", f"整文件校验不一致：对端 {head.get('sha256')}，本端 {full}")
        final = part[: -len(PART)]
        os.replace(part, final)
        os.remove(part + STATE)
        c.sendall((json.dumps({"ok": True, "sha256": full}) + "\n").encode())
        print(f"[文件传输] {xid} 接收完成 {final}，两端 SHA256 一致：{full}")
        self._event(meta, "done", bytes=pos, offset=off, sha256=full, dest=final,
                    avg=(pos - off) / max(time.time() - t_start, 1e-6))

    # ---- events -------------------------------------------------------------
    def _event(self, meta: dict, state: str, **kw):
        d = {"xid": meta["xid"], "attempt": meta.get("attempt"), "role": meta["role"], "state": state,
             "size": int(meta["src"]["size"]), **kw}
        if state in ("failed", "cancelled"):
            print(f"[文件传输] {meta['xid']} {meta['role']} {state}：{kw.get('error', '')}")
        self.api.store.push_now("xfer", d)


def _readline(c, limit: int, rf=None) -> bytes:
    """One line of control JSON. rf: the buffered reader once the data phase has one."""
    if rf is not None:
        line = rf.readline(limit)
    else:
        buf = bytearray()
        while not buf.endswith(b"\n"):
            b = c.recv(1)
            if not b:
                break
            buf += b
            if len(buf) > limit:
                raise ValueError("line too long")
        line = bytes(buf)
    if not line.endswith(b"\n"):
        raise OSError("连接断开")
    return line
