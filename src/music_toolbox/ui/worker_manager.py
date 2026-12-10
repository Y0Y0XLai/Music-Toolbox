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
        self.queue_worker: TaskWorker | None = None
        self.update_worker: TaskWorker | None = None
        self.health_worker: TaskWorker | None = None
        self.retired_workers: list[TaskWorker] = []
        self._queue_workers: set[TaskWorker] = set()
        self.job_seq: int = 0
        self._queue_seq: int = 0
        self._update_seq: int = 0
        self._health_seq: int = 0
        self._queue_job_seq: int | None = None

    def is_foreground_busy(self) -> bool:
        return bool(self.active_worker is not None and self.active_worker.isRunning())

    def is_busy(self) -> bool:
        return self.is_foreground_busy() or self.is_active_queue_job

    @property
    def is_active_queue_job(self) -> bool:
        """True while the dedicated queue download worker is actively running."""
        return bool(self.queue_worker is not None and self.queue_worker.isRunning())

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

    def _on_worker_finished(self, worker: TaskWorker, seq: int, *, is_queue: bool = False) -> None:
        if is_queue:
            if self.queue_worker is worker:
                self.queue_worker = None
            if self._queue_job_seq == seq:
                self._queue_job_seq = None
        else:
            if self.active_worker is worker:
                self.active_worker = None
        self._queue_workers.discard(worker)
        if worker in self.retired_workers:
            self.retired_workers.remove(worker)
        worker.deleteLater()

    def cancel_active(self) -> bool:
        """Cancel the currently running foreground worker without disturbing an active queue download."""
        if not self.is_foreground_busy():
            return False
        self.job_seq += 1
        prev = self.active_worker
        self.active_worker = None
        self._retire_worker(prev)
        return True

    def cancel_queue(self) -> bool:
        """Cancel only the running background queue download worker without disturbing foreground search/preview."""
        if not self.is_active_queue_job:
            return False
        self._queue_seq += 1
        self._queue_job_seq = None
        prev = self.queue_worker
        self.queue_worker = None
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
        """Start a foreground or independent background-queue TaskWorker without cross-cancelling the other lane."""
        worker = TaskWorker(fn, *args, parent=self._parent, **extra_kwargs)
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

        if is_queue_job:
            slot_attr, seq_attr = "queue_worker", "_queue_seq"
        else:
            slot_attr, seq_attr = "active_worker", "job_seq"

        prev = getattr(self, slot_attr)
        if prev is not None:
            setattr(self, slot_attr, None)
            self._retire_worker(prev)

        seq = getattr(self, seq_attr) + 1
        setattr(self, seq_attr, seq)
        if is_queue_job:
            self._queue_job_seq = seq
            self._queue_workers.add(worker)

        if on_status is not None:
            worker.status_changed.connect(lambda msg, s=seq: s == getattr(self, seq_attr) and on_status(msg))
        if on_progress is not None:
            worker.progress_changed.connect(
                lambda cur, tot, s=seq: s == getattr(self, seq_attr) and on_progress(cur, tot)
            )
        if on_item is not None:
            worker.item_updated.connect(lambda idx, item, s=seq: s == getattr(self, seq_attr) and on_item(idx, item))
        if on_speed is not None:
            worker.speed_changed.connect(lambda bps, s=seq: s == getattr(self, seq_attr) and on_speed(bps))

        def _release(w: TaskWorker = worker, s: int = seq) -> None:
            if getattr(self, slot_attr) is w:
                setattr(self, slot_attr, None)
                if w.isRunning() and w not in self.retired_workers:
                    self.retired_workers.append(w)
            if is_queue_job and self._queue_job_seq == s:
                self._queue_job_seq = None

        def _handle_ok(res: Any, w: TaskWorker = worker, s: int = seq) -> None:
            if s != getattr(self, seq_attr):
                return
            _release(w, s)
            on_success(res)

        def _handle_err(msg: str, w: TaskWorker = worker, s: int = seq) -> None:
            if s != getattr(self, seq_attr):
                return
            _release(w, s)
            on_error(msg)

        worker.result_ready.connect(_handle_ok)
        worker.error_occurred.connect(_handle_err)
        worker.finished.connect(lambda w=worker, s=seq: self._on_worker_finished(w, s, is_queue=is_queue_job))

        setattr(self, slot_attr, worker)
        worker.start()
        return seq, worker

    def _launch_isolated(
        self,
        slot_attr: str,
        seq_attr: str,
        fn: Callable[..., Any],
        *args: Any,
        on_success: Callable[[Any], None],
        on_error: Callable[[str], None],
        bind_cancel: bool = False,
        **extra_kwargs: Any,
    ) -> TaskWorker | None:
        current = getattr(self, slot_attr)
        if current is not None and current.isRunning():
            return None

        seq = getattr(self, seq_attr) + 1
        setattr(self, seq_attr, seq)
        worker = TaskWorker(fn, *args, parent=self._parent, **extra_kwargs)
        if bind_cancel:
            worker.set_kwarg("cancel_event", worker.cancel_event)
        worker.result_ready.connect(lambda res, s=seq: s == getattr(self, seq_attr) and on_success(res))
        worker.error_occurred.connect(lambda msg, s=seq: s == getattr(self, seq_attr) and on_error(msg))

        def _cleanup(w: TaskWorker = worker) -> None:
            if getattr(self, slot_attr) is w:
                setattr(self, slot_attr, None)
            w.deleteLater()

        worker.finished.connect(_cleanup)
        setattr(self, slot_attr, worker)
        worker.start()
        return worker

    def launch_update_check(
        self,
        fn: Callable[..., Any],
        *args: Any,
        on_success: Callable[[Any], None],
        on_error: Callable[[str], None],
        **extra_kwargs: Any,
    ) -> TaskWorker | None:
        """Start an isolated update-check worker without interfering with foreground jobs."""
        return self._launch_isolated(
            "update_worker",
            "_update_seq",
            fn,
            *args,
            on_success=on_success,
            on_error=on_error,
            **extra_kwargs,
        )

    def launch_health_check(
        self,
        fn: Callable[..., Any],
        *args: Any,
        on_success: Callable[[Any], None],
        on_error: Callable[[str], None],
    ) -> TaskWorker | None:
        """Start an isolated GD connectivity probe worker independent from update checks and audio jobs."""
        return self._launch_isolated(
            "health_worker",
            "_health_seq",
            fn,
            *args,
            on_success=on_success,
            on_error=on_error,
            bind_cancel=True,
        )

    def shutdown(self, *, active_timeout_ms: int = 1500, retired_timeout_ms: int = 1000) -> bool:
        """Cancel and join all active, update, health, queue, and retired workers cleanly before window teardown."""
        self.job_seq += 1
        self._queue_seq += 1
        self._update_seq += 1
        self._health_seq += 1
        self._queue_job_seq = None

        candidates: list[tuple[Any, int]] = []
        seen: set[int] = set()
        for worker, timeout_ms in (
            [
                (self.active_worker, active_timeout_ms),
                (self.queue_worker, active_timeout_ms),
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
        self.queue_worker = None
        self.update_worker = None
        self.health_worker = None
        self.retired_workers.clear()
        self._queue_workers.clear()
        return all_stopped
