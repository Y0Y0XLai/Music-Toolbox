"""Windows DWM titlebar theme and non-sticky foreground raise helpers."""

from __future__ import annotations

import os
import sys
from typing import Any

from PySide6.QtCore import Qt
from PySide6.QtWidgets import QWidget

DWMWA_USE_IMMERSIVE_DARK_MODE_PRE20H1 = 19
DWMWA_USE_IMMERSIVE_DARK_MODE = 20
DWMWA_BORDER_COLOR = 34
DWMWA_CAPTION_COLOR = 35
DWMWA_TEXT_COLOR = 36

SW_RESTORE = 9
GWL_EXSTYLE = -20
WS_EX_TOPMOST = 0x00000008
SWP_NOSIZE = 0x0001
SWP_NOMOVE = 0x0002
SWP_SHOWWINDOW = 0x0040
HWND_TOPMOST = -1
HWND_NOTOPMOST = -2


def _hex_to_colorref(hex_color: str) -> int | None:
    cleaned = (hex_color or "").strip().lstrip("#")
    if len(cleaned) != 6:
        return None
    try:
        r = int(cleaned[0:2], 16)
        g = int(cleaned[2:4], 16)
        b = int(cleaned[4:6], 16)
    except ValueError:
        return None
    return (b << 16) | (g << 8) | r


def apply_windows_titlebar_theme(
    widget: QWidget,
    *,
    is_dark: bool,
    caption_hex: str | None = None,
    text_hex: str | None = None,
    border_hex: str | None = None,
) -> None:
    """Sync native Windows 10/11 window titlebar dark flag and caption color with the app theme."""
    if sys.platform != "win32":
        return
    if os.environ.get("QT_QPA_PLATFORM", "").lower() == "offscreen":
        return
    try:
        hwnd = int(widget.winId())
    except Exception:
        return
    if not hwnd:
        return

    try:
        import ctypes
        from ctypes import byref, c_int, sizeof

        dwmapi = ctypes.windll.dwmapi
        dark_val = c_int(1 if is_dark else 0)
        hr = dwmapi.DwmSetWindowAttribute(
            hwnd,
            DWMWA_USE_IMMERSIVE_DARK_MODE,
            byref(dark_val),
            sizeof(dark_val),
        )
        if hr != 0:
            dwmapi.DwmSetWindowAttribute(
                hwnd,
                DWMWA_USE_IMMERSIVE_DARK_MODE_PRE20H1,
                byref(dark_val),
                sizeof(dark_val),
            )

        win_ver = sys.getwindowsversion()
        if win_ver.build >= 22000:
            for attr, hex_val in (
                (DWMWA_CAPTION_COLOR, caption_hex),
                (DWMWA_TEXT_COLOR, text_hex),
                (DWMWA_BORDER_COLOR, border_hex),
            ):
                cref = _hex_to_colorref(hex_val or "")
                if cref is not None:
                    cval = c_int(cref)
                    dwmapi.DwmSetWindowAttribute(hwnd, attr, byref(cval), sizeof(cval))
    except Exception:
        return


def _win32_user32() -> Any:
    import ctypes
    from ctypes import wintypes

    user32 = ctypes.WinDLL("user32", use_last_error=True)
    user32.IsIconic.argtypes = [wintypes.HWND]
    user32.IsIconic.restype = wintypes.BOOL
    user32.ShowWindow.argtypes = [wintypes.HWND, ctypes.c_int]
    user32.ShowWindow.restype = wintypes.BOOL
    user32.GetForegroundWindow.argtypes = []
    user32.GetForegroundWindow.restype = wintypes.HWND
    user32.GetWindowThreadProcessId.argtypes = [wintypes.HWND, ctypes.POINTER(wintypes.DWORD)]
    user32.GetWindowThreadProcessId.restype = wintypes.DWORD
    user32.AttachThreadInput.argtypes = [wintypes.DWORD, wintypes.DWORD, wintypes.BOOL]
    user32.AttachThreadInput.restype = wintypes.BOOL
    user32.SetWindowPos.argtypes = [
        wintypes.HWND,
        wintypes.HWND,
        ctypes.c_int,
        ctypes.c_int,
        ctypes.c_int,
        ctypes.c_int,
        wintypes.UINT,
    ]
    user32.SetWindowPos.restype = wintypes.BOOL
    user32.BringWindowToTop.argtypes = [wintypes.HWND]
    user32.BringWindowToTop.restype = wintypes.BOOL
    user32.SetForegroundWindow.argtypes = [wintypes.HWND]
    user32.SetForegroundWindow.restype = wintypes.BOOL
    user32.GetWindowLongW.argtypes = [wintypes.HWND, ctypes.c_int]
    user32.GetWindowLongW.restype = ctypes.c_long
    return user32


