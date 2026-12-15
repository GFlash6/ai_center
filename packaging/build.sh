#!/usr/bin/env bash
# 打包个人电脑端（节点 center.py），自带 Python，目标电脑不用装 Python。
#
#   packaging/build.sh              # 全部
#   packaging/build.sh linux-x64 linux-arm64 windows
#
# 产物在 dist/：
#   agent-center_<版本>_amd64.deb / _arm64.deb            Debian、Ubuntu、Deepin、麒麟、树莓派 OS 等
#   agent-center-<版本>-linux-x86_64.tar.gz / -aarch64     其他发行版，解压后 ./install.sh（不需要 root）
#   AgentCenter-<版本>-windows-x64-setup.exe               Windows 10/11
#
# 需要：curl、tar、unzip、dpkg-deb。Windows 安装程序用 makensis，本机没有时用 Docker 跑。
set -euo pipefail

ROOT=$(cd "$(dirname "$0")/.." && pwd)
PKG="$ROOT/packaging"
OUT="$ROOT/dist"
CACHE="$ROOT/build/cache"
WORK="$ROOT/build/work"
VERSION=$(sed -n 's/^__version__ = "\(.*\)"/\1/p' "$ROOT/hub/__init__.py")

# 随包的 Python。升级时改这几行；哈希来自 python-build-standalone 的发布页和 python.org 的发布信息。
PY=3.14.11
PBS_TAG=20261208
PBS_SHA_x86_64=93d340a59969c47302e6f8e2a4fd8014d01f83996062dc3c3881a6f57ed86d3e
PBS_SHA_aarch64=21f1164afe6e7c5908b46d4b0759bb6dc7d7bb89fb8f1e5bbcdddfd9cd3adb35
WIN_SHA=52b9775fe08eb7344068fb2ea161482cd78fdccbbe921603271cd60aaaec5964

# 节点用到的模块。网关专用的 gateway / brain / clawbot / wechat 不放进来。
NODE_MODULES="__init__ api drivers filexfer model rpc server sources uplink ws"

fetch() {  # url sha256 -> 缓存里的文件路径
  local url=$1 sha=$2 file="$CACHE/${1##*/}"
  mkdir -p "$CACHE"
  if [ ! -f "$file" ] || ! echo "$sha  $file" | sha256sum -c --status; then
    echo "下载 ${url##*/}" >&2
    curl -fsSL --retry 3 -o "$file.part" "$url"
    echo "$sha  $file.part" | sha256sum -c --status || { echo "校验失败：${url##*/}" >&2; rm -f "$file.part"; exit 1; }
    mv "$file.part" "$file"
  fi
  echo "$file"
}

stage_app() {  # 目标目录：放 center.py、节点模块和网页
  local d=$1/app
  mkdir -p "$d/hub"
  cp "$ROOT/center.py" "$d/"
  for m in $NODE_MODULES; do cp "$ROOT/hub/$m.py" "$d/hub/"; done
  cp -r "$ROOT/web" "$d/web"
  echo "$VERSION" > "$d/.installed"   # 有这个文件时，配置放到用户目录，不放在程序旁边
}

check_imports() {  # 用随包的 Python 跑一次 --version（它在所有 import 之后），确认 app 不缺模块。只能在同架构上跑
  "$1" -I "$2/center.py" --version >/dev/null
}

