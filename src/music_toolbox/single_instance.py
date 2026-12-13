"""Single-instance mutex and Win32 broadcast wakeup guard (no QtNetwork dependency)."""

from __future__ import annotations

import ctypes
import sys
import time
from ctypes import wintypes
from typing import TYPE_CHECKING, Any, Callable

if TYPE_CHECKING:
    from PySide6.QtWidgets import QApplication

DEFAULT_INSTANCE_KEY = "MusicToolbox.SingleInstance"
ERROR_ALREADY_EXISTS = 183
HWND_BROADCAST = 0xFFFF
ASFW_ANY = 0xFFFFFFFF


def _kernel32() -> Any:
    k32 = ctypes.WinDLL("kernel32", use_last_error=True)
    k32.CreateMutexW.argtypes = [ctypes.c_void_p, wintypes.BOOL, wintypes.LPCWSTR]
    k32.CreateMutexW.restype = wintypes.HANDLE
    k32.CloseHandle.argtypes = [wintypes.HANDLE]
    k32.CloseHandle.restype = wintypes.BOOL
    return k32


def _user32() -> Any:
    u32 = ctypes.WinDLL("user32", use_last_error=True)
    u32.RegisterWindowMessageW.argtypes = [wintypes.LPCWSTR]
    u32.RegisterWindowMessageW.restype = wintypes.UINT
    u32.AllowSetForegroundWindow.argtypes = [wintypes.DWORD]
    u32.AllowSetForegroundWindow.restype = wintypes.BOOL
    u32.PostMessageW.argtypes = [wintypes.HWND, wintypes.UINT, wintypes.WPARAM, wintypes.LPARAM]
    u32.PostMessageW.restype = wintypes.BOOL
    return u32


def _make_wakeup_event_filter(msg_id: int, on_wakeup: Callable[[], None]) -> Any:
    from PySide6.QtCore import QAbstractNativeEventFilter, QTimer

    class _WakeupEventFilter(QAbstractNativeEventFilter):
        """Listen for the registered Win32 wakeup message and coalesce rapid bursts."""

        def __init__(self) -> None:
            super().__init__()
            self._msg_id = int(msg_id)
            self._on_wakeup = on_wakeup
            self._pending = False
            self._last_dispatch = 0.0

        def _dispatch(self) -> None:
            self._pending = False
            self._on_wakeup()

        def nativeEventFilter(self, event_type: Any, message: Any) -> tuple[bool, int]:
            if bytes(event_type) == b"windows_generic_MSG":
                try:
                    msg = wintypes.MSG.from_address(int(message))
                    if int(msg.message) == self._msg_id:
                        now = time.monotonic()
                        if not self._pending and (now - self._last_dispatch) >= 0.2:
                            self._pending = True
                            self._last_dispatch = now
                            QTimer.singleShot(0, self._dispatch)
                        return True, 0
                except Exception:
                    return False, 0
            return False, 0

    return _WakeupEventFilter()


class SingleInstanceGuard:
    """Enforce single running desktop instance via Windows named mutex and broadcast wakeup."""

    def __init__(self, key: str = DEFAULT_INSTANCE_KEY) -> None:
        self.key = key
        self._handle: int | None = None
        self._msg_id: int = 0
        self._event_filter: Any = None

    @property
    def mutex_name(self) -> str:
        return f"Local\\{self.key}"

    @property
    def message_name(self) -> str:
        return f"{self.key}.Wakeup"

    @property
    def msg_id(self) -> int:
        return self._msg_id

    def acquire(self) -> bool:
        """Acquire the named mutex; return False cleanly when another instance owns it."""
        if sys.platform != "win32":
            return True
        if self._handle is not None:
            return True
        k32 = _kernel32()
        u32 = _user32()
        handle = k32.CreateMutexW(None, False, self.mutex_name)
        err = ctypes.get_last_error()
        self._msg_id = int(u32.RegisterWindowMessageW(self.message_name))
        if not handle:
            return False
        if err == ERROR_ALREADY_EXISTS:
            k32.CloseHandle(handle)
            self._handle = None
            return False
        self._handle = int(handle)
        return True

    def notify_existing(self) -> bool:
        """Wake the active instance and yield Windows foreground focus permission."""
        if sys.platform != "win32" or not self._msg_id:
            return False
        u32 = _user32()
        u32.AllowSetForegroundWindow(ASFW_ANY)
        return bool(u32.PostMessageW(HWND_BROADCAST, self._msg_id, 0, 0))

    def install_wakeup_handler(self, app: QApplication, on_wakeup: Callable[[], None]) -> None:
        """Install native event filter on `app` to raise MainWindow on duplicate launch."""
        if sys.platform != "win32" or not self._msg_id:
            return
        if self._event_filter is not None:
            app.removeNativeEventFilter(self._event_filter)
        self._event_filter = _make_wakeup_event_filter(self._msg_id, on_wakeup)
        app.installNativeEventFilter(self._event_filter)

    def release(self, app: QApplication | None = None) -> None:
        """Remove native event filter and close the owned mutex handle."""
        if self._event_filter is not None:
            if app is not None:
                try:
                    app.removeNativeEventFilter(self._event_filter)
                except Exception:
                    pass
            self._event_filter = None
        if sys.platform == "win32" and self._handle:
            try:
                _kernel32().CloseHandle(self._handle)
            except Exception:
                pass
            self._handle = None
