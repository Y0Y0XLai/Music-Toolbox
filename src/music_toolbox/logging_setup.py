"""Rotating file logging and global uncaught exception diagnostics."""

from __future__ import annotations

import logging
import sys
import threading
from logging.handlers import RotatingFileHandler
from pathlib import Path
from types import TracebackType

from .config import get_app_root

_LOG_FORMAT = "%(asctime)s [%(levelname)s] %(name)s: %(message)s"
_MAX_LOG_BYTES = 2_000_000
_BACKUP_COUNT = 3
_HANDLER_MARKER = "_mtb_rotating_file_handler"
_EXCEPTHOOK_INSTALLED = False


def get_log_dir(app_root: Path | None = None) -> Path:
    """Return the portable application log directory (`<app_root>/logs`)."""
    root = app_root if app_root is not None else get_app_root()
    return root / "logs"


def get_log_file(app_root: Path | None = None) -> Path:
    """Return the active rotating application log file path (`<app_root>/logs/app.log`)."""
    return get_log_dir(app_root) / "app.log"


def setup_logging(
    app_root: Path | None = None,
    *,
    level: int = logging.INFO,
    install_excepthook: bool = True,
) -> Path:
    """Configure rotating file logging under ``logs/app.log`` and optional global crash hooks."""
    log_file = get_log_file(app_root)
    log_file.parent.mkdir(parents=True, exist_ok=True)

    logger = logging.getLogger("music_toolbox")
    logger.setLevel(level)

    resolved_target = str(log_file.resolve())
    for existing in list(logger.handlers):
        if getattr(existing, _HANDLER_MARKER, False):
            if getattr(existing, "baseFilename", None) == resolved_target:
                break
            logger.removeHandler(existing)
            try:
                existing.close()
            except Exception:
                pass
    else:
        handler = RotatingFileHandler(
            log_file,
            maxBytes=_MAX_LOG_BYTES,
            backupCount=_BACKUP_COUNT,
            encoding="utf-8",
        )
        handler.setLevel(level)
        handler.setFormatter(logging.Formatter(_LOG_FORMAT))
        setattr(handler, _HANDLER_MARKER, True)
        logger.addHandler(handler)

    if install_excepthook:
        _install_global_excepthooks()

    return log_file


def _install_global_excepthooks() -> None:
    global _EXCEPTHOOK_INSTALLED
    if _EXCEPTHOOK_INSTALLED:
        return
    _EXCEPTHOOK_INSTALLED = True

    prev_sys_hook = sys.excepthook
    prev_thread_hook = threading.excepthook

    def _sys_excepthook(
        exc_type: type[BaseException],
        exc_value: BaseException,
        exc_tb: TracebackType | None,
    ) -> None:
        if not issubclass(exc_type, KeyboardInterrupt):
            logging.getLogger("music_toolbox.crash").critical(
                "Unhandled exception in main thread",
                exc_info=(exc_type, exc_value, exc_tb),
            )
        prev_sys_hook(exc_type, exc_value, exc_tb)

    def _thread_excepthook(args: threading.ExceptHookArgs) -> None:
        if args.exc_type is not KeyboardInterrupt:
            logging.getLogger("music_toolbox.crash").critical(
                "Unhandled exception in background thread %s",
                getattr(args.thread, "name", "<unknown>"),
                exc_info=(args.exc_type, args.exc_value, args.exc_traceback),
            )
        prev_thread_hook(args)

    sys.excepthook = _sys_excepthook
    threading.excepthook = _thread_excepthook
