#!/usr/bin/env bash
set -euo pipefail

cd "$(dirname "$0")"
export PATH="$HOME/.local/bin:$HOME/.cargo/bin:/opt/homebrew/bin:/usr/local/bin:$PATH"

echo "===================================================================="
echo "  云南大学本科生选课助手 - macOS 一键图形界面启动器"
echo "===================================================================="
echo "  启动后将自动开启防休眠并打开浏览器，全程在网页中点鼠标操作。"
echo "  在网页右上角点击「关闭助手」即可安全退出并释放防休眠。"
echo "===================================================================="
echo ""

if ! command -v uv >/dev/null 2>&1; then
  echo "[首次运行] 正在自动安装轻量运行环境管理器 uv（将自动配置 Python 3.12+）..."
  curl -LsSf https://astral.sh/uv/install.sh | sh
  export PATH="$HOME/.local/bin:$HOME/.cargo/bin:$PATH"
fi

if ! command -v uv >/dev/null 2>&1; then
  echo ""
  echo "[错误] 未能自动安装 uv，请检查网络后重试，或访问 https://docs.astral.sh/uv/ 手动安装。"
  read -r -p "按回车键关闭窗口..."
  exit 1
fi

echo "[正在启动] 首次启动会自动同步依赖，完成后浏览器将自动打开网页界面..."
echo ""

set +e
uv run ynu-assist "$@"
EXIT_CODE=$?
set -e

if [ "$EXIT_CODE" -ne 0 ]; then
  echo ""
  echo "[提示] 选课助手异常退出（退出码 $EXIT_CODE），请查看上方错误信息。"
  read -r -p "按回车键关闭窗口..."
  exit "$EXIT_CODE"
fi
