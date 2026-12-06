"""Native Windows ITaskbarList3 COM taskbar progress indicator via ctypes."""

from __future__ import annotations

import os
import sys
import uuid
from typing import Any

from PySide6.QtWidgets import QWidget

TBPF_NOPROGRESS = 0x0
TBPF_INDETERMINATE = 0x1
TBPF_NORMAL = 0x2
TBPF_ERROR = 0x4
TBPF_PAUSED = 0x8

_STATE_MAP = {
    "none": TBPF_NOPROGRESS,
    "indeterminate": TBPF_INDETERMINATE,
    "normal": TBPF_NORMAL,
    "error": TBPF_ERROR,
    "paused": TBPF_PAUSED,
}

_CLSID_TASKBAR_LIST = uuid.UUID("{56FDF344-FD6D-11D0-958A-006097C9A090}")
_IID_ITASKBAR_LIST3 = uuid.UUID("{EA1AFB91-9E28-4B86-90E9-9E9F8A5EEFAF}")


class WindowsTaskbarProgress:
    """Best-effort Windows taskbar progress bridge using ITaskbarList3 (safe no-op off-Windows/offscreen)."""

    def __init__(self) -> None:
        self._ptr: Any = None
        self._vtbl: Any = None
        self._initialized = False
        self._available = False

    @staticmethod
    def is_supported_environment() -> bool:
        if sys.platform != "win32":
            return False
        if os.environ.get("QT_QPA_PLATFORM", "").lower() == "offscreen":
            return False
        return True

    def _ensure_com(self) -> bool:
        if self._initialized:
            return self._available
        self._initialized = True
        if not self.is_supported_environment():
            return False
        try:
            import ctypes

            class _GUID(ctypes.Structure):
                _fields_ = [
                    ("Data1", ctypes.c_ulong),
                    ("Data2", ctypes.c_ushort),
                    ("Data3", ctypes.c_ushort),
                    ("Data4", ctypes.c_ubyte * 8),
                ]

            def _to_guid(u: uuid.UUID) -> _GUID:
                g = _GUID()
                ctypes.memmove(ctypes.byref(g), u.bytes_le, 16)
                return g

            ole32 = ctypes.windll.ole32
            ole32.CoInitializeEx(None, 2)  # COINIT_APARTMENTTHREADED
            clsid = _to_guid(_CLSID_TASKBAR_LIST)
            iid = _to_guid(_IID_ITASKBAR_LIST3)
            ptr = ctypes.c_void_p()
            hr = ole32.CoCreateInstance(
                ctypes.byref(clsid),
                None,
                1,  # CLSCTX_INPROC_SERVER
                ctypes.byref(iid),
                ctypes.byref(ptr),
            )
            if hr != 0 or not ptr.value:
                return False
            vtbl = ctypes.cast(ptr, ctypes.POINTER(ctypes.POINTER(ctypes.c_void_p))).contents
            hr_init = ctypes.WINFUNCTYPE(ctypes.c_long, ctypes.c_void_p)(vtbl[3])
            if hr_init(ptr) != 0:
                self._release_raw(ptr, vtbl)
                return False
            self._ptr = ptr
            self._vtbl = vtbl
            self._available = True
            return True
        except Exception:
            self._available = False
            return False

    @staticmethod
    def _release_raw(ptr: Any, vtbl: Any) -> None:
        try:
            import ctypes

            rel = ctypes.WINFUNCTYPE(ctypes.c_ulong, ctypes.c_void_p)(vtbl[2])
            rel(ptr)
        except Exception:
            pass

    @staticmethod
    def _hwnd_of(widget: QWidget | None) -> int:
        if widget is None:
            return 0
        try:
            return int(widget.winId())
        except Exception:
            return 0

    def set_state(self, widget: QWidget | None, state: str) -> None:
        """Set Windows taskbar progress state: ``none``, ``indeterminate``, ``normal``, ``error``, ``paused``."""
        flags = _STATE_MAP.get(state, TBPF_NOPROGRESS)
        if not self._ensure_com():
            return
        hwnd = self._hwnd_of(widget)
        if not hwnd:
            return
        try:
            import ctypes
            from ctypes import wintypes

            fn = ctypes.WINFUNCTYPE(ctypes.c_long, ctypes.c_void_p, wintypes.HWND, ctypes.c_int)(self._vtbl[10])
            fn(self._ptr, hwnd, flags)
        except Exception:
            pass

    def set_progress(self, widget: QWidget | None, completed: int, total: int) -> None:
        """Update determinate taskbar progress (`completed / total`), clearing when `total <= 0`."""
        if total <= 0:
            self.clear(widget)
            return
        if not self._ensure_com():
            return
        hwnd = self._hwnd_of(widget)
        if not hwnd:
            return
        clamped = max(0, min(int(completed), int(total)))
        try:
            import ctypes
            from ctypes import wintypes

            fn = ctypes.WINFUNCTYPE(
                ctypes.c_long,
                ctypes.c_void_p,
                wintypes.HWND,
                ctypes.c_uint64,
                ctypes.c_uint64,
            )(self._vtbl[9])
            fn(self._ptr, hwnd, clamped, int(total))
        except Exception:
            pass

    def clear(self, widget: QWidget | None) -> None:
        self.set_state(widget, "none")

    def release(self) -> None:
        if self._ptr is not None and self._vtbl is not None:
            self._release_raw(self._ptr, self._vtbl)
        self._ptr = None
        self._vtbl = None
        self._available = False
