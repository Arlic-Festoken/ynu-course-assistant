from __future__ import annotations

import argparse
import contextlib
import platform
import socket
import threading
import webbrowser
from pathlib import Path
from types import FrameType
from typing import Any

import uvicorn

from ynu_course_assistant.config import AppConfig
from ynu_course_assistant.engine.notifier import EventBus
from ynu_course_assistant.web.app import create_app
from ynu_course_assistant.web.security import is_loopback_ip


def build_parser() -> argparse.ArgumentParser:
    """Build the CLI argument parser for `ynu-assist`."""
    parser = argparse.ArgumentParser(
        prog="ynu-assist",
        description="云南大学本科生选课助手（合规加选、人工验证码、礼貌限速）",
    )
    parser.add_argument(
        "--host",
        type=str,
        default=None,
        help="监听地址（默认 127.0.0.1；开启 --lan / --lan-readonly 时默认 0.0.0.0）",
    )
    parser.add_argument(
        "--port",
        type=int,
        default=None,
        help="本地 Web 服务端口（默认 8765，也可通过 YNU_ASSIST_PORT 配置）",
    )
    parser.add_argument(
        "--lan",
        action="store_true",
        default=False,
        help="启用局域网访问模式（强制一次性 6 位 PIN 认证，仅限私人 Wi-Fi 或个人热点）",
    )
    parser.add_argument(
        "--lan-readonly",
        action="store_true",
        default=False,
        help="启用局域网只读模式（非本机设备需 PIN 认证且仅允许查看，禁止远程登录或写操作）",
    )
    parser.add_argument(
        "--no-browser",
        action="store_true",
        default=False,
        help="启动后不自动打开系统默认浏览器",
    )
    parser.add_argument(
        "--mock",
        action="store_true",
        default=False,
        help="启用本地离线模拟教务系统演练模式（不连接真实教务服务器）",
    )
    parser.add_argument(
        "--base-url",
        type=str,
        default=None,
        help="目标教务选课系统地址（默认 https://xk.ynu.edu.cn）",
    )
    parser.add_argument(
        "--data-dir",
        type=Path,
        default=None,
        help="本地数据与状态存储目录（默认 ./data）",
    )
    return parser


def detect_lan_ipv4() -> str:
    """Best-effort local LAN IPv4 detection without sending any network packets."""
    try:
        with socket.socket(socket.AF_INET, socket.SOCK_DGRAM) as sock:
            sock.connect(("8.8.8.8", 80))
            ip = str(sock.getsockname()[0]).strip()
            if ip and ip != "0.0.0.0":
                return ip
    except OSError:
        pass
    return "127.0.0.1"


def _keep_awake_hint(os_name: str) -> str:
    if os_name == "Darwin":
        return "macOS 防休眠：建议在另一终端运行 `caffeinate -di`，防止息屏休眠导致监控中断。"
    if os_name == "Windows":
        return "Windows 防休眠：请在「电源与电池」设置中关闭自动睡眠（或启用 PowerToys Awake）。"
    if os_name == "Linux":
        return (
            "Linux 防休眠：可运行 "
            "`systemd-inhibit --what=sleep --who=ynu-assist sleep infinity` 防止系统挂起。"
        )
    return "防休眠提示：监控期间请关闭系统自动休眠，以免后台轮询中断。"


def _resolve_local_url(config: AppConfig) -> str:
    if config.host in {"0.0.0.0", "::", ""}:
        return f"http://127.0.0.1:{config.port}"
    if ":" in config.host and not config.host.startswith("["):
        host_display = f"[{config.host}]"
    else:
        host_display = config.host
    return f"http://{host_display}:{config.port}"


def format_startup_banner(
    config: AppConfig,
    *,
    lan_pin: str | None = None,
    lan_ip: str | None = None,
    os_name: str | None = None,
) -> str:
    """Render the Chinese CLI startup banner with URLs, warnings, and LAN PIN (if enabled)."""
    resolved_os = os_name if os_name is not None else platform.system()
    local_url = _resolve_local_url(config)

    lines: list[str] = [
        "=" * 68,
        "  云南大学本科生选课助手 (YNU Course Assistant)",
        "=" * 68,
        f"  本机访问地址: {local_url}",
    ]

    if config.mock:
        lines.append("  运行模式    : 离线模拟演练模式 (--mock，不会请求真实教务系统)")
    else:
        lines.append(f"  教务目标地址: {config.base_url}")

    if config.lan or config.lan_readonly:
        resolved_lan_ip = lan_ip or detect_lan_ipv4()
        lan_url = f"http://{resolved_lan_ip}:{config.port}"
        mode_label = (
            "局域网只读模式 (--lan-readonly，非本机仅可查看，登录与写操作须在本机 127.0.0.1 执行)"
            if config.lan_readonly
            else "局域网访问模式 (--lan，非本机须验证一次性 PIN)"
        )
        lines.extend(
            [
                f"  网络模式    : {mode_label}",
                f"  局域网地址  : {lan_url}",
            ]
        )
        if lan_pin:
            lines.append(f"  本次访问 PIN: {lan_pin}  （仅在本终端显示，重启服务后自动失效）")
        lines.append(
            "  [安全警告] 局域网访问采用本地 HTTP，请仅在可信的私人 Wi-Fi 或个人手机热点下使用，"
            "切勿在公共校园网或开放 Wi-Fi 中开启！"
        )
    else:
        lines.append("  网络模式    : 仅本机回环访问 (127.0.0.1，已启用 Host 防 DNS 重绑定保护)")

    lines.extend(
        [
            "-" * 68,
            f"  {_keep_awake_hint(resolved_os)}",
            (
                "  单会话提醒  : 登录期间请勿在其他浏览器或设备同时登录教务选课系统，"
                "否则会话会被互踢失效。"
            ),
            (
                "  合规声明    : 本助手严格仅加选不退课、验证码人工手动输入、"
                "全局礼貌限速（>= 2.0s/请求）。"
            ),
            "=" * 68,
        ]
    )
    return "\n".join(lines)


