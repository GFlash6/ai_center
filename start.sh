#!/usr/bin/env bash
# 启动 AI 中控台并打开浏览器。已在运行时只打开页面。
cd "$(dirname "$0")"
PORT="${CENTER_PORT:-8790}"
if curl -s --noproxy '*' -o /dev/null "http://127.0.0.1:$PORT/"; then
  xdg-open "http://127.0.0.1:$PORT/" >/dev/null 2>&1 &
  echo "已在运行：http://127.0.0.1:$PORT/"
else
  exec python3 center.py --port "$PORT" --open
fi
