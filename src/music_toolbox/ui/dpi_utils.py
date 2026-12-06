"""Dynamic devicePixelRatioF() HiDPI utilities for crisp 125% / 150% / 200% Windows rendering."""

from __future__ import annotations

from PySide6.QtCore import QRectF, Qt
from PySide6.QtGui import QColor, QGuiApplication, QPainter, QPainterPath, QPen, QPixmap
from PySide6.QtWidgets import QWidget

from ..image_ops import load_qimage


def effective_dpr(widget: QWidget | None = None) -> float:
    """Return the active display device pixel ratio clamped cleanly to ``[1.0, 4.0]``."""
    ratio = 1.0
    if widget is not None:
        try:
            ratio = float(widget.devicePixelRatioF())
        except Exception:
            ratio = 1.0
    else:
        try:
            screen = QGuiApplication.primaryScreen()
            if screen is not None:
                ratio = float(screen.devicePixelRatio())
        except Exception:
            ratio = 1.0
    return max(1.0, min(4.0, ratio))


def render_hidpi_cover_pixmap(
    raw_bytes: bytes,
    logical_size: int,
    *,
    radius: float = 10.0,
    dpr: float | None = None,
    widget: QWidget | None = None,
) -> QPixmap:
    """Render cover artwork at exact physical HiDPI resolution with antialiased rounded corners."""
    scale = max(1.0, min(4.0, float(dpr))) if dpr is not None else effective_dpr(widget)
    size = max(16, int(logical_size))
    phys = max(16, int(round(size * scale)))

    img = load_qimage(raw_bytes)
    scaled_img = img.scaled(
        phys,
        phys,
        Qt.AspectRatioMode.KeepAspectRatioByExpanding,
        Qt.TransformationMode.SmoothTransformation,
    )
    crop_x = max(0, (scaled_img.width() - phys) // 2)
    crop_y = max(0, (scaled_img.height() - phys) // 2)
    cropped = scaled_img.copy(crop_x, crop_y, phys, phys)

    out = QPixmap(phys, phys)
    out.fill(Qt.GlobalColor.transparent)
    out.setDevicePixelRatio(scale)

    painter = QPainter(out)
    painter.setRenderHint(QPainter.RenderHint.Antialiasing, True)
    painter.setRenderHint(QPainter.RenderHint.SmoothPixmapTransform, True)
    clip = QPainterPath()
    clip.addRoundedRect(0.0, 0.0, float(size), float(size), float(radius), float(radius))
    painter.setClipPath(clip)
    painter.drawImage(QRectF(0.0, 0.0, float(size), float(size)), cropped)
    painter.setClipping(False)
    painter.setPen(QPen(QColor(128, 128, 128, 42), 1.0))
    painter.setBrush(Qt.BrushStyle.NoBrush)
    painter.drawRoundedRect(QRectF(0.5, 0.5, float(size) - 1.0, float(size) - 1.0), float(radius), float(radius))
    painter.end()
    return out
