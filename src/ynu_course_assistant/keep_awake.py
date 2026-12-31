from __future__ import annotations

import atexit
import contextlib
import ctypes
import logging
import os
import platform
import shutil
import subprocess
import threading
from collections.abc import Callable
from typing import Any

from pydantic import BaseModel, ConfigDict

logger = logging.getLogger(__name__)

_ES_CONTINUOUS = 0x80000000
_ES_SYSTEM_REQUIRED = 0x00000001


class KeepAwakeStatus(BaseModel):
    """Cross-platform OS keep-awake protection state exposed to the Web UI."""

    model_config = ConfigDict(extra="forbid")

    supported: bool
    active: bool
    method: str
    detail: str


class KeepAwakeManager:
    """Manage OS sleep inhibition cleanly without leaving orphan background processes."""

    def __init__(
        self,
        *,
        os_name: str | None = None,
        which: Callable[[str], str | None] = shutil.which,
        popen: Callable[..., Any] = subprocess.Popen,
        win_set_state: Callable[[int], Any] | None = None,
    ) -> None:
        self._os_name = os_name if os_name is not None else platform.system()
        self._which = which
        self._popen = popen
        self._win_set_state = win_set_state
        self._lock = threading.Lock()
        self._proc: Any = None
        self._win_active = False
        self._method = "none"
        self._detail = "未开启自动防休眠"
        self._atexit_registered = False

    def _register_atexit_locked(self) -> None:
        if not self._atexit_registered:
            atexit.register(self.stop)
            self._atexit_registered = True

    def _is_proc_alive_locked(self) -> bool:
        if self._proc is None:
            return False
        poll = getattr(self._proc, "poll", None)
        if callable(poll):
            return poll() is None
        return True

    def _resolve_win_setter(self) -> Callable[[int], Any] | None:
        if self._win_set_state is not None:
            return self._win_set_state
        windll = getattr(ctypes, "windll", None)
        if windll is None:
            return None
        kernel32 = getattr(windll, "kernel32", None)
        if kernel32 is None:
            return None
        return getattr(kernel32, "SetThreadExecutionState", None)

    def _start_darwin_locked(self) -> KeepAwakeStatus:
        if self._is_proc_alive_locked():
            return self._status_locked()
        caffeinate = self._which("caffeinate")
        if not caffeinate:
            self._method = "unavailable"
            self._detail = "未检测到 macOS caffeinate 工具，请在系统设置中关闭自动休眠。"
            return self._status_locked()
        try:
            # `-w <pid>` binds caffeinate's lifetime directly to this process so it
            # exits automatically even if Python terminates abruptly (zero orphans).
            self._proc = self._popen(
                [caffeinate, "-di", "-w", str(os.getpid())],
                stdin=subprocess.DEVNULL,
                stdout=subprocess.DEVNULL,
                stderr=subprocess.DEVNULL,
            )
            self._method = "caffeinate"
            self._detail = "已通过 macOS caffeinate 自动防止系统休眠（随助手退出自动释放）"
            self._register_atexit_locked()
        except OSError as exc:
            logger.warning("Failed to start macOS caffeinate keep-awake: %s", exc)
            self._proc = None
            self._method = "unavailable"
            self._detail = "启动 macOS 自动防休眠失败，请在系统设置中手动关闭休眠。"
        return self._status_locked()

    def _start_windows_locked(self) -> KeepAwakeStatus:
        if self._win_active:
            return self._status_locked()
        setter = self._resolve_win_setter()
        if setter is None:
            self._method = "unavailable"
            self._detail = "无法调用 Windows 电源管理接口，请在系统设置中将睡眠设为从不。"
            return self._status_locked()
        try:
            res = setter(_ES_CONTINUOUS | _ES_SYSTEM_REQUIRED)
            if res == 0:
                self._method = "unavailable"
                self._detail = "Windows 电源接口拒绝请求，请在系统设置中将睡眠设为从不。"
            else:
                self._win_active = True
                self._method = "SetThreadExecutionState"
                self._detail = "已通过 Windows 原生电源接口自动防止系统休眠（退出自动恢复）"
                self._register_atexit_locked()
        except Exception as exc:
            logger.warning("Failed to enable Windows keep-awake: %s", exc)
            self._win_active = False
            self._method = "unavailable"
            self._detail = "启用 Windows 自动防休眠失败，请在电源设置中手动关闭休眠。"
        return self._status_locked()

    def _start_linux_locked(self) -> KeepAwakeStatus:
        if self._is_proc_alive_locked():
            return self._status_locked()
        inhibit = self._which("systemd-inhibit")
        if not inhibit:
            self._method = "unavailable"
            self._detail = "未检测到 systemd-inhibit，请在桌面电源设置中关闭自动休眠。"
            return self._status_locked()
        try:
            self._proc = self._popen(
                [
                    inhibit,
                    "--what=sleep",
                    "--who=ynu-assist",
                    "--why=YNU course monitoring",
                    "sleep",
                    "infinity",
                ],
                stdin=subprocess.DEVNULL,
                stdout=subprocess.DEVNULL,
                stderr=subprocess.DEVNULL,
            )
            self._method = "systemd-inhibit"
            self._detail = "已通过 systemd-inhibit 自动防止系统休眠（退出自动释放）"
            self._register_atexit_locked()
        except OSError as exc:
            logger.warning("Failed to start Linux systemd-inhibit: %s", exc)
            self._proc = None
            self._method = "unavailable"
            self._detail = "启动 Linux 自动防休眠失败，请在桌面设置中关闭休眠。"
        return self._status_locked()

    def _is_supported_locked(self) -> bool:
        if self._os_name == "Darwin":
            return self._which("caffeinate") is not None
        if self._os_name == "Windows":
            return self._resolve_win_setter() is not None
        if self._os_name == "Linux":
            return self._which("systemd-inhibit") is not None
        return False

    def _status_locked(self) -> KeepAwakeStatus:
        active = False
        if self._os_name == "Windows":
            active = self._win_active
        else:
            active = self._is_proc_alive_locked()
            if not active and self._proc is not None:
                self._proc = None
                self._method = "none"
                self._detail = "自动防休眠已停止"

        supported = active or self._is_supported_locked()
        if not active and self._method == "none":
            detail = (
                "可一键开启自动防休眠，无需再开第二个终端"
                if supported
                else "当前系统不支持自动防休眠，请在系统电源设置中关闭自动休眠"
            )
        else:
            detail = self._detail

        return KeepAwakeStatus(
            supported=supported,
            active=active,
            method=self._method if active else "none",
            detail=detail,
        )

    def start(self) -> KeepAwakeStatus:
        """Enable OS keep-awake inhibition idempotently."""
        with self._lock:
            if self._os_name == "Darwin":
                return self._start_darwin_locked()
            if self._os_name == "Windows":
                return self._start_windows_locked()
            if self._os_name == "Linux":
                return self._start_linux_locked()
            self._method = "unavailable"
            self._detail = "当前系统不支持自动防休眠，请在系统电源设置中关闭休眠。"
            return self._status_locked()

    def stop(self) -> KeepAwakeStatus:
        """Release OS keep-awake inhibition cleanly and idempotently."""
        with self._lock:
            proc = self._proc
            self._proc = None
            if proc is not None:
                with contextlib.suppress(Exception):
                    if getattr(proc, "poll", lambda: None)() is None:
                        proc.terminate()
                        try:
                            proc.wait(timeout=1.5)
                        except Exception:
                            proc.kill()
                            with contextlib.suppress(Exception):
                                proc.wait(timeout=1.0)

            if self._win_active:
                setter = self._resolve_win_setter()
                self._win_active = False
                if setter is not None:
                    with contextlib.suppress(Exception):
                        setter(_ES_CONTINUOUS)

            self._method = "none"
            self._detail = "自动防休眠已关闭"
            return self._status_locked()

    def status(self) -> KeepAwakeStatus:
        """Return live keep-awake state."""
        with self._lock:
            return self._status_locked()


__all__ = ["KeepAwakeManager", "KeepAwakeStatus"]