def is_window_topmost(widget: QWidget) -> bool:
    """Return True only when the native Windows HWND holds WS_EX_TOPMOST."""
    if sys.platform != "win32":
        return False
    if os.environ.get("QT_QPA_PLATFORM", "").lower() == "offscreen":
        return False
    try:
        hwnd = int(widget.winId())
        if not hwnd:
            return False
        user32 = _win32_user32()
        return bool(user32.GetWindowLongW(hwnd, GWL_EXSTYLE) & WS_EX_TOPMOST)
    except Exception:
        return False


def bring_window_to_front(widget: QWidget) -> None:
    """Restore a hidden/minimized window and raise it above other windows without sticky Topmost."""
    if widget.isMinimized():
        if widget.windowState() & Qt.WindowState.WindowMaximized:
            widget.showMaximized()
        else:
            widget.showNormal()
    elif not widget.isVisible():
        widget.show()

    widget.raise_()
    widget.activateWindow()

    if sys.platform != "win32":
        return
    if os.environ.get("QT_QPA_PLATFORM", "").lower() == "offscreen":
        return

    try:
        import ctypes
        from ctypes import wintypes

        hwnd = int(widget.winId())
        if not hwnd:
            return

        user32 = _win32_user32()
        kernel32 = ctypes.WinDLL("kernel32", use_last_error=True)
        kernel32.GetCurrentThreadId.argtypes = []
        kernel32.GetCurrentThreadId.restype = wintypes.DWORD

        if user32.IsIconic(hwnd):
            user32.ShowWindow(hwnd, SW_RESTORE)

        fg_hwnd = user32.GetForegroundWindow()
        cur_tid = kernel32.GetCurrentThreadId()
        fg_tid = user32.GetWindowThreadProcessId(fg_hwnd, None) if fg_hwnd else 0
        attached = False
        if fg_tid and fg_tid != cur_tid:
            attached = bool(user32.AttachThreadInput(cur_tid, fg_tid, True))
        try:
            swp_flags = SWP_NOMOVE | SWP_NOSIZE | SWP_SHOWWINDOW
            try:
                user32.SetWindowPos(hwnd, ctypes.c_void_p(HWND_TOPMOST), 0, 0, 0, 0, swp_flags)
            finally:
                user32.SetWindowPos(hwnd, ctypes.c_void_p(HWND_NOTOPMOST), 0, 0, 0, 0, swp_flags)
            user32.BringWindowToTop(hwnd)
            user32.SetForegroundWindow(hwnd)
        finally:
            if attached:
                user32.AttachThreadInput(cur_tid, fg_tid, False)
    except Exception:
        return


def trim_process_working_set() -> bool:
    """Ask Windows to trim idle resident RAM pages for this process (safe no-op off-Windows/offscreen)."""
    if sys.platform != "win32":
        return False
    if os.environ.get("QT_QPA_PLATFORM", "").lower() == "offscreen":
        return False
    try:
        import ctypes
        from ctypes import wintypes

        kernel32 = ctypes.WinDLL("kernel32", use_last_error=True)
        kernel32.GetCurrentProcess.argtypes = []
        kernel32.GetCurrentProcess.restype = wintypes.HANDLE
        handle = kernel32.GetCurrentProcess()
        trim_sentinel = ctypes.c_size_t(-1)

        if hasattr(kernel32, "SetProcessWorkingSetSizeEx"):
            kernel32.SetProcessWorkingSetSizeEx.argtypes = [
                wintypes.HANDLE,
                ctypes.c_size_t,
                ctypes.c_size_t,
                wintypes.DWORD,
            ]
            kernel32.SetProcessWorkingSetSizeEx.restype = wintypes.BOOL
            if kernel32.SetProcessWorkingSetSizeEx(handle, trim_sentinel, trim_sentinel, 0):
                return True

        kernel32.SetProcessWorkingSetSize.argtypes = [
            wintypes.HANDLE,
            ctypes.c_size_t,
            ctypes.c_size_t,
        ]
        kernel32.SetProcessWorkingSetSize.restype = wintypes.BOOL
        return bool(kernel32.SetProcessWorkingSetSize(handle, trim_sentinel, trim_sentinel))
    except Exception:
        return False
