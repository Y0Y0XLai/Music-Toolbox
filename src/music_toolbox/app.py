"""Application entrypoint for Music Toolbox desktop GUI."""

from __future__ import annotations

import json
import os
import sys
import threading
from pathlib import Path

from PySide6.QtGui import QFont, QIcon, QPixmap
from PySide6.QtWidgets import QApplication, QToolTip

from .config import get_app_root, load_settings, resolve_app_icon_path
from .logging_setup import setup_logging
from .single_instance import SingleInstanceGuard
from .ui.main_window import MainWindow
from .ui.theme import (
    build_app_qss,
    build_qt_palette,
    extract_cover_accent,
    resolve_effective_accent,
    resolve_is_dark,
    resolve_theme_palette,
)
from .ui.win_chrome import bring_window_to_front

_LAST_EXIT_HAD_LINGERING_WORKERS = False
_CACHED_DEFAULT_APP_QSS: str | None = None


def __getattr__(name: str) -> object:
    """Provide legacy `APP_QSS` lazily without paying QSS build cost on app startup."""
    global _CACHED_DEFAULT_APP_QSS
    if name == "APP_QSS":
        if _CACHED_DEFAULT_APP_QSS is None:
            _CACHED_DEFAULT_APP_QSS = build_app_qss(is_dark=False)
        return _CACHED_DEFAULT_APP_QSS
    raise AttributeError(f"module {__name__!r} has no attribute {name!r}")


def exit_process_cleanly(code: int) -> None:
    """Exit desktop process cleanly, falling back to os._exit only if hung background threads survived teardown."""
    for stream in (sys.stdout, sys.stderr):
        try:
            if stream is not None:
                stream.flush()
        except Exception:
            pass
    main_t = threading.main_thread()
    has_non_daemon = any(t is not main_t and t.is_alive() and not t.daemon for t in threading.enumerate())
    if _LAST_EXIT_HAD_LINGERING_WORKERS or has_non_daemon:
        os._exit(int(code))
    raise SystemExit(int(code))


def _parse_smoke_args(args: list[str]) -> tuple[bool, Path | None]:
    smoke = "--smoke-test" in args
    report_path: Path | None = None
    if "--smoke-test-report" in args:
        idx = args.index("--smoke-test-report")
        if idx + 1 < len(args):
            report_path = Path(args[idx + 1])
    else:
        for item in args:
            if item.startswith("--smoke-test-report="):
                report_path = Path(item.split("=", 1)[1])
    return smoke, report_path


def _verify_image_pipeline() -> bool:
    """Verify bundled pure-Qt JPEG/PNG image codecs and QPixmap loading inside frozen builds."""
    try:
        from .image_ops import make_solid_image_bytes, validate_and_probe_image

        jpg_bytes = make_solid_image_bytes(64, 64, (220, 68, 55), fmt="JPEG", quality=90)
        png_bytes = make_solid_image_bytes(64, 64, (220, 68, 55), fmt="PNG")
        jpg_fmt, _, jw, jh = validate_and_probe_image(jpg_bytes)
        png_fmt, _, pw, ph = validate_and_probe_image(png_bytes)
        accent = extract_cover_accent(jpg_bytes, is_dark=False)
        pix = QPixmap()
        return (
            jpg_fmt == "JPEG"
            and png_fmt == "PNG"
            and (jw, jh) == (64, 64)
            and (pw, ph) == (64, 64)
            and accent.startswith("#")
            and pix.loadFromData(jpg_bytes)
            and not pix.isNull()
        )
    except Exception:
        return False


def main(argv: list[str] | None = None) -> int:
    cli_args = list(argv) if argv is not None else list(sys.argv[1:])
    smoke, report_path = _parse_smoke_args(cli_args)
    setup_logging(install_excepthook=not smoke)

    guard: SingleInstanceGuard | None = None
    if not smoke and os.environ.get("QT_QPA_PLATFORM", "").lower() != "offscreen":
        guard = SingleInstanceGuard()
        if not guard.acquire():
            guard.notify_existing()
            return 0

    global _LAST_EXIT_HAD_LINGERING_WORKERS
    _LAST_EXIT_HAD_LINGERING_WORKERS = False
    app: QApplication | None = None
    win: MainWindow | None = None
    try:
        existing = QApplication.instance()
        app = existing if isinstance(existing, QApplication) else QApplication([sys.argv[0]])
        app.setStyle("Fusion")

        app.setApplicationName("Music Toolbox")
        icon_path = resolve_app_icon_path()
        if icon_path is not None:
            app.setWindowIcon(QIcon(str(icon_path)))

        font = QFont("Microsoft JhengHei UI", 9)
        font.setFamilies(["Microsoft JhengHei UI", "Segoe UI"])
        app.setFont(font)

        settings = load_settings()
        is_dark = resolve_is_dark(settings.theme_mode, app, preset=settings.theme_preset)
        initial_accent = resolve_effective_accent(
            is_dark=is_dark,
            preset=settings.theme_preset,
            accent_color=settings.accent_color,
        )
        initial_pal = resolve_theme_palette(
            is_dark=is_dark,
            preset=settings.theme_preset,
            accent_hex=initial_accent,
        )
        qt_pal = build_qt_palette(initial_pal)
        app.setPalette(qt_pal)
        QToolTip.setPalette(qt_pal)

        win = MainWindow(settings=settings)
        if smoke:
            import certifi

            cert_ok = Path(certifi.where()).is_file()
            root_dir = get_app_root()
            img_ok = _verify_image_pipeline()
            win.show()
            app.processEvents()
            win._quit_completely()
            app.processEvents()
            if not cert_ok or not root_dir.is_dir() or not img_ok:
                return 2
            if report_path is not None:
                report_path.parent.mkdir(parents=True, exist_ok=True)
                report_path.write_text(
                    json.dumps(
                        {
                            "ok": True,
                            "app_root": str(root_dir),
                            "output_dir": settings.output_dir,
                            "certifi_exists": cert_ok,
                            "image_pipeline_ok": img_ok,
                        },
                        ensure_ascii=False,
                        indent=2,
                    ),
                    encoding="utf-8",
                )
            print("SMOKE_TEST_OK")
            return 0

        if guard is not None:
            guard.install_wakeup_handler(app, win._restore_from_tray)
        win.show()
        bring_window_to_front(win)
        rc = app.exec()
        _LAST_EXIT_HAD_LINGERING_WORKERS = bool(getattr(win, "_had_lingering_workers", False))
        return rc
    finally:
        if guard is not None:
            guard.release(app)


if __name__ == "__main__":
    exit_process_cleanly(main())
