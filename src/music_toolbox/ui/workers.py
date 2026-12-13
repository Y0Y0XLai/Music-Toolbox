"""Background QThread worker for non-blocking search, lyric fetch, download, and embedding."""

from __future__ import annotations

import threading
from typing import Any, Callable

from PySide6.QtCore import QThread, Signal


class TaskWorker(QThread):
    """Run a blocking callable in a background thread with progress, status, and cancel support."""

    result_ready = Signal(object)
    error_occurred = Signal(str)
    status_changed = Signal(str)
    progress_changed = Signal(int, int)
    progress_bytes_changed = Signal(object, object)
    item_updated = Signal(int, object)
    speed_changed = Signal(float)

    def __init__(
        self,
        fn: Callable[..., Any],
        *args: Any,
        parent: Any = None,
        **kwargs: Any,
    ) -> None:
        super().__init__(parent)
        self._fn = fn
        self._args = args
        self._kwargs = kwargs
        self.cancel_event = threading.Event()
        self.pause_event = threading.Event()

    def set_kwarg(self, key: str, value: Any) -> None:
        """Bind an additional keyword argument (such as a progress callback) before starting."""
        self._kwargs[key] = value

    @property
    def is_paused(self) -> bool:
        return self.pause_event.is_set()

    def pause(self) -> None:
        if not self.cancel_event.is_set():
            self.pause_event.set()

    def resume(self) -> None:
        self.pause_event.clear()

    def cancel(self) -> None:
        self.cancel_event.set()
        self.pause_event.clear()

    def emit_status(self, message: str) -> None:
        self.status_changed.emit(message)

    def emit_progress(self, current: int, total: int | None) -> None:
        if total and total > 0:
            pct = max(0, min(100, int(current * 100 / total)))
            self.progress_bytes_changed.emit(int(current), int(total))
            self.progress_changed.emit(pct, 100)
        else:
            self.progress_bytes_changed.emit(0, 0)
            self.progress_changed.emit(0, 0)

    def emit_item(self, index: int, item: Any) -> None:
        self.item_updated.emit(index, item)

    def emit_speed(self, bps: float) -> None:
        self.speed_changed.emit(max(0.0, float(bps)))

    def run(self) -> None:
        try:
            res = self._fn(*self._args, **self._kwargs)
            if not self.cancel_event.is_set():
                self.result_ready.emit(res)
        except Exception as exc:
            self.error_occurred.emit(str(exc) or exc.__class__.__name__)
