"""Signalling for direct file transfer between nodes (the bytes go node to node over IPv6, see hub/filexfer.py).

The gateway never caches an address. Each attempt asks the node that is to listen for its current stable
IPv6 address and a one-time port and token, right then, and hands them to the other node with the
listener's certificate fingerprint. If the connection fails it asks again (the address may have changed:
the prefixes here live a few hours), then tries the other way round (the sender listens and the receiver
dials out, which gets past an inbound firewall on one side), and if all of that fails it says which cause
is most likely. When a transfer breaks off mid-way it resumes from the receiver's verified offset.

Every transfer is logged to data/gateway/transfers.log (who, when, from, to, which path; never content).
"""
from __future__ import annotations

import json
import os
import secrets
import subprocess
import tempfile
import threading
import time

OPENSSL_CNF = "[req]\ndistinguished_name = dn\nprompt = no\n[dn]\nCN = placeholder\n"
DATA_RETRIES = 30                 # breaks mid-transfer that are resumed before giving up
OFFLINE_WAIT = 600                # how long to wait for a node that went offline mid-transfer
WATCHDOG = 240                    # no event from a running attempt for this long: treat it as broken
STATE_TEXT = {"preparing": "准备中", "connecting": "正在连接", "hashing": "续传：核对已传部分", "running": "传输中",
              "verifying": "两端校验中", "retrying": "中断，准备续传", "done": "完成，两端校验一致", "failed": "失败",
              "cancelled": "已取消"}


def issue_cert(node_id: str) -> str:
    """A self-signed key + certificate for one node's direct-transfer listener (PEM, key first)."""
    with tempfile.TemporaryDirectory() as tmp:
        cnf, key, crt = (os.path.join(tmp, n) for n in ("c.cnf", "k.pem", "c.pem"))
        with open(cnf, "w") as f:
            f.write(OPENSSL_CNF)
        r = subprocess.run(["openssl", "req", "-x509", "-config", cnf, "-newkey", "ec", "-pkeyopt", "ec_paramgen_curve:prime256v1",
                            "-nodes", "-keyout", key, "-out", crt, "-days", "825", "-sha256",
                            "-subj", f"/CN=agent-center-xfer-{node_id}"], capture_output=True, text=True)
        if r.returncode:
            raise ValueError(f"生成直传证书失败：{r.stderr.strip()[:200]}")
        return open(key).read() + open(crt).read()


