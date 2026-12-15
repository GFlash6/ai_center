#!/usr/bin/env python3
"""AI 中控台: watch every local AI agent session in one page and send them tasks.

    python3 center.py              # http://127.0.0.1:8790
    python3 center.py --port 9000 --open
"""
from __future__ import annotations

import argparse
import http.client
import json
import os
import signal
import sys
import threading
import time
import webbrowser

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))

from hub import __version__  # noqa: E402
from hub.api import Api  # noqa: E402
from hub.model import Store  # noqa: E402
from hub.drivers import Drivers  # noqa: E402
from hub.server import Hub, serve  # noqa: E402
from hub.sources import Watcher  # noqa: E402
from hub.uplink import Uplink  # noqa: E402

HERE = os.path.dirname(os.path.abspath(__file__))


def default_data_dir() -> str:
    """The repo keeps its data next to the code; an installed copy (marked by .installed) uses the user's config dir."""
    if os.environ.get("CENTER_DATA_DIR"):
        return os.environ["CENTER_DATA_DIR"]
    if not os.path.exists(os.path.join(HERE, ".installed")):
        return os.path.join(HERE, "data")
    if os.name == "nt":
        return os.path.join(os.environ.get("APPDATA") or os.path.expanduser("~"), "AgentCenter")
    return os.path.join(os.environ.get("XDG_CONFIG_HOME") or os.path.expanduser("~/.config"), "agent-center")


DATA_DIR = default_data_dir()


def load_config() -> dict:
    path = os.path.join(DATA_DIR, "config.json")
    try:
        with open(path, encoding="utf-8") as f:
            return json.load(f)
    except FileNotFoundError:
        return {}
    except ValueError as e:
        sys.exit(f"{path} 不是合法 JSON：{e}")


def already_running(port: int) -> bool:
    """Is a 中控台 already answering on this port?"""
    try:
        conn = http.client.HTTPConnection("127.0.0.1", port, timeout=2)
        conn.request("GET", "/")
        return (conn.getresponse().getheader("Server") or "").startswith("AgentCenter/")
    except OSError:
        return False


def main():
    ap = argparse.ArgumentParser(description="AI 中控台")
    ap.add_argument("--port", type=int, default=int(os.environ.get("CENTER_PORT", 8790)))
    ap.add_argument("--open", action="store_true", help="启动后打开浏览器；已在运行时只打开页面")
    ap.add_argument("--attach", type=float, metavar="秒", help="不自己启动：等已在运行（比如后台服务）的中控台就绪，最多等这么久")
    ap.add_argument("--version", action="version", version=f"AI 中控台 {__version__}")
    args = ap.parse_args()
    sys.stdout.reconfigure(line_buffering=True, errors="replace")
    url = f"http://127.0.0.1:{args.port}"
    if args.attach is not None:
        deadline = time.time() + args.attach
        while not already_running(args.port):
            if time.time() > deadline:
                sys.exit(f"{args.attach:.0f} 秒内没有等到 {url}")
            time.sleep(0.3)
    if already_running(args.port):
        print(f"已在运行：{url}")
        if args.open:
            webbrowser.open(url)
        return

    os.makedirs(DATA_DIR, exist_ok=True)
    config = load_config()
    print(f"AI 中控台 {__version__}　配置目录：{DATA_DIR}")
    store = Store()
    watcher = Watcher(store)
    drivers = Drivers(store, watcher, config, DATA_DIR)

    t0 = time.time()
    watcher.tick()
    print(f"已索引 {len(store.sessions)} 个会话（{time.time() - t0:.1f}s）")
    for agent, info in drivers.available().items():
        print(f"  {info['label']:<12} {'✓ ' + info['bin'] if info['ok'] else '✗ 未找到命令行程序'}")

    api = Api(store, watcher, drivers, config)
    hub = Hub(api, args.port)
    try:
        httpd = serve(hub)
    except OSError as e:
        sys.exit(f"端口 {args.port} 被别的程序占用（{e}）。换一个：--port 9000")
    threading.Thread(target=watcher.run, daemon=True).start()
    if config.get("uplink"):
        up = config["uplink"]
        missing = [k for k in ("url", "node", "token") if not up.get(k)]
        if missing:
            sys.exit(f"{os.path.join(DATA_DIR, 'config.json')} 的 uplink 缺少：{', '.join(missing)}")
        print(f"远程：允许目录 {', '.join(api.allow_dirs)}；最高权限模式 {api.max_mode}")
        Uplink(api, up, DATA_DIR).start()
    print(f"AI 中控台已启动：{url}  （Ctrl+C 退出）")
    if args.open:
        webbrowser.open(url)

    def shutdown(*_):
        drivers.shutdown()
        threading.Thread(target=httpd.shutdown, daemon=True).start()

    signal.signal(signal.SIGTERM, shutdown)
    try:
        httpd.serve_forever()
    except KeyboardInterrupt:
        drivers.shutdown()


if __name__ == "__main__":
    main()
