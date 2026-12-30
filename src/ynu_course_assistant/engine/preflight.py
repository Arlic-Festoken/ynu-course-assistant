from __future__ import annotations

import platform
from datetime import datetime
from typing import Literal

from pydantic import BaseModel

from ynu_course_assistant.config import AppConfig
from ynu_course_assistant.protocol.client import YnuApiClient


class PreflightReport(BaseModel):
    """Environment, reachability, clock-sync, and safety-guidance preflight report."""

    os_name: str
    os_version: str
    python_version: str
    local_time_iso: str
    target_base_url: str
    reachable: bool
    http_status: int | None
    latency_ms: float
    clock_offset_ms: int
    detail: str
    mode: Literal["real", "mock"]
    network_exposure: Literal["local", "lan", "lan_readonly"]
    keep_awake_tip: str
    keep_awake_command: str | None
    warnings: list[str]
    ready_for_login: bool


def _detect_os_info() -> tuple[str, str, str, str | None]:
    raw_system = platform.system()
    if raw_system == "Darwin":
        os_name = "macOS"
        os_version = platform.mac_ver()[0] or platform.release()
        keep_awake_command: str | None = "caffeinate -di"
        keep_awake_tip = (
            "为防止系统休眠或息屏导致监控中断，请在另一个终端运行 `caffeinate -di` "
            "或在系统设置中关闭自动休眠。"
            " / Run `caffeinate -di` in another terminal to prevent macOS idle sleep "
            "while monitoring."
        )
    elif raw_system == "Windows":
        os_name = "Windows"
        os_version = platform.release() or platform.version()
        keep_awake_command = None
        keep_awake_tip = (
            "请在 Windows 设置 -> 系统 -> 电源与电池 中将「睡眠」设为从不"
            "（或启用 PowerToys Awake），以防监控期间系统休眠中断。"
            " / Disable idle sleep in Windows Power & Battery settings (or use PowerToys Awake) "
            "while monitoring."
        )
    elif raw_system == "Linux":
        os_name = "Linux"
        os_version = platform.release() or platform.version()
        keep_awake_command = (
            "systemd-inhibit --what=sleep --who=ynu-assist "
            "--why='YNU course monitoring' sleep infinity"
        )
        keep_awake_tip = (
            "为防止系统自动挂起中断监控，请运行 "
            "`systemd-inhibit --what=sleep --who=ynu-assist --why='YNU course monitoring' "
            "sleep infinity` 或关闭桌面自动休眠。"
            " / Use `systemd-inhibit --what=sleep ...` or disable desktop suspend while monitoring."
        )
    else:
        os_name = raw_system or "Unknown"
        os_version = platform.release() or platform.version()
        keep_awake_command = None
        keep_awake_tip = (
            "请关闭系统自动休眠以防监控中断。"
            " / Disable automatic system sleep while monitoring."
        )

    return (os_name, os_version, keep_awake_tip, keep_awake_command)


def _resolve_network_exposure(
    config: AppConfig,
) -> Literal["local", "lan", "lan_readonly"]:
    if config.lan_readonly:
        return "lan_readonly"
    if config.lan:
        return "lan"
    return "local"


def _build_warnings(
    config: AppConfig,
    *,
    reachable: bool,
    target_base_url: str,
) -> list[str]:
    warnings: list[str] = [
        (
            "单会话防互踢提醒 / Single-session anti-kickout reminder: "
            "助手登录期间请勿在其他浏览器或设备同时登录教务选课系统，"
            "否则当前会话会被踢出失效。"
        ),
        (
            "合规提醒 / Add-only & manual-CAPTCHA compliance: "
            "本助手严格仅加选不退课 (add-only, never drops enrolled courses)，"
            "验证码仅支持人工手动输入 (manual CAPTCHA only)，并执行礼貌限速。"
        ),
    ]

    if config.lan:
        warnings.append(
            "局域网安全警告 / Private Wi-Fi & hotspot warning: "
            "当前已开启局域网 HTTP 访问，请仅在可信的私人 Wi-Fi 或个人手机热点下使用，"
            "切勿在公共校园网或开放 Wi-Fi 环境下暴露服务。"
        )

    if config.lan_readonly:
        warnings.append(
            "局域网只读模式说明 / LAN read-only mode: "
            "非本机局域网客户端（如手机或平板）仅允许只读查看状态与监控列表，"
            "所有写操作（登录、增删改监控、启停监控、手动选课）仅允许来自 127.0.0.1 / localhost。"
        )

    if not reachable:
        warnings.append(
            f"校园网 / VPN 排查建议 / Campus network & VPN troubleshooting: "
            f"当前无法连通 {target_base_url}。请检查是否已连接云南大学校园网或 YNU VPN/WebVPN，"
            "确认教务选课系统处于开放时段、本地代理/DNS/防火墙未拦截连接，"
            "或先使用 --mock 模式进行离线演练。"
        )

    return warnings


async def run_preflight(config: AppConfig, client: YnuApiClient) -> PreflightReport:
    """Inspect local OS/runtime settings and probe upstream YNU reachability."""
    os_name, os_version, keep_awake_tip, keep_awake_command = _detect_os_info()
    target_base_url = client.base_url
    reachable, http_status, latency_ms, clock_offset_ms, probe_detail = (
        await client.probe_reachability()
    )

    detail = (
        probe_detail
        if reachable
        else (
            f"{probe_detail}. Please check YNU campus network / VPN connectivity "
            f"and verify that {target_base_url} is open."
        )
    )

    mode: Literal["real", "mock"] = "mock" if config.mock else "real"
    network_exposure = _resolve_network_exposure(config)
    warnings = _build_warnings(
        config,
        reachable=reachable,
        target_base_url=target_base_url,
    )

    return PreflightReport(
        os_name=os_name,
        os_version=os_version,
        python_version=platform.python_version(),
        local_time_iso=datetime.now().astimezone().isoformat(timespec="seconds"),
        target_base_url=target_base_url,
        reachable=reachable,
        http_status=http_status,
        latency_ms=latency_ms,
        clock_offset_ms=clock_offset_ms,
        detail=detail,
        mode=mode,
        network_exposure=network_exposure,
        keep_awake_tip=keep_awake_tip,
        keep_awake_command=keep_awake_command,
        warnings=warnings,
        ready_for_login=reachable,
    )
