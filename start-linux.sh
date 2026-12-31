#!/usr/bin/env bash
set -euo pipefail

cd "$(dirname "$0")"
export PATH="$HOME/.local/bin:$HOME/.cargo/bin:/usr/local/bin:$PATH"

echo "===================================================================="
echo "  云南大学本科生选课助手 - Linux 一键图形界面启动器"
echo "===================================================================="
echo "  启动后将自动打开浏览器，全程在网页中操作；点网页「关闭助手」即可退出。"
echo ""

if ! command -v uv >/dev/null 2>&1; then
  echo "[首次运行] 正在自动安装 uv..."
  curl -LsSf https://astral.sh/uv/install.sh | sh
  export PATH="$HOME/.local/bin:$HOME/.cargo/bin:$PATH"
fi

exec uv run ynu-assist "$@"
