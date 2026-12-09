#!/usr/bin/env python3
"""AI 中控台: watch every local AI agent session in one page and send them tasks.

    python3 center.py              # http://127.0.0.1:8790
    python3 center.py --port 9000 --open
"""
from __future__ import annotations

import argparse
import json
import os
import signal
import sys
import threading
import time
import webbrowser

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))

from hub.api import Api  # noqa: E402
from hub.model import Store  # noqa: E402
from hub.drivers import Drivers  # noqa: E402
from hub.server import Hub, serve  # noqa: E402
from hub.sources import Watcher  # noqa: E402
from hub.uplink import Uplink  # noqa: E402

DATA_DIR = os.environ.get("CENTER_DATA_DIR") or os.path.join(os.path.dirname(os.path.abspath(__file__)), "data")


def load_config() -> dict:
    path = os.path.join(DATA_DIR, "config.json")
    try:
        with open(path, encoding="utf-8") as f:
            return json.load(f)
    except FileNotFoundError:
        return {}
    except ValueError as e:
        sys.exit(f"data/config.json 不是合法 JSON：{e}")


def main():
    ap = argparse.ArgumentParser(description="AI 中控台")
    ap.add_argument("--port", type=int, default=int(os.environ.get("CENTER_PORT", 8790)))
    ap.add_argument("--open", action="store_true", help="启动后打开浏览器")
    args = ap.parse_args()
    sys.stdout.reconfigure(line_buffering=True, errors="replace")

    os.makedirs(DATA_DIR, exist_ok=True)
    config = load_config()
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
    httpd = serve(hub)
    threading.Thread(target=watcher.run, daemon=True).start()
    if config.get("uplink"):
        up = config["uplink"]
        missing = [k for k in ("url", "node", "token") if not up.get(k)]
        if missing:
            sys.exit(f"data/config.json 的 uplink 缺少：{', '.join(missing)}")
        print(f"远程：允许目录 {', '.join(api.allow_dirs)}；最高权限模式 {api.max_mode}")
        Uplink(api, up, DATA_DIR).start()
    url = f"http://127.0.0.1:{args.port}"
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
