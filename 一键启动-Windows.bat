@echo off
chcp 65001 >nul
setlocal EnableExtensions
cd /d "%~dp0"

title 云南大学本科生选课助手

echo ====================================================================
echo   云南大学本科生选课助手 - Windows 一键图形界面启动器
echo ====================================================================
echo   启动后将自动打开浏览器，全程在网页中点鼠标操作，无需敲命令。
echo   在网页右上角点击「关闭助手」即可安全退出，无需手动关黑框。
echo ====================================================================
echo.

set "PATH=%USERPROFILE%\.local\bin;%USERPROFILE%\.cargo\bin;%PATH%"

where uv >nul 2>&1
if errorlevel 1 (
    echo [首次运行] 正在自动安装轻量运行环境管理器 uv（同时自动配置 Python，无需手动装 Python）...
    powershell -NoProfile -ExecutionPolicy Bypass -Command "irm https://astral.sh/uv/install.ps1 | iex"
    set "PATH=%USERPROFILE%\.local\bin;%USERPROFILE%\.cargo\bin;%PATH%"
)

where uv >nul 2>&1
if errorlevel 1 (
    echo.
    echo [错误] 未能自动安装 uv，请检查网络连接后重试，或手动访问 https://docs.astral.sh/uv/ 安装。
    echo.
    pause
    exit /b 1
)

echo [正在启动] 首次启动会自动准备依赖，完成后浏览器将自动打开网页界面...
echo.
uv run ynu-assist %*
set "EXIT_CODE=%ERRORLEVEL%"

if not "%EXIT_CODE%"=="0" (
    echo.
    echo [提示] 选课助手已退出（退出码 %EXIT_CODE%）。如有报错请查看上方提示。
    pause
    exit /b %EXIT_CODE%
)

endlocal
