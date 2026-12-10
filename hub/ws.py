"""A small WebSocket (RFC 6455) client and server on the standard library: text frames, ping/pong, close.

Messages are JSON objects, one per text frame (recv_frame/send_bytes give raw messages, e.g. binary). Reads time out after READ_TIMEOUT seconds; both ends ping
more often than that, so a silent timeout means the other end or the network path is gone.
"""
from __future__ import annotations

import base64
import hashlib
import json
import os
import select
import socket
import ssl
import struct
import threading
import time
from urllib.parse import urlparse

GUID = "258EAFA5-E914-47DA-95CA-C5AB0DC85B11"
READ_TIMEOUT = 75
PING_EVERY = 25
MAX_MESSAGE = 64 * 1024 * 1024


class Closed(Exception):
    pass


class HandshakeError(Exception):
    def __init__(self, code: int, text: str):
        super().__init__(f"HTTP {code} {text}".strip())
        self.code = code


def _accept_key(key: str) -> str:
    return base64.b64encode(hashlib.sha1((key + GUID).encode()).digest()).decode()


def _mask(data: bytes, key: bytes) -> bytes:
    n = len(data)
    if not n:
        return data
    k = (key * (n // 4 + 1))[:n]
    return (int.from_bytes(data, "big") ^ int.from_bytes(k, "big")).to_bytes(n, "big")


class WebSocket:
    """One connection. Any thread may send; one thread reads.

    OpenSSL does not allow two threads inside the same TLS connection at once (a read racing a
    write corrupts records), so the socket is non-blocking and every TLS call happens under _io,
    a lock held only for the call itself. Waiting for the socket happens outside it, so a reader
    and a writer never deadlock each other on full buffers.
    """

    def __init__(self, sock: socket.socket, client: bool, buffered: bytes = b""):
        self.sock, self.client = sock, client
        self.sock.setblocking(False)
        self._io = threading.Lock()       # one TLS call at a time
        self._wlock = threading.Lock()    # one frame at a time
        self._buf = bytearray(buffered)
        self.closed = False
        self.read_timeout = READ_TIMEOUT

    # ---- raw I/O ------------------------------------------------------------
    def _wait(self, want_write: bool, timeout: float):
        try:
            select.select([] if want_write else [self.sock], [self.sock] if want_write else [], [], timeout)
        except (OSError, ValueError) as e:     # closed by another thread
            raise Closed("closed") from e

    def _send_raw(self, data: bytes):
        view = memoryview(data)
        deadline = time.monotonic() + READ_TIMEOUT
        while view:
            if self.closed:
                raise Closed("closed")
            want_write = True
            try:
                with self._io:
                    n = self.sock.send(view)
                view = view[n:]
                deadline = time.monotonic() + READ_TIMEOUT
                continue
            except (ssl.SSLWantWriteError, BlockingIOError, InterruptedError):
                pass
            except ssl.SSLWantReadError:
                want_write = False
            except OSError as e:
                self.closed = True
                raise Closed(str(e) or type(e).__name__) from e
            left = deadline - time.monotonic()
            if left <= 0:
                self.closed = True
                raise Closed("send timeout")
            self._wait(want_write, min(left, 1.0))

    def _fill(self, deadline: float):
        """Read at least one more byte into the buffer."""
        while True:
            if self.closed:
                raise Closed("closed")
            want_write = False
            try:
                with self._io:
                    data = self.sock.recv(65536)
                if not data:
                    raise Closed("eof")
                self._buf += data
                return
            except (ssl.SSLWantReadError, BlockingIOError, InterruptedError):
                pass
            except ssl.SSLWantWriteError:
                want_write = True
            except OSError as e:
                raise Closed(str(e) or type(e).__name__) from e
            if getattr(self.sock, "pending", lambda: 0)():
                continue          # TLS already holds decrypted bytes; select() would not see them
            left = deadline - time.monotonic()
            if left <= 0:
                raise Closed("read timeout")
            self._wait(want_write, min(left, 5.0))

    def _read(self, n: int, deadline: float) -> bytes:
        while len(self._buf) < n:
            self._fill(deadline)
        data = bytes(self._buf[:n])
        del self._buf[:n]
        return data

    # ---- writing --------------------------------------------------------
    def _frame(self, op: int, payload: bytes):
        mb = 0x80 if self.client else 0
        n = len(payload)
        hdr = bytearray([0x80 | op])
        if n < 126:
            hdr.append(mb | n)
        elif n < 65536:
            hdr.append(mb | 126)
            hdr += struct.pack(">H", n)
        else:
            hdr.append(mb | 127)
            hdr += struct.pack(">Q", n)
        if self.client:
            key = os.urandom(4)
            hdr += key
            payload = _mask(payload, key)
        with self._wlock:
            self._send_raw(bytes(hdr) + payload)

    def send(self, obj: dict):
        self._frame(0x1, json.dumps(obj, ensure_ascii=False).encode("utf-8"))

    def send_bytes(self, data: bytes):
        self._frame(0x2, data)

    def ping(self):
        self._frame(0x9, b"")

    def close(self):
        if not self.closed:
            try:
                self._frame(0x8, struct.pack(">H", 1000))
            except Closed:
                pass
        self.closed = True
        with self._io:
            try:
                self.sock.close()
            except OSError:
                pass

    # ---- reading --------------------------------------------------------
    def recv(self) -> dict:
        """The next JSON message. Raises Closed when the connection ends or stays silent too long."""
        while True:
            _op, data = self.recv_frame()
            try:
                return json.loads(data.decode("utf-8"))
            except ValueError:
                pass                        # ignore a malformed message

    def recv_frame(self) -> tuple[int, bytes]:
        """The next whole message as (opcode of its first frame: 1 text, 2 binary, payload)."""
        parts: list[bytes] = []
        size, first = 0, 0
        while True:
            deadline = time.monotonic() + self.read_timeout
            b1, b2 = self._read(2, deadline)
            op, n = b1 & 0x0F, b2 & 0x7F
            if n == 126:
                n = struct.unpack(">H", self._read(2, deadline))[0]
            elif n == 127:
                n = struct.unpack(">Q", self._read(8, deadline))[0]
            size += n
            if size > MAX_MESSAGE:
                self.close()
                raise Closed("message too large")
            key = self._read(4, deadline) if b2 & 0x80 else None
            data = self._read(n, deadline) if n else b""
            if key:
                data = _mask(data, key)
            if op == 0x8:
                self.close()
                raise Closed("peer closed")
            if op == 0x9:
                self._frame(0xA, data)
                continue
            if op == 0xA:
                continue
            if op not in (0x0, 0x1, 0x2):
                self.close()
                raise Closed(f"bad opcode {op}")
            if not parts:
                first = op
            parts.append(data)
            if b1 & 0x80:
                return first, b"".join(parts)


def connect(url: str, headers: dict, cafile: str | None = None, timeout: float = 15) -> WebSocket:
    """Open a client connection to ws:// or wss:// url. With cafile, trust only that CA (pinning)."""
    u = urlparse(url)
    secure = u.scheme == "wss"
    port = u.port or (443 if secure else 80)
    sock = socket.create_connection((u.hostname, port), timeout=timeout)
    try:
        if secure:
            ctx = ssl.create_default_context(cafile=cafile) if cafile else ssl.create_default_context()
            sock = ctx.wrap_socket(sock, server_hostname=u.hostname)
        key = base64.b64encode(os.urandom(16)).decode()
        host = u.hostname if ":" not in u.hostname else f"[{u.hostname}]"
        lines = [f"GET {u.path or '/'}{'?' + u.query if u.query else ''} HTTP/1.1",
                 f"Host: {host}:{port}", "Upgrade: websocket", "Connection: Upgrade",
                 f"Sec-WebSocket-Key: {key}", "Sec-WebSocket-Version: 13"]
        lines += [f"{k}: {v}" for k, v in headers.items()]
        sock.sendall(("\r\n".join(lines) + "\r\n\r\n").encode())
        head = bytearray()
        while b"\r\n\r\n" not in head:
            chunk = sock.recv(1)
            if not chunk:
                raise HandshakeError(0, "connection closed during handshake")
            head += chunk
            if len(head) > 16384:
                raise HandshakeError(0, "handshake too long")
        lines_in = head.decode("latin-1").split("\r\n")
        status = lines_in[0].split(" ", 2)
        resp: dict[str, str] = {}
        for line in lines_in[1:]:
            k, _, v = line.partition(":")
            if k.strip():
                resp[k.strip().lower()] = v.strip()
        code = int(status[1]) if len(status) > 1 and status[1].isdigit() else 0
        if code != 101:
            body = b""
            n = int(resp.get("content-length") or 0)
            while 0 < n < 65536 and len(body) < n:
                chunk = sock.recv(n - len(body))
                if not chunk:
                    break
                body += chunk
            try:
                text = json.loads(body).get("error", "")
            except ValueError:
                text = (status[2] if len(status) > 2 else "").strip()
            raise HandshakeError(code, text)
        if resp.get("sec-websocket-accept") != _accept_key(key):
            raise HandshakeError(code, "bad Sec-WebSocket-Accept")
        return WebSocket(sock, client=True)
    except BaseException:
        sock.close()
        raise


def accept(handler) -> WebSocket | None:
    """Upgrade a BaseHTTPRequestHandler's connection. Answers 400 and returns None if it is not a WebSocket request."""
    key = handler.headers.get("Sec-WebSocket-Key", "")
    if handler.headers.get("Upgrade", "").lower() != "websocket" or not key:
        handler._error("expected a WebSocket upgrade", 400)
        return None
    handler.send_response(101)
    handler.send_header("Upgrade", "websocket")
    handler.send_header("Connection", "Upgrade")
    handler.send_header("Sec-WebSocket-Accept", _accept_key(key))
    handler.end_headers()
    handler.wfile.flush()
    handler.close_connection = True
    # The client waits for this 101 before sending, so http.server's buffered reader holds nothing more.
    return WebSocket(handler.connection, client=False)