def _is_loopback_bind_host(host: str) -> bool:
    cleaned = host.strip().lower()
    if cleaned.startswith("[") and cleaned.endswith("]"):
        cleaned = cleaned[1:-1]
    if cleaned == "testclient":
        return False
    return is_loopback_ip(cleaned)


class GracefulUvicornServer(uvicorn.Server):
    """Uvicorn server that closes the SSE EventBus immediately on exit signal."""

    def __init__(self, config: uvicorn.Config, event_bus: EventBus) -> None:
        super().__init__(config)
        self._event_bus = event_bus

    def handle_exit(self, sig: int, frame: FrameType | None) -> None:
        super().handle_exit(sig, frame)
        with contextlib.suppress(Exception):
            self._event_bus.close()


def config_from_args(args: argparse.Namespace) -> AppConfig:
    """Construct a validated AppConfig from parsed CLI arguments."""
    kwargs: dict[str, Any] = {}
    if args.port is not None:
        kwargs["port"] = args.port
    if args.lan or args.lan_readonly:
        kwargs["lan"] = True
    if args.lan_readonly:
        kwargs["lan_readonly"] = True
    if args.mock:
        kwargs["mock"] = True
    if args.host is not None:
        kwargs["host"] = args.host
    if args.base_url is not None:
        kwargs["base_url"] = args.base_url
    if args.data_dir is not None:
        kwargs["data_dir"] = args.data_dir

    config = AppConfig(**kwargs)
    if config.lan and args.host is None and config.host == "127.0.0.1":
        config = config.model_copy(update={"host": "0.0.0.0"})

    if not config.lan and not _is_loopback_bind_host(config.host):
        raise ValueError(
            f"非本机监听地址 ({config.host!r}) 必须显式启用局域网保护模式，"
            "请同时传入 --lan 或 --lan-readonly。"
        )
    return config


def _is_port_in_use(host: str, port: int) -> bool:
    """Quick non-intrusive check whether a local TCP listener already occupies `port`."""
    probe_host = "127.0.0.1" if host in {"0.0.0.0", "", "::"} else host
    try:
        with socket.create_connection((probe_host, port), timeout=0.25):
            return True
    except OSError:
        return False


def main(argv: list[str] | None = None) -> None:
    """CLI entrypoint for launching the YNU Course Assistant web server."""
    parser = build_parser()
    args = parser.parse_args(argv)
    try:
        config = config_from_args(args)
    except ValueError as exc:
        parser.error(str(exc))

    local_url = _resolve_local_url(config)
    if _is_port_in_use(config.host, config.port):
        print(
            f"[提示] 端口 {config.port} 已有服务在运行（可能已打开过一次选课助手）。\n"
            f"       正在为你直接打开网页界面：{local_url}",
            flush=True,
        )
        if not args.no_browser:
            with contextlib.suppress(Exception):
                webbrowser.open(local_url)
        return

    lan_ip = detect_lan_ipv4() if config.lan else None
    lan_url = f"http://{lan_ip}:{config.port}" if (config.lan and lan_ip) else None

    app = create_app(
        config,
        enable_keep_awake=True,
        local_url=local_url,
        lan_url=lan_url,
    )
    runtime = app.state.runtime
    lan_pin = runtime.security.pin

    print(
        format_startup_banner(config, lan_pin=lan_pin, lan_ip=lan_ip),
        flush=True,
    )

    browser_timer: threading.Timer | None = None
    if not args.no_browser:
        browser_timer = threading.Timer(0.8, webbrowser.open, args=(local_url,))
        browser_timer.daemon = True
        browser_timer.start()

    uvicorn_config = uvicorn.Config(
        app,
        host=config.host,
        port=config.port,
        log_level="warning",
        proxy_headers=False,
        timeout_graceful_shutdown=3,
    )
    server = GracefulUvicornServer(uvicorn_config, runtime.event_bus)

    def _trigger_web_shutdown() -> None:
        server.should_exit = True
        with contextlib.suppress(Exception):
            runtime.event_bus.close()

    runtime.shutdown_callback = _trigger_web_shutdown

    try:
        server.run()
    finally:
        runtime.keep_awake.stop()
        if browser_timer is not None:
            browser_timer.cancel()


__all__ = [
    "GracefulUvicornServer",
    "build_parser",
    "config_from_args",
    "detect_lan_ipv4",
    "format_startup_banner",
    "main",
]