class XferHub:
    def __init__(self, gw, data_dir: str):
        self.gw = gw
        self.cond = threading.Condition()
        self.items: dict[str, dict] = {}
        self.events: dict[str, list] = {}
        self.log_path = os.path.join(data_dir, "transfers.log")
        self.last_pub: dict[str, float] = {}

    # ---- what nodes can do ---------------------------------------------------
    def capability(self, node) -> tuple[bool, str]:
        if not node.online:
            return False, f"「{node.label}」不在线"
        x = node.info.get("xfer")
        if x is None:
            return False, f"「{node.label}」不支持文件互传（节点版本过旧，或没有公网 IPv6）"
        if not x.get("ok"):
            return False, f"「{node.label}」不支持文件互传：{x.get('reason') or '没有公网 IPv6'}"
        return True, ""

    def nodes(self) -> list[dict]:
        out = []
        for n in self.gw.nodes.values():
            ok, why = self.capability(n)
            x = n.info.get("xfer") or {}
            out.append({"id": n.id, "label": n.label, "online": n.online, "ok": ok, "reason": why, "os": n.info.get("os"),
                        "allowDirs": n.info.get("allowDirs") or [], "fwRule": x.get("fwRule")})
        return out

    # ---- API ------------------------------------------------------------------
    def list(self) -> dict:
        with self.cond:
            items = sorted(self.items.values(), key=lambda r: -r["started"])[:50]
            return {"transfers": [self._public(r) for r in items], "nodes": self.nodes()}

    def start(self, src_id: str, dst_id: str, path: str, dest_dir: str = "", who: str = "web", debug: dict | None = None) -> dict:
        src, dst = self.gw._node(src_id), self.gw._node(dst_id)
        if src is dst:
            raise ValueError("源和目标是同一台电脑")
        for n in (src, dst):
            ok, why = self.capability(n)
            if not ok:
                raise ValueError(why)
        if not (path or "").strip():
            raise ValueError("要写文件路径")
        xid = secrets.token_hex(6)
        rec = {"id": xid, "from": src.id, "to": dst.id, "fromLabel": src.label, "toLabel": dst.label, "path": path.strip(),
               "destDir": (dest_dir or "").strip(), "name": os.path.basename(path.strip().replace("\\", "/")), "size": 0,
               "state": "preparing", "route": "IPv6 直传", "bytes": 0, "offsetStart": 0, "rate": 0.0, "avg": 0.0,
               "error": "", "sha256": "", "dest": "", "attempts": 0, "resumes": 0, "started": time.time(), "updated": time.time(),
               "who": who, "peer": "", "notes": [], "cancel": False}
        with self.cond:
            self.items[xid] = rec
            self.events[xid] = []
        threading.Thread(target=self._run, args=(xid, src, dst, debug or {}), daemon=True, name=f"xfer-{xid}").start()
        self._pub(rec, force=True)
        return self._public(rec)

    def cancel(self, xid: str) -> dict:
        with self.cond:
            rec = self.items.get(xid)
            if not rec:
                raise ValueError("没有这个传输")
            rec["cancel"] = True
            self.cond.notify_all()
        for nid in (rec["from"], rec["to"]):
            n = self.gw.nodes.get(nid)
            if n and n.online:
                try:
                    n.call("xfer_cancel", {"xid": xid}, timeout=15)
                except (ValueError, TimeoutError):
                    pass
        return self._public(rec)

    def on_event(self, node, d: dict):
        xid = d.get("xid")
        with self.cond:
            rec = self.items.get(xid)
            if not rec:
                return
            self.events[xid].append((node.id, d))
            if d.get("attempt") == rec.get("attempt"):
                st = d.get("state")
                if d.get("role") == "recv" and st in ("running", "done"):
                    rec["bytes"] = d.get("bytes", rec["bytes"])
                    if d.get("rate") is not None:
                        rec["rate"] = d["rate"]
                    if d.get("avg") is not None:
                        rec["avg"] = d["avg"]
                if d.get("dest"):
                    rec["dest"] = d["dest"]
                if st in ("connecting", "hashing", "running", "verifying") and rec["state"] not in ("done", "failed", "cancelled"):
                    if st == "running" and d.get("offset") is not None:
                        rec["offsetStart"] = d["offset"]
                        rec["bytes"] = max(rec["bytes"], d["offset"]) if d.get("bytes") is None else rec["bytes"]
                    rec["state"] = st
                rec["updated"] = time.time()
            self.cond.notify_all()
        self._pub(rec)

    # ---- one transfer ---------------------------------------------------------
    def _run(self, xid: str, src, dst, debug: dict):
        rec = self.items[xid]
        try:
            st = src.call("xfer_stat", {"path": rec["path"]})
        except (ValueError, TimeoutError) as e:
            return self._finish(rec, "failed", f"源文件不能传：{e}")
        rec.update(name=st["name"], size=st["size"], path=st["path"])
        self._log(rec, "start")
        meta = {"xid": xid, "name": st["name"], "dest_dir": rec["destDir"],
                "src": {"node": src.id, "path": st["path"], "size": st["size"], "mtime": st["mtime"]}}
        modes, data_fails = ["forward", "reverse"], 0
        while True:
            for n in (src, dst):
                if not self._wait_online(rec, n):
                    return self._finish(rec, "failed", f"「{n.label}」离线超过 {OFFLINE_WAIT // 60} 分钟，已停止；"
                                                       "它回来后重新发起同一个传输会从断点续传")
            if rec["cancel"]:
                return self._finish(rec, "cancelled", "")
            result, tried = None, []
            for mode in modes:
                for refresh in (False, True):
                    kind, err = self._attempt(rec, meta, src, dst, mode, refresh, debug)
                    debug = {}                           # test hooks apply to the first attempt only
                    if kind == "connect":
                        tried.append(err)
                        continue
                    result = (kind, err, mode)
                    break
                if result:
                    break
            if not result:
                return self._finish(rec, "failed", self._diagnose(src, dst, tried))
            kind, err, mode = result
            modes = [mode] + [m for m in ("forward", "reverse") if m != mode]
            if kind == "done":
                return self._finish(rec, "done", "")
            if kind in ("fatal", "cancel"):
                return self._finish(rec, "cancelled" if kind == "cancel" or rec["cancel"] else "failed", err)
            data_fails += 1                              # broke off mid-transfer: resume
            rec["resumes"] = data_fails
            if data_fails > DATA_RETRIES:
                return self._finish(rec, "failed", f"中断次数太多（{DATA_RETRIES} 次），最后一次：{err}")
            rec["state"], rec["error"] = "retrying", err
            self._note(rec, f"中断：{err}；{min(60, 5 * data_fails)} 秒后从断点续传")
            self._pub(rec, force=True)
            with self.cond:
                self.cond.wait_for(lambda: rec["cancel"], timeout=min(60, 5 * data_fails))

    def _attempt(self, rec: dict, meta: dict, src, dst, mode: str, refresh: bool, debug: dict) -> tuple[str, str]:
        listener, dialer = (dst, src) if mode == "forward" else (src, dst)
        lrole, drole = ("recv", "send") if mode == "forward" else ("send", "recv")
        with self.cond:
            rec["attempts"] += 1
            n = rec["attempt"] = rec["attempts"]
            rec["state"] = "connecting"
            rec["route"] = "IPv6 直传" if mode == "forward" else "IPv6 直传（反向连接：发送方监听）"
        self._pub(rec, force=True)
        for retry_cert in (True, False):
            try:
                self._ensure_cert(listener)
                lr = listener.call("xfer_listen", dict(meta, attempt=n, role=lrole, refresh=refresh), timeout=40)
                break
            except (ValueError, TimeoutError) as e:
                if "NEED_CERT" in str(e) and retry_cert:
                    (listener.info.get("xfer") or {})["cert"] = False
                    continue
                if isinstance(e, TimeoutError) or "不在线" in str(e) or "连接已断开" in str(e):
                    return "data", f"「{listener.label}」没有响应：{e}"
                return "fatal", f"「{listener.label}」不能开始接收/发送：{e}"
        addr = lr["addr"]
        if debug.get("stale_addr"):
            self._note(rec, f"测试：第一次故意使用过期地址 {debug['stale_addr']}（对方实际地址 {addr}）")
            addr = debug["stale_addr"]
        if refresh:
            self._note(rec, f"已让「{listener.label}」重新上报地址：{lr['addr']}")
        rec["peer"] = f"{listener.label} [{addr}]:{lr['port']}"
        if lrole == "recv":
            rec["offsetStart"] = rec["bytes"] = lr.get("offset", 0)
        peer = {"addr": addr, "port": lr["port"], "token": lr["token"], "fp": lr["fp"]}
        try:
            dr = dialer.call("xfer_connect", dict(meta, attempt=n, role=drole, peer=peer), timeout=40)
        except (ValueError, TimeoutError) as e:
            self._cancel_node(listener, rec["id"])
            if isinstance(e, TimeoutError) or "不在线" in str(e) or "连接已断开" in str(e):
                return "data", f"「{dialer.label}」没有响应：{e}"
            return "fatal", f"「{dialer.label}」不能开始：{e}"
        if drole == "recv":
            rec["offsetStart"] = rec["bytes"] = dr.get("offset", 0)
        if rec["offsetStart"]:
            self._note(rec, f"续传：接收方已有 {rec['offsetStart']} 字节，从这个偏移继续，不重头传")
        kind, err = self._wait(rec, n, listener, dialer)
        if kind != "done":
            self._cancel_node(listener, rec["id"])
            self._cancel_node(dialer, rec["id"])
        if kind == "connect":
            err = f"{'正向' if mode == 'forward' else '反向'}{'（刷新地址后）' if refresh else ''}：{err}"
            self._note(rec, err)
        return kind, err

    def _wait(self, rec: dict, n: int, listener, dialer) -> tuple[str, str]:
        """Until the attempt ends: ("done"|"connect"|"data"|"fatal"|"cancel", message)."""
        xid, seen, done_roles = rec["id"], 0, set()
        last = time.time()
        with self.cond:
            while True:
                evs = self.events[xid]
                for nid, d in evs[seen:]:
                    if d.get("attempt") != n:
                        continue
                    last = time.time()
                    st, kind = d.get("state"), d.get("kind")
                    if st == "done":
                        done_roles.add(d.get("role"))
                        if d.get("role") == "recv":
                            rec["sha256"] = d.get("sha256", "")
                        if d.get("role") == "send":
                            rec["sha256"] = rec["sha256"] or d.get("sha256", "")
                    elif st == "cancelled":
                        return "cancel", "已取消"
                    elif st == "failed":
                        return (kind if kind in ("connect", "data", "fatal") else "data"), d.get("error", "失败")
                seen = len(evs)
                if "recv" in done_roles and ("send" in done_roles or time.time() - last > 10):
                    return "done", ""
                if rec["cancel"]:
                    return "cancel", "已取消"
                if not (listener.online and dialer.online):
                    return "data", "有一台电脑掉线了"
                if rec["state"] in ("running", "connecting") and time.time() - last > WATCHDOG:
                    return "data", f"{WATCHDOG} 秒没有任何进展"
                self.cond.wait(timeout=2)

    # ---- helpers -------------------------------------------------------------
    def _ensure_cert(self, node):
        x = node.info.get("xfer") or {}
        if x.get("cert"):
            return
        r = node.call("xfer_cert", {"pem": issue_cert(node.id)}, timeout=30)
        x["cert"], x["fp"] = True, r.get("fp")
        node.info["xfer"] = x
        print(f"[文件传输] 已给「{node.label}」签发直传证书 {str(r.get('fp'))[:16]}…")

    def _cancel_node(self, node, xid: str):
        if node.online:
            try:
                node.call("xfer_cancel", {"xid": xid}, timeout=15)
            except (ValueError, TimeoutError):
                pass

    def _wait_online(self, rec: dict, node) -> bool:
        t0 = time.time()
        while not node.online:
            if rec["cancel"] or time.time() - t0 > OFFLINE_WAIT:
                return False
            if rec["state"] != "retrying":
                rec["state"] = "retrying"
                self._note(rec, f"「{node.label}」离线，等它回来再续传")
                self._pub(rec, force=True)
            time.sleep(3)
        return True

    def _diagnose(self, src, dst, tried: list[str]) -> str:
        hints = []
        for n in (dst, src):
            x = n.info.get("xfer") or {}
            if n.info.get("os") == "windows" and x.get("fwRule") is False:
                hints.append(f"「{n.label}」是 Windows 且没有加「AgentCenter 文件直传」入站规则，防火墙很可能拦截了连入（见 docs/file-transfer.md 的「Windows 需要手动做的事」）")
        hints.append("双方的 IPv6 前缀可能刚变（已自动重新获取过一次地址）")
        hints.append("网络或路由器的防火墙拦了入站 IPv6")
        return "两种连接方向都连不上。" + "；".join(tried[-4:]) + "。最可能的原因：" + "；或".join(hints)

    def _note(self, rec: dict, text: str):
        rec["notes"] = (rec["notes"] + [time.strftime("%H:%M:%S ") + text])[-12:]

    def _finish(self, rec: dict, state: str, error: str):
        with self.cond:
            rec["state"], rec["error"], rec["updated"] = state, error, time.time()
            if state == "done":
                rec["bytes"] = rec["size"]
            self.cond.notify_all()
        self._log(rec, state)
        self._pub(rec, force=True)
        brain = getattr(self.gw, "brain", None)
        if brain and rec["who"].startswith("brain"):
            text = (f"文件传输 {rec['id']}（{rec['fromLabel']} → {rec['toLabel']}：{rec['name']}）"
                    + ("完成，两端 SHA256 一致，存为 " + rec["dest"] if state == "done" else f"{STATE_TEXT[state]}：{error}"))
            brain.inbox.put(("event", text, "event"))

    def _log(self, rec: dict, what: str):
        line = {"time": time.strftime("%Y-%m-%d %H:%M:%S"), "id": rec["id"], "event": what, "who": rec["who"],
                "from": rec["from"], "to": rec["to"], "path": rec["path"], "dest": rec["dest"] or rec["destDir"],
                "size": rec["size"], "bytes": rec["bytes"], "route": rec["route"], "error": rec["error"][:300]}
        print(f"[文件传输] {rec['id']} {what}：{rec['who']} {rec['from']}:{rec['path']} → {rec['to']} "
              f"{rec['bytes']}/{rec['size']} {rec['error'][:120]}")
        try:
            with open(self.log_path, "a", encoding="utf-8") as f:
                f.write(json.dumps(line, ensure_ascii=False) + "\n")
        except OSError as e:
            print(f"[文件传输] 写日志失败：{e}")

    def _public(self, rec: dict) -> dict:
        r = {k: v for k, v in rec.items() if k != "cancel"}
        r["stateText"] = STATE_TEXT.get(rec["state"], rec["state"])
        left = max(0, rec["size"] - rec["bytes"])
        speed = rec["rate"] or rec["avg"]
        r["eta"] = left / speed if speed > 1 and rec["state"] == "running" else None
        return r

    def _pub(self, rec: dict, force: bool = False):
        now = time.time()
        if not force and now - self.last_pub.get(rec["id"], 0) < 1.0:
            return
        self.last_pub[rec["id"]] = now
        self.gw.publish("xfer", self._public(rec))
