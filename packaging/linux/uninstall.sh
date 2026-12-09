#!/bin/sh
# 卸载 AI 中控台（保留 ~/.config/agent-center 里的配置和附件）
set -eu
if command -v systemctl >/dev/null; then
  systemctl --user disable --now agent-center 2>/dev/null || true
fi
rm -f "$HOME/.config/systemd/user/agent-center.service" "$HOME/.local/share/applications/agent-center.desktop"
command -v systemctl >/dev/null && systemctl --user daemon-reload 2>/dev/null || true
[ "$(readlink "$HOME/.local/bin/agent-center" 2>/dev/null)" = "${XDG_DATA_HOME:-$HOME/.local/share}/agent-center/agent-center" ] && rm -f "$HOME/.local/bin/agent-center"
rm -rf "${XDG_DATA_HOME:-$HOME/.local/share}/agent-center"
echo "已卸载。配置还在 ~/.config/agent-center/，不需要可以手动删除。"
