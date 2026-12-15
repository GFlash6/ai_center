#!/bin/sh
# 不需要 root：装到 ~/.local/share/agent-center，命令是 ~/.local/bin/agent-center
set -eu
SRC=$(dirname "$(readlink -f "$0")")
DEST="${XDG_DATA_HOME:-$HOME/.local/share}/agent-center"
BIN="$HOME/.local/bin/agent-center"

rm -rf "$DEST.new"
mkdir -p "$DEST.new" "$HOME/.local/bin"
cp -a "$SRC/python" "$SRC/app" "$SRC/agent-center" "$SRC/uninstall.sh" "$DEST.new/"
rm -rf "$DEST"
mv "$DEST.new" "$DEST"
ln -sf "$DEST/agent-center" "$BIN"

mkdir -p "$HOME/.config/systemd/user" "$HOME/.local/share/applications"
sed "s|@BIN@|$BIN|" "$SRC/share/agent-center.service" > "$HOME/.config/systemd/user/agent-center.service"
sed "s|@BIN@|$BIN|" "$SRC/share/agent-center.desktop" > "$HOME/.local/share/applications/agent-center.desktop"
command -v systemctl >/dev/null && systemctl --user daemon-reload 2>/dev/null || true

echo "已安装 AI 中控台 $("$BIN" --version | sed 's/.* //') 到 $DEST"
case ":$PATH:" in *":$HOME/.local/bin:"*) ;; *) echo "注意：$HOME/.local/bin 不在 PATH 里，下面的命令请写全路径。";; esac
cat <<MSG

  桌面图标：    启动后台服务并打开页面
  前台运行：    agent-center --open
  后台常驻：    systemctl --user enable --now agent-center
  已在后台跑：  升级后执行 systemctl --user restart agent-center
  配置目录：    ~/.config/agent-center/（config.json、ca.crt 放这里）
  卸载：        $DEST/uninstall.sh
MSG
