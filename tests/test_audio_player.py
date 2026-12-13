"""Tests for zero-dependency Windows native AudioPreviewPlayer (mfplay.dll)."""

from __future__ import annotations

import os
import sys
import time
import wave
from pathlib import Path

os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")

import pytest
from PySide6.QtWidgets import QApplication

from music_toolbox.audio_player import AudioPreviewPlayer, format_mmss_hundredths, hresult_to_message


def _make_silent_wav(path: Path, duration_sec: float = 2.0, sample_rate: int = 44100) -> Path:
    nframes = int(duration_sec * sample_rate)
    with wave.open(str(path), "wb") as wf:
        wf.setnchannels(2)
        wf.setsampwidth(2)
        wf.setframerate(sample_rate)
        wf.writeframes(b"\x00\x00\x00\x00" * nframes)
    return path


def _wait_until(app: QApplication, predicate, timeout_sec: float = 4.0) -> bool:
    deadline = time.monotonic() + timeout_sec
    while time.monotonic() < deadline:
        app.processEvents()
        if predicate():
            return True
        time.sleep(0.03)
    return False


def test_format_mmss_and_hresult_messages() -> None:
    assert format_mmss_hundredths(None) == "00:00.00"
    assert format_mmss_hundredths(-5.0) == "00:00.00"
    assert format_mmss_hundredths(0.0) == "00:00.00"
    assert format_mmss_hundredths(230.4) == "03:50.40"

    assert "4 MB" in hresult_to_message(0xC00D36C4)
    assert "串流" in hresult_to_message(0x80072EFD)
    assert "0x12345678" in hresult_to_message(0x12345678)


def test_audio_preview_player_no_device_and_loading_timeout(monkeypatch) -> None:
    app = QApplication.instance() or QApplication([])

    # 1. Missing audio output device fails fast without getting stuck in "loading"
    monkeypatch.setattr(AudioPreviewPlayer, "is_available", classmethod(lambda cls: True))
    monkeypatch.setattr(AudioPreviewPlayer, "has_audio_output_device", classmethod(lambda cls: False))
    player = AudioPreviewPlayer(loading_timeout_sec=0.3)
    states: list[str] = []
    errors: list[str] = []
    player.state_changed.connect(states.append)
    player.error_occurred.connect(errors.append)
    try:
        player.play("dummy.wav", mute=True)
        app.processEvents()
        assert player.state == "stopped"
        assert errors and "音訊輸出裝置" in errors[0]
        assert "loading" not in states
    finally:
        player.close()

    # 2. Hung loading state times out cleanly and releases COM instead of stalling forever
    if sys.platform == "win32":
        import ctypes
        from music_toolbox import audio_player as ap_mod

        released: list[int] = []

        class _FakeMfplay:
            def MFPCreateMediaPlayer(self, _src, _auto, _opts, _cb, _hwnd, out_ptr):
                out_ptr._obj.value = 0xCAFE
                return 0

        def _fake_vcall(_ptr, slot, _restype, _argtypes, *args):
            if slot == ap_mod._SLOT_GET_STATE and args:
                args[0]._obj.value = 0  # still empty/loading, never transitions to PLAYING
            if slot == ap_mod._SLOT_RELEASE:
                released.append(1)
            return 0

        monkeypatch.setattr(AudioPreviewPlayer, "has_audio_output_device", classmethod(lambda cls: True))
        monkeypatch.setattr(AudioPreviewPlayer, "_mfplay_lib", _FakeMfplay())
        monkeypatch.setattr(ap_mod, "_vcall", _fake_vcall)

        p2 = AudioPreviewPlayer(loading_timeout_sec=0.25)
        st2: list[str] = []
        err2: list[str] = []
        p2.state_changed.connect(st2.append)
        p2.error_occurred.connect(err2.append)
        try:
            p2.play("https://example.invalid/hung.flac", mute=True)
            assert _wait_until(app, lambda: len(err2) >= 1 and p2.state == "stopped", timeout_sec=3.0), (
                f"st2={st2}, err2={err2}"
            )
            assert "逾時" in err2[0]
            assert released
        finally:
            p2.close()


@pytest.mark.skipif(
    sys.platform != "win32"
    or not AudioPreviewPlayer.is_available()
    or not AudioPreviewPlayer.has_audio_output_device(),
    reason="Windows mfplay.dll and an active audio output device are required",
)
def test_audio_preview_player_play_pause_seek_stop_sync_and_unlock(tmp_path: Path) -> None:
    app = QApplication.instance() or QApplication([])
    wav_path = _make_silent_wav(tmp_path / "silence.wav", duration_sec=2.0)

    player = AudioPreviewPlayer()
    states: list[str] = []
    errors: list[str] = []
    positions: list[tuple[float, float]] = []
    player.state_changed.connect(states.append)
    player.error_occurred.connect(errors.append)
    player.position_changed.connect(lambda p, d: positions.append((p, d)))

    try:
        player.play(str(wav_path), volume=0.0, mute=True)
        assert _wait_until(app, lambda: player.state == "playing", timeout_sec=5.0), f"states={states}, errors={errors}"
        assert errors == []

        player.pause()
        assert _wait_until(app, lambda: player.state == "paused", timeout_sec=3.0)

        player.resume()
        assert _wait_until(app, lambda: player.state == "playing", timeout_sec=3.0)

        player.seek(0.5)
        assert _wait_until(app, lambda: any(p >= 0.45 for p, _ in positions), timeout_sec=3.0)

        player.stop_sync()
        app.processEvents()
        assert player.state == "stopped"

        # Ensure Windows file lock is completely released right after stop_sync
        moved = tmp_path / "renamed.wav"
        wav_path.replace(moved)
        assert moved.is_file()

        # Invalid source reports error cleanly and transitions back to stopped
        player.play(str(tmp_path / "missing_file.flac"), mute=True)
        assert _wait_until(app, lambda: len(errors) >= 1 and player.state == "stopped", timeout_sec=4.0)
    finally:
        player.close()
