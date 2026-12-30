from __future__ import annotations

import platform
from datetime import datetime
from typing import Literal

from pydantic import BaseModel

from ynu_course_assistant.config import AppConfig
from ynu_course_assistant.protocol.client import YnuApiClient

NetworkExposure = Literal["local", "lan", "lan_readonly"]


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
    network_exposure: NetworkExposure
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


def _resolve_network_exposure(config: AppConfig) -> NetworkExposure:
    if config.lan_readonly:
        return "lan_readonly"
    if config.lan:
        return "lan"
    return "local"


def _build_readiness_guidance(
    *,
    reachable: bool,
    http_status: int | None,
    probe_detail: str,
    target_base_url: str,
) -> tuple[str, str | None]:
    """Return (detail, troubleshooting_warning) for the probe outcome."""
    ready_for_login = reachable and http_status is not None and 200 <= http_status < 400
    if ready_for_login:
        return (probe_detail, None)

    if not reachable:
        if http_status is None:
            detail = (
                f"{probe_detail}。无法连接 {target_base_url}，"
                "请检查云南大学校园网或 YNU VPN/WebVPN 连接及代理/DNS 设置。"
            )
        else:
            detail = (
                f"教务选课系统返回服务端错误 (HTTP {http_status})，当前暂不可登录。"
                f"请稍后重试并确认系统处于开放时段 ({target_base_url})。"
            )
        warning = (
            f"校园网 / VPN 排查建议 / Campus network & VPN troubleshooting: "
            f"当前无法连通 {target_base_url}（{probe_detail}）。"
            "请检查是否已连接云南大学校园网或 YNU VPN/WebVPN，"
            "确认教务选课系统处于开放时段、本地代理/DNS/防火墙未拦截连接，"
            "或先使用 --mock 模式进行离线演练。"
        )
        return (detail, warning)

    if http_status == 403:
        detail = (
            f"访问被拒绝 (HTTP 403)：当前网络可能未接入云南大学校园网/VPN，"
            f"或触发了教务系统 WAF 访问限制 ({target_base_url})，暂不可登录。"
        )
        warning = (
            f"访问受限 / WAF 排查建议 (HTTP 403) / Campus network, VPN & WAF troubleshooting: "
            f"探测 {target_base_url} 返回 HTTP 403，通常表示校外网络未连接校园网/YNU VPN/WebVPN，"
            "或触发了防火墙/WAF 限制。请切换至校园网或连接 YNU VPN 后重试，并避免高频刷新。"
        )
        return (detail, warning)

    if http_status == 429:
        detail = (
            f"请求触发限流 (HTTP 429)：教务系统 WAF 正在限制当前网络请求频率 "
            f"({target_base_url})，请稍候再试。"
        )
        warning = (
            f"限流 / WAF 排查建议 (HTTP 429) / Rate-limit & WAF troubleshooting: "
            f"探测 {target_base_url} 返回 HTTP 429（请求过于频繁）。"
            "请暂停 1-2 分钟后重试，避免多端并发刷新，并检查校园网/VPN 网络环境。"
        )
        return (detail, warning)

    if http_status == 404:
        detail = (
            f"目标选课入口不存在 (HTTP 404)：请检查 base_url ({target_base_url}) "
            "配置是否正确，或确认教务选课路径是否变更。"
        )
        warning = (
            f"地址配置排查建议 (HTTP 404) / base_url troubleshooting: "
            f"探测 {target_base_url} 返回 HTTP 404（页面不存在）。"
            "请检查 base_url 配置是否正确（云南大学默认地址为 https://xk.ynu.edu.cn），"
            "或确认当前选课系统入口路径是否已调整。"
        )
        return (detail, warning)

    detail = (
        f"教务选课系统返回异常状态 (HTTP {http_status})，当前未就绪登录 ({target_base_url})。"
        "请检查 base_url 配置与校园网/VPN 连接。"
    )
    warning = (
        f"登录前置异常 (HTTP {http_status}) / Preflight troubleshooting: "
        f"探测 {target_base_url} 返回 HTTP {http_status}。"
        "请检查 base_url 配置、校园网/YNU VPN 连接以及教务系统开放状态后重试。"
    )
    return (detail, warning)


def _build_warnings(
    *,
    network_exposure: NetworkExposure,
    troubleshooting_warning: str | None,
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

    if network_exposure != "local":
        warnings.append(
            "局域网安全警告 / Private Wi-Fi & hotspot warning: "
            "当前已开启局域网 HTTP 访问，请仅在可信的私人 Wi-Fi 或个人手机热点下使用，"
            "切勿在公共校园网或开放 Wi-Fi 环境下暴露服务。"
        )

    if network_exposure == "lan_readonly":
        warnings.append(
            "局域网只读模式说明 / LAN read-only mode: "
            "非本机局域网客户端（如手机或平板）仅允许只读查看状态与监控列表，"
            "所有写操作（登录、增删改监控、启停监控、手动选课）仅允许来自 127.0.0.1 / localhost。"
        )

    if troubleshooting_warning is not None:
        warnings.append(troubleshooting_warning)

    return warnings


async def run_preflight(config: AppConfig, client: YnuApiClient) -> PreflightReport:
    """Inspect local OS/runtime settings and probe upstream YNU reachability."""
    os_name, os_version, keep_awake_tip, keep_awake_command = _detect_os_info()
    target_base_url = client.base_url
    reachable, http_status, latency_ms, clock_offset_ms, probe_detail = (
        await client.probe_reachability()
    )

    ready_for_login = reachable and http_status is not None and 200 <= http_status < 400
    detail, troubleshooting_warning = _build_readiness_guidance(
        reachable=reachable,
        http_status=http_status,
        probe_detail=probe_detail,
        target_base_url=target_base_url,
    )

    mode: Literal["real", "mock"] = "mock" if config.mock else "real"
    network_exposure = _resolve_network_exposure(config)
    warnings = _build_warnings(
        network_exposure=network_exposure,
        troubleshooting_warning=troubleshooting_warning,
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
        ready_for_login=ready_for_login,
    )
