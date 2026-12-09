"""Connects this computer (a node) to the gateway on the VPS and keeps it connected.

The node dials out, so nothing at home listens on the internet. Over the one WebSocket:
  node -> gateway  {"t":"hello","info":{...}}            who this node is and what it can run
                   {"t":"ev","ev":name,"d":data}          the same events the local page gets
                   {"t":"res","id":n,"r":result|"e":msg}  answers to calls
  gateway -> node  {"t":"req","id":n,"m":method,"p":params}   an Api call, checked with remote=True
"""
from __future__ import annotations

import json
import os
import queue
import threading
import time

from . import ws
from .api import Api
from .drivers import HUB_COMMANDS, MODES

BACKOFF = (1, 2, 5, 10, 30, 60)


class Uplink:
    def __init__(self, api: Api, cfg: dict, data_dir: str):
        self.api = api
        self.url = cfg["url"]
        self.node = cfg["node"]
        self.token = cfg["token"]
        ca = cfg.get("ca")
        self.ca = (ca if os.path.isabs(ca) else os.path.join(data_dir, ca)) if ca else None
        self.state = "未连接"

    def start(self):
        threading.Thread(target=self.run, daemon=True, name="uplink").start()

    def run(self):
        fails = 0
        while True:
            try:
                sock = ws.connect(self.url, {"X-Node-Id": self.node, "Authorization": f"Bearer {self.token}"}, self.ca)
            except ws.HandshakeError as e:
                self.state = f"网关拒绝：{e}"
                print(f"[网关] 连接被拒绝：{e}")
                fails = max(fails, 4) if e.code in (401, 403) else fails
            except (OSError, ws.Closed) as e:
                self.state = f"连不上网关：{e}"
                if fails == 0:
                    print(f"[网关] 连不上 {self.url}：{e}，稍后重试")
            else:
                fails = 0
                self.state = "已连接"
                print(f"[网关] 已连接 {self.url}，节点名 {self.node}")
                self._session(sock)
                self.state = "已断开，重连中"
                print("[网关] 连接断开，重连中")
            time.sleep(BACKOFF[min(fails, len(BACKOFF) - 1)])
            fails += 1

    def _session(self, sock: ws.WebSocket):
        store = self.api.store
        q = store.subscribe()          # before the snapshot, so no event falls in between
        done = threading.Event()
        try:
            info = self.api.node_info(remote=True)
            sock.send({"t": "hello", "info": info, "hubCommands": HUB_COMMANDS, "modes": list(MODES)})
            sock.send({"t": "ev", "ev": "snapshot", "d": {"sessions": store.snapshot()}})
            threading.Thread(target=self._pump, args=(sock, q, done, info), daemon=True, name="uplink-pump").start()
            while True:
                msg = sock.recv()
                if msg.get("t") == "req":
                    threading.Thread(target=self._handle, args=(sock, msg), daemon=True).start()
        except ws.Closed as e:
            print(f"[网关] 连接结束：{e}")
        except Exception as e:  # never let the uplink thread die
            print(f"[网关] 出错：{type(e).__name__}: {e}")
        finally:
            done.set()
            store.unsubscribe(q)
            sock.close()

    def _pump(self, sock: ws.WebSocket, q: queue.Queue, done: threading.Event, info: dict):
        last_ping = last_info = time.time()
        try:
            while not done.is_set():
                try:
                    ev, data = q.get(timeout=5)
                    sock.send({"t": "ev", "ev": ev, "d": data})
                except queue.Empty:
                    pass
                now = time.time()
                if now - last_ping >= ws.PING_EVERY:
                    sock.ping()
                    last_ping = now
                if now - last_info >= 60:
                    last_info = now
                    fresh = self.api.node_info(remote=True)
                    if json.dumps(fresh, sort_keys=True) != json.dumps(info, sort_keys=True):
                        info = fresh
                        sock.send({"t": "info", "info": info})
        except ws.Closed as e:
            print(f"[网关] 发送失败：{e}")
            done.set()

    def _handle(self, sock: ws.WebSocket, msg: dict):
        rid = msg.get("id")
        try:
            res = {"t": "res", "id": rid, "r": self.api.call(str(msg.get("m")), msg.get("p") or {}, remote=True)}
        except LookupError:
            res = {"t": "res", "id": rid, "e": "这台电脑不支持这个操作（版本太旧？）"}
        except ValueError as e:
            res = {"t": "res", "id": rid, "e": str(e)}
        except Exception as e:
            res = {"t": "res", "id": rid, "e": f"{type(e).__name__}: {e}"}
        try:
            sock.send(res)
        except ws.Closed:
            pass