slim_python() {  # 去掉用不到的部分：图形界面、pip、测试、头文件
  local p=$1 lib
  lib=$(echo "$p"/lib/python3.*)
  rm -rf "$p/include" "$p/share" "$p"/lib/itcl* "$p"/lib/thread* "$p"/lib/tcl* "$p"/lib/tk* "$p"/lib/libtcl* "$p"/lib/libtk* \
         "$lib"/{idlelib,tkinter,turtledemo,ensurepip,test,lib2to3,turtle.py} "$lib"/site-packages/* \
         "$lib"/lib-dynload/_tkinter* "$lib"/config-* \
         "$p"/bin/{pip*,idle*,pydoc*,2to3*,python3*-config}
}

build_linux() {  # x86_64|aarch64
  local arch=$1 debarch sha name dir deb
  case $arch in x86_64) debarch=amd64 sha=$PBS_SHA_x86_64 ;; aarch64) debarch=arm64 sha=$PBS_SHA_aarch64 ;; esac
  local tgz
  tgz=$(fetch "https://github.com/astral-sh/python-build-standalone/releases/download/$PBS_TAG/cpython-$PY+$PBS_TAG-$arch-unknown-linux-gnu-install_only_stripped.tar.gz" "$sha")

  # 程序本体：python/ app/ agent-center
  name="agent-center-$VERSION-linux-$arch"
  dir="$WORK/$name/agent-center"
  rm -rf "$WORK/$name"; mkdir -p "$dir"
  tar -xzf "$tgz" -C "$dir"
  slim_python "$dir/python"
  stage_app "$dir"
  install -m755 "$PKG/linux/agent-center" "$dir/agent-center"
  [ "$arch" = "$(uname -m)" ] && check_imports "$dir/python/bin/python3" "$dir/app"

  # .tar.gz：再带上安装脚本
  install -m755 "$PKG/linux/install.sh" "$PKG/linux/uninstall.sh" "$dir/"
  mkdir -p "$dir/share"
  cp "$PKG/linux/agent-center.service" "$PKG/linux/agent-center.desktop" "$dir/share/"
  tar -czf "$OUT/$name.tar.gz" -C "$WORK/$name" --owner=0 --group=0 agent-center
  echo "  $OUT/$name.tar.gz"

  # .deb：/opt/agent-center，命令 /usr/bin/agent-center，用户服务和桌面图标
  local root="$WORK/deb-$debarch"
  rm -rf "$root"
  mkdir -p "$root/DEBIAN" "$root/opt/agent-center" "$root/usr/bin" "$root/usr/lib/systemd/user" "$root/usr/share/applications"
  cp -a "$dir/python" "$dir/app" "$dir/agent-center" "$root/opt/agent-center/"
  ln -s /opt/agent-center/agent-center "$root/usr/bin/agent-center"
  sed "s|@BIN@|/usr/bin/agent-center|" "$PKG/linux/agent-center.service" > "$root/usr/lib/systemd/user/agent-center.service"
  sed "s|@BIN@|agent-center|" "$PKG/linux/agent-center.desktop" > "$root/usr/share/applications/agent-center.desktop"
  install -m755 "$PKG/linux/postinst" "$root/DEBIAN/postinst"
  cat > "$root/DEBIAN/control" <<EOF
Package: agent-center
Version: $VERSION
Architecture: $debarch
Maintainer: GFlash6
Section: devel
Priority: optional
Installed-Size: $(du -sk "$root" | cut -f1)
Homepage: https://github.com/GFlash6/ai_center
Description: AI 中控台节点
 在一个网页里查看本机所有 AI Agent（Claude Code、Codex、Antigravity）的会话并指挥它们；
 可以连到 VPS 上的网关，用手机和微信远程管理。自带 Python，不依赖系统的 Python。
EOF
  chmod -R u+rwX,go+rX,go-w "$root"
  deb="$OUT/agent-center_${VERSION}_$debarch.deb"
  dpkg-deb --root-owner-group -Zxz --build "$root" "$deb" >/dev/null
  echo "  $deb"
}

build_windows() {
  local zip dir src kb
  zip=$(fetch "https://www.python.org/ftp/python/$PY/python-$PY-embed-amd64.zip" "$WIN_SHA")
  dir="$WORK/windows"
  src="$dir/AgentCenter"
  rm -rf "$dir"; mkdir -p "$src/python"
  unzip -q "$zip" -d "$src/python"
  # 复制一份改名的 python.exe：任务管理器里认得出，升级和卸载时也只结束它
  cp "$src/python/python.exe" "$src/python/AgentCenter.exe"
  stage_app "$src"
  kb=$(du -sk "$src" | cut -f1)

  local out="AgentCenter-$VERSION-windows-x64-setup.exe"
  local args=(-V2 -DVERSION="$VERSION" -DSIZE_KB="$kb" -DOUTFILE="$out")
  if command -v makensis >/dev/null; then
    cp "$PKG/windows/installer.nsi" "$dir/"
    (cd "$dir" && makensis "${args[@]}" -DSRC=AgentCenter installer.nsi)
  else
    command -v docker >/dev/null || { echo "需要 makensis 或 Docker 才能做 Windows 安装程序" >&2; exit 1; }
    docker image inspect agent-center-nsis >/dev/null 2>&1 || docker build -q -t agent-center-nsis - >/dev/null <<'EOF'
FROM debian:bookworm-slim
RUN apt-get update && apt-get install -y --no-install-recommends nsis && rm -rf /var/lib/apt/lists/*
EOF
    cp "$PKG/windows/installer.nsi" "$dir/"
    docker run --rm -u "$(id -u):$(id -g)" -v "$dir:/w" -w /w agent-center-nsis \
      makensis "${args[@]}" -DSRC=AgentCenter installer.nsi
  fi
  mv "$dir/$out" "$OUT/$out"
  echo "  $OUT/$out"
}

targets=("$@")
[ ${#targets[@]} -eq 0 ] && targets=(linux-x64 linux-arm64 windows)
mkdir -p "$OUT" "$WORK"
echo "AI 中控台 $VERSION，Python $PY"
for t in "${targets[@]}"; do
  case $t in
    linux-x64) build_linux x86_64 ;;
    linux-arm64) build_linux aarch64 ;;
    windows) build_windows ;;
    *) echo "不认识的目标：$t（可选 linux-x64 linux-arm64 windows）" >&2; exit 2 ;;
  esac
done
