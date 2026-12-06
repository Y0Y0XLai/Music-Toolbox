"""Lifecycle manager for background TaskWorker threads with non-blocking retirement."""

from __future__ import annotations

from typing import Any, Callable

from PySide6.QtCore import QObject

from .workers import TaskWorker


class WorkerManager:
    """Own active, retired, and update-check QThread workers without UI freezes or QObject leaks."""

    def __init__(self, parent: QObject) -> None:
        self._parent = parent
        self.active_worker: Any = None
        self.update_worker: TaskWorker | None = None
        self.health_worker: TaskWorker | None = None
        self.retired_workers: list[TaskWorker] = []
        self._queue_workers: set[TaskWorker] = set()
        self.job_seq: int = 0
        self._update_seq: int = 0
        self._health_seq: int = 0
        self._queue_job_seq: int | None = None

    def is_busy(self) -> bool:
        return bool(self.active_worker is not None and self.active_worker.isRunning())

    @property
    def is_active_queue_job(self) -> bool:
        """True only while the current active foreground worker is a queue download."""
        return bool(self._queue_job_seq is not None and self.is_busy())

    @property
    def is_queue_busy(self) -> bool:
        if self.is_active_queue_job:
            return True
        return any(w.isRunning() for w in self._queue_workers)

    def _retire_worker(self, worker: Any) -> None:
        if worker is None:
            return
        try:
            worker.cancel()
        except Exception:
            pass
        if isinstance(worker, TaskWorker):
            if worker.isRunning():
                if worker not in self.retired_workers:
                    self.retired_workers.append(worker)
            else:
                worker.deleteLater()

    def _on_worker_finished(self, worker: TaskWorker, seq: int) -> None:
        if self.active_worker is worker:
            self.active_worker = None
        if self._queue_job_seq == seq:
            self._queue_job_seq = None
        self._queue_workers.discard(worker)
        if worker in self.retired_workers:
            self.retired_workers.remove(worker)
        worker.deleteLater()

    def cancel_active(self) -> bool:
        """Cancel the currently running foreground worker without blocking the UI thread."""
        if not self.is_busy():
            return False
        self.job_seq += 1
        self._queue_job_seq = None
        prev = self.active_worker
        self.active_worker = None
        self._retire_worker(prev)
        return True

    def launch(
        self,
        fn: Callable[..., Any],
        *args: Any,
        on_success: Callable[[Any], None],
        on_error: Callable[[str], None],
        on_status: Callable[[str], None] | None = None,
        on_progress: Callable[[int, int], None] | None = None,
        on_item: Callable[[int, Any], None] | None = None,
        on_speed: Callable[[float], None] | None = None,
        bind_status: bool = False,
        bind_progress: bool = False,
        bind_cancel: bool = False,
        bind_item: bool = False,
        bind_speed: bool = False,
        is_queue_job: bool = False,
        **extra_kwargs: Any,
    ) -> tuple[int, TaskWorker]:
        """Cancel and non-blockingly retire any running worker, then start a fresh TaskWorker."""
        if self.active_worker is not None:
            prev = self.active_worker
            self.active_worker = None
            self._retire_worker(prev)

        self.job_seq += 1
        seq = self.job_seq
        self._queue_job_seq = seq if is_queue_job else None

        worker = TaskWorker(fn, *args, parent=self._parent, **extra_kwargs)
        if is_queue_job:
            self._queue_workers.add(worker)
        if bind_status:
            worker.set_kwarg("status_cb", worker.emit_status)
        if bind_progress:
            worker.set_kwarg("progress_cb", worker.emit_progress)
        if bind_cancel:
            worker.set_kwarg("cancel_event", worker.cancel_event)
        if bind_item:
            worker.set_kwarg("item_cb", worker.emit_item)
        if bind_speed:
            worker.set_kwarg("speed_cb", worker.emit_speed)

        if on_status is not None:
            worker.status_changed.connect(lambda msg, s=seq: s == self.job_seq and on_status(msg))
        if on_progress is not None:
            worker.progress_changed.connect(lambda cur, tot, s=seq: s == self.job_seq and on_progress(cur, tot))
        if on_item is not None:
            worker.item_updated.connect(lambda idx, item, s=seq: s == self.job_seq and on_item(idx, item))
        if on_speed is not None:
            worker.speed_changed.connect(lambda bps, s=seq: s == self.job_seq and on_speed(bps))

        def _release_active(w: TaskWorker = worker, s: int = seq) -> None:
            if self.active_worker is w:
                self.active_worker = None
                if w.isRunning() and w not in self.retired_workers:
                    self.retired_workers.append(w)
            if self._queue_job_seq == s:
                self._queue_job_seq = None

        def _handle_success(res: Any, w: TaskWorker = worker, s: int = seq) -> None:
            if s != self.job_seq:
                return
            _release_active(w, s)
            on_success(res)

        def _handle_error(msg: str, w: TaskWorker = worker, s: int = seq) -> None:
            if s != self.job_seq:
                return
            _release_active(w, s)
            on_error(msg)

        worker.result_ready.connect(_handle_success)
        worker.error_occurred.connect(_handle_error)
        worker.finished.connect(lambda w=worker, s=seq: self._on_worker_finished(w, s))

        self.active_worker = worker
        worker.start()
        return seq, worker

    def launch_update_check(
        self,
        fn: Callable[..., Any],
        *args: Any,
        on_success: Callable[[Any], None],
        on_error: Callable[[str], None],
    ) -> TaskWorker | None:
        """Start an isolated update-check worker without interfering with foreground jobs."""
        if self.update_worker is not None and self.update_worker.isRunning():
            return None

        self._update_seq += 1
        seq = self._update_seq
        worker = TaskWorker(fn, *args, parent=self._parent)
        worker.result_ready.connect(lambda res, s=seq: s == self._update_seq and on_success(res))
        worker.error_occurred.connect(lambda msg, s=seq: s == self._update_seq and on_error(msg))

        def _cleanup(w: TaskWorker = worker) -> None:
            if self.update_worker is w:
                self.update_worker = None
            w.deleteLater()

        worker.finished.connect(_cleanup)
        self.update_worker = worker
        worker.start()
        return worker

    def launch_health_check(
        self,
        fn: Callable[..., Any],
        *args: Any,
        on_success: Callable[[Any], None],
        on_error: Callable[[str], None],
    ) -> TaskWorker | None:
        """Start an isolated GD connectivity probe worker independent from update checks and audio jobs."""
        if self.health_worker is not None and self.health_worker.isRunning():
            return None

        self._health_seq += 1
        seq = self._health_seq
        worker = TaskWorker(fn, *args, parent=self._parent)
        worker.set_kwarg("cancel_event", worker.cancel_event)
        worker.result_ready.connect(lambda res, s=seq: s == self._health_seq and on_success(res))
        worker.error_occurred.connect(lambda msg, s=seq: s == self._health_seq and on_error(msg))

        def _cleanup(w: TaskWorker = worker) -> None:
            if self.health_worker is w:
                self.health_worker = None
            w.deleteLater()

        worker.finished.connect(_cleanup)
        self.health_worker = worker
        worker.start()
        return worker

    def shutdown(self, *, active_timeout_ms: int = 1500, retired_timeout_ms: int = 1000) -> bool:
        """Cancel and join all active, update, health, queue, and retired workers cleanly before window teardown."""
        self.job_seq += 1
        self._update_seq += 1
        self._health_seq += 1
        self._queue_job_seq = None

        candidates: list[tuple[Any, int]] = []
        seen: set[int] = set()
        for worker, timeout_ms in (
            [
                (self.active_worker, active_timeout_ms),
                (self.update_worker, retired_timeout_ms),
                (self.health_worker, retired_timeout_ms),
            ]
            + [(w, retired_timeout_ms) for w in list(self._queue_workers)]
            + [(w, retired_timeout_ms) for w in list(self.retired_workers)]
        ):
            if worker is None or id(worker) in seen:
                continue
            seen.add(id(worker))
            candidates.append((worker, timeout_ms))

        # Signal cancellation to all workers first so they wind down concurrently
        for worker, _timeout_ms in candidates:
            try:
                if worker.isRunning():
                    worker.cancel()
            except RuntimeError:
                pass

        all_stopped = True
        for worker, timeout_ms in candidates:
            try:
                if worker.isRunning() and not worker.wait(timeout_ms):
                    all_stopped = False
                    # Detach parent so destroying MainWindow cannot abort Qt on a stuck network QThread
                    if isinstance(worker, TaskWorker):
                        worker.setParent(None)
            except RuntimeError:
                pass

        self.active_worker = None
        self.update_worker = None
        self.health_worker = None
        self.retired_workers.clear()
        self._queue_workers.clear()
        return all_stopped
