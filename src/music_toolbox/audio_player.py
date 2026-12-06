"""Ultra-lightweight built-in Windows audio preview player powered by native mfplay.dll."""

from __future__ import annotations

import ctypes
import math
import queue
import sys
import threading
import time
from ctypes import wintypes
from typing import Any

from PySide6.QtCore import QObject, Signal


def format_mmss(seconds: float | None) -> str:
    """Format duration or playback position in seconds as MM:SS."""
    if seconds is None or not math.isfinite(seconds) or seconds < 0:
        return "00:00"
    total_sec = int(seconds)
    mins, secs = divmod(total_sec, 60)
    return f"{mins:02d}:{secs:02d}"


def format_mmss_hundredths(seconds: float | None) -> str:
    """Format duration or playback position in seconds as MM:SS.xx (two decimal places)."""
    if seconds is None or not math.isfinite(seconds) or seconds < 0:
        return "00:00.00"
    total_cs = int(round(seconds * 100.0))
    total_sec, cs = divmod(total_cs, 100)
    mins, secs = divmod(total_sec, 60)
    return f"{mins:02d}:{secs:02d}.{cs:02d}"


def hresult_to_message(hr: int) -> str:
    """Map common Windows Media Foundation HRESULT codes to concise Traditional Chinese messages."""
    code = hr & 0xFFFFFFFF
    if code == 0xC00D36C4:
        return "無法試聽此檔案（格式不支援或 FLAC 封面超過 Windows 4 MB 限制）"
    if code in (0x80072EFD, 0x80072EE7, 0x80072EE2):
        return "無法連線至音訊串流（連結可能已過期或網路中斷）"
    return f"試聽載入失敗 (0x{code:08X})"


if sys.platform == "win32":

    class _GUID(ctypes.Structure):
        _fields_ = [
            ("Data1", wintypes.DWORD),
            ("Data2", wintypes.WORD),
            ("Data3", wintypes.WORD),
            ("Data4", ctypes.c_ubyte * 8),
        ]

    class _PROPVARIANT(ctypes.Structure):
        _fields_ = [
            ("vt", wintypes.WORD),
            ("wReserved1", wintypes.WORD),
            ("wReserved2", wintypes.WORD),
            ("wReserved3", wintypes.WORD),
            ("hVal", ctypes.c_int64),
            ("pad", ctypes.c_int64),
        ]

    class _MSG(ctypes.Structure):
        _fields_ = [
            ("hwnd", wintypes.HWND),
            ("message", wintypes.UINT),
            ("wParam", wintypes.WPARAM),
            ("lParam", wintypes.LPARAM),
            ("time", wintypes.DWORD),
            ("pt", wintypes.POINT),
        ]

    _GUID_NULL = _GUID(0, 0, 0, (ctypes.c_ubyte * 8)(0, 0, 0, 0, 0, 0, 0, 0))
    _VT_I8 = 20

    # IMFPMediaPlayer vtable indices verified against mfplay.h
    _SLOT_RELEASE = 2
    _SLOT_PLAY = 3
    _SLOT_PAUSE = 4
    _SLOT_STOP = 5
    _SLOT_SET_POSITION = 7
    _SLOT_GET_POSITION = 8
    _SLOT_GET_DURATION = 9
    _SLOT_GET_STATE = 13
    _SLOT_SET_VOLUME = 20
    _SLOT_SET_MUTE = 24
    _SLOT_SHUTDOWN = 38

    _MFP_STATE_STOPPED = 1
    _MFP_STATE_PLAYING = 2
    _MFP_STATE_PAUSED = 3


def _vcall(ptr: ctypes.c_void_p, slot: int, restype: Any, argtypes: list[Any], *args: Any) -> Any:
    vtbl = ctypes.cast(ptr, ctypes.POINTER(ctypes.POINTER(ctypes.c_void_p)))[0]
    fn = ctypes.WINFUNCTYPE(restype, ctypes.c_void_p, *argtypes)(vtbl[slot])
    return fn(ptr, *args)


class AudioPreviewPlayer(QObject):
    """Non-blocking audio preview player backed by Windows built-in mfplay.dll on a lazy STA thread."""

    state_changed = Signal(str)  # "stopped" | "loading" | "playing" | "paused"
    position_changed = Signal(float, float)  # pos_sec, dur_sec
    playback_ended = Signal()
    error_occurred = Signal(str)

    _mfplay_lib: Any = None
    _mfplay_checked: bool = False

    def __init__(
        self,
        parent: QObject | None = None,
        *,
        loading_timeout_sec: float = 12.0,
    ) -> None:
        super().__init__(parent)
        self._state = "stopped"
        self._duration_sec = 0.0
        self._volume = 0.8
        self._muted = False
        self._loading_timeout_sec = max(0.1, float(loading_timeout_sec))

        self._lock = threading.Lock()
        self._load_seq = 0
        self._cmd_queue: queue.Queue[tuple[Any, ...]] = queue.Queue()
        self._worker_thread: threading.Thread | None = None

    @classmethod
    def has_audio_output_device(cls) -> bool:
        """Return True when Windows reports at least one active audio output device."""
        if sys.platform != "win32":
            return False
        try:
            winmm = ctypes.windll.winmm
            return int(winmm.waveOutGetNumDevs()) > 0
        except Exception:
            return False

    @classmethod
    def is_available(cls) -> bool:
        """Return True when Windows mfplay.dll is loadable."""
        if sys.platform != "win32":
            return False
        if not cls._mfplay_checked:
            cls._mfplay_checked = True
            try:
                lib = ctypes.windll.LoadLibrary("mfplay.dll")
                lib.MFPCreateMediaPlayer.argtypes = [
                    wintypes.LPCWSTR,
                    wintypes.BOOL,
                    wintypes.DWORD,
                    ctypes.c_void_p,
                    wintypes.HWND,
                    ctypes.POINTER(ctypes.c_void_p),
                ]
                lib.MFPCreateMediaPlayer.restype = ctypes.c_long
                cls._mfplay_lib = lib
            except Exception:
                cls._mfplay_lib = None
        return cls._mfplay_lib is not None

    @property
    def state(self) -> str:
        return self._state

    @property
    def duration_sec(self) -> float:
        return self._duration_sec

    def _ensure_worker(self) -> None:
        if self._worker_thread is not None and self._worker_thread.is_alive():
            return
        self._worker_thread = threading.Thread(
            target=self._worker_loop,
            name="AudioPreviewSTA",
            daemon=True,
        )
        self._worker_thread.start()

    def play(
        self,
        source: str,
        *,
        volume: float | None = None,
        mute: bool = False,
    ) -> None:
        """Load and begin playing a local file path or HTTP(S) audio stream URL."""
        if not source:
            return
        if not self.is_available():
            self.error_occurred.emit("目前環境不支援 Windows 內建試聽")
            return
        if not self.has_audio_output_device():
            with self._lock:
                self._state = "stopped"
            self.error_occurred.emit("找不到可用的音訊輸出裝置，無法試聽")
            self.state_changed.emit("stopped")
            return

        with self._lock:
            self._load_seq += 1
            seq = self._load_seq
            self._duration_sec = 0.0
            if volume is not None:
                self._volume = max(0.0, min(1.0, float(volume)))
            self._muted = bool(mute)
            vol = self._volume
            muted = self._muted
            self._state = "loading"

        self._ensure_worker()
        self.state_changed.emit("loading")
        self._cmd_queue.put(("load", seq, source, vol, muted))

    def pause(self) -> None:
        """Pause current playback if active."""
        with self._lock:
            seq = self._load_seq
        if self._worker_thread is not None and self._worker_thread.is_alive():
            self._cmd_queue.put(("pause", seq))

    def resume(self) -> None:
        """Resume paused playback."""
        with self._lock:
            seq = self._load_seq
        if self._worker_thread is not None and self._worker_thread.is_alive():
            self._cmd_queue.put(("resume", seq))

    def seek(self, seconds: float) -> None:
        """Seek playback position in seconds."""
        pos = max(0.0, float(seconds))
        with self._lock:
            seq = self._load_seq
        if self._worker_thread is not None and self._worker_thread.is_alive():
            self._cmd_queue.put(("seek", seq, pos))

    def set_volume(self, volume: float) -> None:
        """Set playback volume between 0.0 and 1.0."""
        clamped = max(0.0, min(1.0, float(volume)))
        with self._lock:
            self._volume = clamped
            self._muted = False
        if self._worker_thread is not None and self._worker_thread.is_alive():
            self._cmd_queue.put(("volume", clamped, False))

    def stop(self) -> None:
        """Stop playback asynchronously and schedule COM release."""
        with self._lock:
            self._load_seq += 1
            self._state = "stopped"
        if self._worker_thread is not None and self._worker_thread.is_alive():
            self._cmd_queue.put(("stop", None))
        self.state_changed.emit("stopped")
        self.position_changed.emit(0.0, 0.0)

    def stop_sync(self, timeout: float = 2.5) -> None:
        """Stop playback and wait until Windows releases any active local file handle."""
        with self._lock:
            self._load_seq += 1
            self._state = "stopped"
        if self._worker_thread is not None and self._worker_thread.is_alive():
            done = threading.Event()
            self._cmd_queue.put(("stop", done))
            done.wait(timeout=timeout)
        self.state_changed.emit("stopped")
        self.position_changed.emit(0.0, 0.0)

    def close(self) -> None:
        """Shut down active playback and join the background STA thread."""
        if self._worker_thread is None or not self._worker_thread.is_alive():
            return
        self.stop_sync(timeout=1.5)
        self._cmd_queue.put(("quit",))
        self._worker_thread.join(timeout=2.0)
        self._worker_thread = None

    @staticmethod
    def _release_player(player: ctypes.c_void_p) -> None:
        if not player.value:
            return
        try:
            _vcall(player, _SLOT_STOP, ctypes.c_long, [])
        except Exception:
            pass
        try:
            _vcall(player, _SLOT_SHUTDOWN, ctypes.c_long, [])
        except Exception:
            pass
        try:
            _vcall(player, _SLOT_RELEASE, ctypes.c_ulong, [])
        except Exception:
            pass
        player.value = None

    def _worker_loop(self) -> None:
        user32 = ctypes.windll.user32
        ole32 = ctypes.windll.ole32
        mfplay = self._mfplay_lib

        ole32.CoInitializeEx(None, 2)  # COINIT_APARTMENTTHREADED
        player = ctypes.c_void_p()
        msg = _MSG()

        active_seq = 0
        has_started_playing = False
        volume_reapplied = False
        load_started_at = 0.0
        last_emitted_state = "stopped"
        last_poll = 0.0
        last_known_pos = 0.0
        pending_seek_target: float | None = None
        pending_seek_origin = 0.0
        pending_seek_until = 0.0

        try:
            while True:
                while user32.PeekMessageW(ctypes.byref(msg), None, 0, 0, 1):
                    user32.TranslateMessage(ctypes.byref(msg))
                    user32.DispatchMessageW(ctypes.byref(msg))

                handled_cmd = False
                pending_cmds: list[tuple[Any, ...]] = []
                if not player.value:
                    try:
                        pending_cmds.append(self._cmd_queue.get(timeout=0.5))
                    except queue.Empty:
                        continue
                while True:
                    try:
                        pending_cmds.append(self._cmd_queue.get_nowait())
                    except queue.Empty:
                        break

                for cmd in pending_cmds:
                    handled_cmd = True
                    op = cmd[0]

                    if op == "quit":
                        self._release_player(player)
                        return

                    if op == "stop":
                        done_ev: threading.Event | None = cmd[1]
                        self._release_player(player)
                        has_started_playing = False
                        volume_reapplied = False
                        load_started_at = 0.0
                        last_known_pos = 0.0
                        pending_seek_target = None
                        pending_seek_origin = 0.0
                        pending_seek_until = 0.0
                        last_emitted_state = "stopped"
                        if done_ev is not None:
                            done_ev.set()

                    elif op == "load":
                        _, seq, source, vol, muted = cmd
                        self._release_player(player)
                        has_started_playing = False
                        volume_reapplied = False
                        load_started_at = 0.0
                        last_known_pos = 0.0
                        pending_seek_target = None
                        pending_seek_origin = 0.0
                        pending_seek_until = 0.0

                        with self._lock:
                            stale = seq != self._load_seq
                        if stale or mfplay is None:
                            continue

                        new_player = ctypes.c_void_p()
                        hr = mfplay.MFPCreateMediaPlayer(
                            source,
                            True,
                            0,
                            None,
                            None,
                            ctypes.byref(new_player),
                        )

                        with self._lock:
                            cancelled = seq != self._load_seq
                        if cancelled:
                            self._release_player(new_player)
                            continue

                        if hr < 0 or not new_player.value:
                            with self._lock:
                                self._state = "stopped"
                            last_emitted_state = "stopped"
                            self.error_occurred.emit(hresult_to_message(hr))
                            self.state_changed.emit("stopped")
                            self.position_changed.emit(0.0, 0.0)
                            continue

                        player = new_player
                        active_seq = seq
                        load_started_at = time.monotonic()
                        last_emitted_state = "loading"
                        _vcall(player, _SLOT_SET_MUTE, ctypes.c_long, [wintypes.BOOL], bool(muted))
                        _vcall(player, _SLOT_SET_VOLUME, ctypes.c_long, [ctypes.c_float], float(vol))

                    elif op == "pause":
                        if player.value and cmd[1] == active_seq:
                            hr = _vcall(player, _SLOT_PAUSE, ctypes.c_long, [])
                            if hr >= 0:
                                with self._lock:
                                    self._state = "paused"
                                if last_emitted_state != "paused":
                                    last_emitted_state = "paused"
                                    self.state_changed.emit("paused")

                    elif op == "resume":
                        if player.value and cmd[1] == active_seq:
                            hr = _vcall(player, _SLOT_PLAY, ctypes.c_long, [])
                            if hr >= 0:
                                with self._lock:
                                    self._state = "playing"
                                if last_emitted_state != "playing":
                                    last_emitted_state = "playing"
                                    self.state_changed.emit("playing")

                    elif op == "seek":
                        if player.value and cmd[1] == active_seq:
                            target_pos = max(0.0, float(cmd[2]))
                            pv = _PROPVARIANT(vt=_VT_I8, hVal=int(round(target_pos * 1e7)))
                            _vcall(
                                player,
                                _SLOT_SET_POSITION,
                                ctypes.c_long,
                                [ctypes.POINTER(_GUID), ctypes.POINTER(_PROPVARIANT)],
                                ctypes.byref(_GUID_NULL),
                                ctypes.byref(pv),
                            )
                            # IMFPMediaPlayer::SetPosition is async; do not emit stale pre-seek GetPosition()
                            pending_seek_origin = last_known_pos
                            pending_seek_target = target_pos
                            pending_seek_until = time.monotonic() + 1.5
                            last_known_pos = target_pos
                            dur_s = max(self._duration_sec, target_pos)
                            self.position_changed.emit(target_pos, dur_s)

                    elif op == "volume":
                        if player.value:
                            _vcall(player, _SLOT_SET_MUTE, ctypes.c_long, [wintypes.BOOL], bool(cmd[2]))
                            _vcall(player, _SLOT_SET_VOLUME, ctypes.c_long, [ctypes.c_float], float(cmd[1]))

                now = time.monotonic()
                if player.value and (now - last_poll >= 0.08):
                    last_poll = now
                    st = ctypes.c_int(-1)
                    _vcall(player, _SLOT_GET_STATE, ctypes.c_long, [ctypes.POINTER(ctypes.c_int)], ctypes.byref(st))

                    if st.value == _MFP_STATE_PLAYING:
                        has_started_playing = True
                        if not volume_reapplied:
                            volume_reapplied = True
                            with self._lock:
                                vol, muted = self._volume, self._muted
                            _vcall(player, _SLOT_SET_MUTE, ctypes.c_long, [wintypes.BOOL], muted)
                            _vcall(player, _SLOT_SET_VOLUME, ctypes.c_long, [ctypes.c_float], vol)
                        if last_emitted_state != "playing":
                            with self._lock:
                                self._state = "playing"
                            last_emitted_state = "playing"
                            self.state_changed.emit("playing")
                    elif st.value == _MFP_STATE_PAUSED:
                        if last_emitted_state != "paused":
                            with self._lock:
                                self._state = "paused"
                            last_emitted_state = "paused"
                            self.state_changed.emit("paused")
                    elif st.value == _MFP_STATE_STOPPED and has_started_playing:
                        dur_pv = _PROPVARIANT()
                        hr_d = _vcall(
                            player,
                            _SLOT_GET_DURATION,
                            ctypes.c_long,
                            [ctypes.POINTER(_GUID), ctypes.POINTER(_PROPVARIANT)],
                            ctypes.byref(_GUID_NULL),
                            ctypes.byref(dur_pv),
                        )
                        dur_s = (
                            dur_pv.hVal / 1e7
                            if hr_d == 0 and dur_pv.vt in (20, 21) and dur_pv.hVal > 0
                            else self._duration_sec
                        )
                        self._release_player(player)
                        has_started_playing = False
                        volume_reapplied = False
                        load_started_at = 0.0
                        last_known_pos = 0.0
                        pending_seek_target = None
                        pending_seek_origin = 0.0
                        pending_seek_until = 0.0
                        with self._lock:
                            self._state = "stopped"
                        last_emitted_state = "stopped"
                        self.state_changed.emit("stopped")
                        self.position_changed.emit(0.0, max(0.0, dur_s))
                        self.playback_ended.emit()
                        continue
                    elif (
                        not has_started_playing
                        and load_started_at > 0.0
                        and (now - load_started_at >= self._loading_timeout_sec)
                    ):
                        self._release_player(player)
                        has_started_playing = False
                        volume_reapplied = False
                        load_started_at = 0.0
                        with self._lock:
                            self._state = "stopped"
                        last_emitted_state = "stopped"
                        self.error_occurred.emit("試聽載入逾時，請檢查網路連線或確認音訊輸出裝置")
                        self.state_changed.emit("stopped")
                        self.position_changed.emit(0.0, 0.0)
                        continue

                    if st.value in (_MFP_STATE_PLAYING, _MFP_STATE_PAUSED):
                        pos_pv, dur_pv = _PROPVARIANT(), _PROPVARIANT()
                        hr_p = _vcall(
                            player,
                            _SLOT_GET_POSITION,
                            ctypes.c_long,
                            [ctypes.POINTER(_GUID), ctypes.POINTER(_PROPVARIANT)],
                            ctypes.byref(_GUID_NULL),
                            ctypes.byref(pos_pv),
                        )
                        hr_d = _vcall(
                            player,
                            _SLOT_GET_DURATION,
                            ctypes.c_long,
                            [ctypes.POINTER(_GUID), ctypes.POINTER(_PROPVARIANT)],
                            ctypes.byref(_GUID_NULL),
                            ctypes.byref(dur_pv),
                        )
                        pos_s = pos_pv.hVal / 1e7 if hr_p == 0 and pos_pv.vt in (20, 21) else 0.0
                        dur_s = (
                            dur_pv.hVal / 1e7
                            if hr_d == 0 and dur_pv.vt in (20, 21) and dur_pv.hVal > 0
                            else self._duration_sec
                        )
                        if dur_s > 0:
                            self._duration_sec = dur_s
                        if pending_seek_target is not None:
                            dist_target = abs(pos_s - pending_seek_target)
                            jump_span = abs(pending_seek_target - pending_seek_origin)
                            settled = (dist_target <= 0.35) or (dist_target <= 1.0 and jump_span > 1.5)
                            if settled or now >= pending_seek_until:
                                pending_seek_target = None
                                pending_seek_origin = 0.0
                                pending_seek_until = 0.0
                            else:
                                continue
                        last_known_pos = max(0.0, pos_s)
                        self.position_changed.emit(last_known_pos, max(0.0, dur_s))

                if not handled_cmd:
                    time.sleep(0.02)
        finally:
            self._release_player(player)
            ole32.CoUninitialize()
