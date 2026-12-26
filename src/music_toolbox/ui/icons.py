"""Zero-dependency vector icon factory rendered purely with QPainter."""

from __future__ import annotations

import math
from functools import lru_cache
from pathlib import Path

from PySide6.QtCore import QPointF, QRectF, QSize, Qt
from PySide6.QtGui import QColor, QFont, QIcon, QPainter, QPainterPath, QPen, QPixmap

from .theme import accent_fg_hex


def _pen(color_hex: str, width: float = 1.65) -> QPen:
    pen = QPen(QColor(color_hex))
    pen.setWidthF(width)
    pen.setCapStyle(Qt.PenCapStyle.RoundCap)
    pen.setJoinStyle(Qt.PenJoinStyle.RoundJoin)
    return pen


def _draw_glyph(p: QPainter, name: str, color_hex: str) -> None:
    p.setPen(_pen(color_hex))
    p.setBrush(Qt.BrushStyle.NoBrush)

    if name == "search":
        p.drawEllipse(QRectF(4.0, 4.0, 12.0, 12.0))
        p.drawLine(QPointF(14.5, 14.5), QPointF(20.0, 20.0))

    elif name == "music":
        p.drawEllipse(QRectF(4.0, 15.0, 4.8, 4.2))
        p.drawEllipse(QRectF(14.0, 13.5, 4.8, 4.2))
        p.drawLine(QPointF(8.8, 17.0), QPointF(8.8, 5.5))
        p.drawLine(QPointF(18.8, 15.5), QPointF(18.8, 4.0))
        p.drawLine(QPointF(8.8, 5.5), QPointF(18.8, 4.0))

    elif name == "folder":
        path = QPainterPath()
        path.moveTo(3.0, 6.5)
        path.lineTo(9.0, 6.5)
        path.lineTo(11.0, 8.5)
        path.lineTo(21.0, 8.5)
        path.lineTo(21.0, 18.5)
        path.lineTo(3.0, 18.5)
        path.closeSubpath()
        p.drawPath(path)

    elif name == "folder_open":
        path = QPainterPath()
        path.moveTo(3.0, 6.0)
        path.lineTo(8.5, 6.0)
        path.lineTo(10.5, 8.0)
        path.lineTo(19.5, 8.0)
        path.lineTo(19.5, 11.0)
        p.drawPath(path)
        poly = QPainterPath()
        poly.moveTo(3.0, 18.5)
        poly.lineTo(5.2, 11.0)
        poly.lineTo(21.5, 11.0)
        poly.lineTo(19.3, 18.5)
        poly.closeSubpath()
        p.drawPath(poly)

    elif name == "download":
        p.drawLine(QPointF(12.0, 4.0), QPointF(12.0, 15.0))
        p.drawLine(QPointF(8.0, 11.0), QPointF(12.0, 15.2))
        p.drawLine(QPointF(16.0, 11.0), QPointF(12.0, 15.2))
        path = QPainterPath()
        path.moveTo(4.0, 15.5)
        path.lineTo(4.0, 19.5)
        path.lineTo(20.0, 19.5)
        path.lineTo(20.0, 15.5)
        p.drawPath(path)

    elif name == "sidebar":
        p.drawRoundedRect(QRectF(3.5, 4.5, 17.0, 15.0), 2.5, 2.5)
        p.drawLine(QPointF(9.5, 4.5), QPointF(9.5, 19.5))

    elif name == "settings":
        cx, cy = 12.0, 12.0
        r_in, r_out = 6.2, 8.9
        teeth = 8
        path = QPainterPath()
        for i in range(teeth):
            base = (2.0 * math.pi * i) / teeth
            pts = (
                (r_in, base - 0.26),
                (r_out, base - 0.15),
                (r_out, base + 0.15),
                (r_in, base + 0.26),
            )
            for idx, (rad, ang) in enumerate(pts):
                px = cx + rad * math.cos(ang)
                py = cy + rad * math.sin(ang)
                if i == 0 and idx == 0:
                    path.moveTo(px, py)
                else:
                    path.lineTo(px, py)
        path.closeSubpath()
        p.drawPath(path)
        p.drawEllipse(QPointF(cx, cy), 3.1, 3.1)

    elif name == "plus":
        p.drawLine(QPointF(12.0, 5.0), QPointF(12.0, 19.0))
        p.drawLine(QPointF(5.0, 12.0), QPointF(19.0, 12.0))

    elif name == "play":
        path = QPainterPath()
        path.moveTo(7.5, 5.5)
        path.lineTo(18.5, 12.0)
        path.lineTo(7.5, 18.5)
        path.closeSubpath()
        p.setBrush(QColor(color_hex))
        p.drawPath(path)

    elif name == "pause":
        p.setPen(Qt.PenStyle.NoPen)
        p.setBrush(QColor(color_hex))
        p.drawRoundedRect(QRectF(7.2, 5.5, 3.2, 13.0), 1.2, 1.2)
        p.drawRoundedRect(QRectF(13.6, 5.5, 3.2, 13.0), 1.2, 1.2)

    elif name == "stop":
        p.setBrush(QColor(color_hex))
        p.drawRoundedRect(QRectF(6.5, 6.5, 11.0, 11.0), 1.8, 1.8)

    elif name == "refresh":
        p.drawArc(QRectF(4.5, 4.5, 15.0, 15.0), 35 * 16, 285 * 16)
        p.drawLine(QPointF(16.5, 5.0), QPointF(19.5, 8.2))
        p.drawLine(QPointF(19.5, 8.2), QPointF(15.8, 9.2))

    elif name == "trash":
        p.drawLine(QPointF(4.5, 6.5), QPointF(19.5, 6.5))
        p.drawLine(QPointF(9.5, 6.5), QPointF(9.5, 4.2))
        p.drawLine(QPointF(14.5, 6.5), QPointF(14.5, 4.2))
        p.drawLine(QPointF(9.5, 4.2), QPointF(14.5, 4.2))
        p.drawRoundedRect(QRectF(6.5, 6.5, 11.0, 13.0), 1.5, 1.5)
        p.drawLine(QPointF(10.0, 10.0), QPointF(10.0, 16.0))
        p.drawLine(QPointF(14.0, 10.0), QPointF(14.0, 16.0))

    elif name == "broom":
        p.drawLine(QPointF(19.0, 4.5), QPointF(12.2, 11.3))
        p.drawLine(QPointF(9.5, 8.8), QPointF(15.2, 14.5))
        path = QPainterPath()
        path.moveTo(9.5, 8.8)
        path.lineTo(4.5, 14.8)
        path.lineTo(9.2, 19.5)
        path.lineTo(15.2, 14.5)
        p.drawPath(path)
        p.drawLine(QPointF(6.8, 17.2), QPointF(9.4, 14.6))

    elif name == "check":
        p.drawLine(QPointF(5.0, 12.5), QPointF(9.8, 17.2))
        p.drawLine(QPointF(9.8, 17.2), QPointF(19.0, 7.2))

    elif name == "copy":
        p.drawRoundedRect(QRectF(8.5, 8.5, 11.0, 11.0), 2.0, 2.0)
        path = QPainterPath()
        path.moveTo(6.0, 15.5)
        path.lineTo(4.5, 15.5)
        path.lineTo(4.5, 4.5)
        path.lineTo(15.5, 4.5)
        path.lineTo(15.5, 6.0)
        p.drawPath(path)

    elif name == "info":
        p.drawEllipse(QRectF(3.5, 3.5, 17.0, 17.0))
        p.drawLine(QPointF(12.0, 11.0), QPointF(12.0, 16.5))
        p.drawPoint(QPointF(12.0, 8.0))

    elif name == "keyboard":
        p.drawRoundedRect(QRectF(3.0, 6.0, 18.0, 12.0), 2.2, 2.2)
        for x in (6.5, 9.5, 12.5, 15.5, 17.5):
            p.drawPoint(QPointF(x, 10.0))
        p.drawLine(QPointF(7.5, 14.2), QPointF(16.5, 14.2))

    elif name == "palette":
        p.drawEllipse(QRectF(4.0, 4.0, 16.0, 16.0))
        for cx, cy in ((9.0, 9.0), (14.5, 8.8), (8.8, 14.2), (14.5, 14.2)):
            p.drawEllipse(QPointF(cx, cy), 1.3, 1.3)

    elif name == "shield":
        path = QPainterPath()
        path.moveTo(12.0, 3.8)
        path.lineTo(19.0, 6.8)
        path.lineTo(19.0, 12.2)
        path.cubicTo(19.0, 16.2, 15.8, 19.2, 12.0, 20.5)
        path.cubicTo(8.2, 19.2, 5.0, 16.2, 5.0, 12.2)
        path.lineTo(5.0, 6.8)
        path.closeSubpath()
        p.drawPath(path)
        p.drawLine(QPointF(9.0, 12.2), QPointF(11.2, 14.4))
        p.drawLine(QPointF(11.2, 14.4), QPointF(15.2, 9.8))

    elif name == "sparkles":
        star = QPainterPath()
        cx, cy, r_out, r_mid = 10.5, 13.0, 6.8, 1.9
        star.moveTo(cx, cy - r_out)
        star.quadTo(cx + r_mid, cy - r_mid, cx + r_out, cy)
        star.quadTo(cx + r_mid, cy + r_mid, cx, cy + r_out)
        star.quadTo(cx - r_mid, cy + r_mid, cx - r_out, cy)
        star.quadTo(cx - r_mid, cy - r_mid, cx, cy - r_out)
        star.closeSubpath()
        p.drawPath(star)
        mini = QPainterPath()
        mx, my, mr = 18.0, 6.2, 2.8
        mini.moveTo(mx, my - mr)
        mini.quadTo(mx + 0.7, my - 0.7, mx + mr, my)
        mini.quadTo(mx + 0.7, my + 0.7, mx, my + mr)
        mini.quadTo(mx - 0.7, my + 0.7, mx - mr, my)
        mini.quadTo(mx - 0.7, my - 0.7, mx, my - mr)
        mini.closeSubpath()
        p.setPen(Qt.PenStyle.NoPen)
        p.setBrush(QColor(color_hex))
        p.drawPath(mini)

    elif name == "disc":
        p.drawEllipse(QRectF(3.5, 3.5, 17.0, 17.0))
        p.drawEllipse(QRectF(9.5, 9.5, 5.0, 5.0))

    elif name == "check_all":
        p.drawLine(QPointF(3.5, 12.5), QPointF(7.5, 16.5))
        p.drawLine(QPointF(7.5, 16.5), QPointF(14.5, 8.0))
        p.drawLine(QPointF(11.5, 16.5), QPointF(20.5, 8.0))

    elif name == "panel_right":
        p.drawRoundedRect(QRectF(3.5, 4.5, 17.0, 15.0), 2.5, 2.5)
        p.drawLine(QPointF(14.5, 4.5), QPointF(14.5, 19.5))

    elif name in ("volume_high", "volume_low", "volume_mute"):
        poly = QPainterPath()
        poly.moveTo(4.0, 9.5)
        poly.lineTo(8.0, 9.5)
        poly.lineTo(13.0, 5.5)
        poly.lineTo(13.0, 18.5)
        poly.lineTo(8.0, 14.5)
        poly.lineTo(4.0, 14.5)
        poly.closeSubpath()
        p.drawPath(poly)
        if name == "volume_high":
            p.drawArc(QRectF(14.0, 8.2, 4.0, 7.6), -55 * 16, 110 * 16)
            p.drawArc(QRectF(15.2, 5.5, 5.5, 13.0), -60 * 16, 120 * 16)
        elif name == "volume_low":
            p.drawArc(QRectF(14.0, 8.2, 4.0, 7.6), -55 * 16, 110 * 16)
        else:
            p.drawLine(QPointF(16.0, 9.5), QPointF(20.5, 14.5))
            p.drawLine(QPointF(20.5, 9.5), QPointF(16.0, 14.5))

    elif name == "arrow_up_circle":
        p.drawEllipse(QRectF(3.5, 3.5, 17.0, 17.0))
        p.drawLine(QPointF(12.0, 16.0), QPointF(12.0, 8.0))
        p.drawLine(QPointF(8.5, 11.5), QPointF(12.0, 8.0))
        p.drawLine(QPointF(15.5, 11.5), QPointF(12.0, 8.0))

    elif name == "x":
        p.drawLine(QPointF(6.5, 6.5), QPointF(17.5, 17.5))
        p.drawLine(QPointF(17.5, 6.5), QPointF(6.5, 17.5))

    elif name == "chevron_down":
        p.drawLine(QPointF(6.5, 9.5), QPointF(12.0, 15.0))
        p.drawLine(QPointF(12.0, 15.0), QPointF(17.5, 9.5))

    elif name == "chevron_left":
        p.drawLine(QPointF(14.5, 6.5), QPointF(9.0, 12.0))
        p.drawLine(QPointF(9.0, 12.0), QPointF(14.5, 17.5))

    elif name == "chevron_right":
        p.drawLine(QPointF(9.5, 6.5), QPointF(15.0, 12.0))
        p.drawLine(QPointF(15.0, 12.0), QPointF(9.5, 17.5))

    elif name == "clock":
        p.drawEllipse(QRectF(4.0, 4.0, 16.0, 16.0))
        p.drawLine(QPointF(12.0, 7.5), QPointF(12.0, 12.0))
        p.drawLine(QPointF(12.0, 12.0), QPointF(15.2, 14.0))

    elif name == "local_repair":
        # Single local audio file with folded corner, musical note, and a 4-point completion sparkle
        file_path = QPainterPath()
        file_path.moveTo(4.0, 3.5)
        file_path.lineTo(12.2, 3.5)
        file_path.lineTo(16.2, 7.5)
        file_path.lineTo(16.2, 12.2)
        p.drawPath(file_path)
        file_bot = QPainterPath()
        file_bot.moveTo(4.0, 3.5)
        file_bot.lineTo(4.0, 20.5)
        file_bot.lineTo(13.0, 20.5)
        p.drawPath(file_bot)
        fold = QPainterPath()
        fold.moveTo(12.2, 3.5)
        fold.lineTo(12.2, 7.5)
        fold.lineTo(16.2, 7.5)
        p.drawPath(fold)
        # Music note inside file
        p.drawEllipse(QRectF(6.8, 14.4, 3.1, 2.4))
        p.drawLine(QPointF(9.9, 15.5), QPointF(9.9, 10.2))
        p.drawLine(QPointF(9.9, 10.2), QPointF(12.9, 11.2))
        # Crisp 4-point completion sparkle at bottom-right
        sp = QPainterPath()
        sx, sy, ro, rm = 18.0, 17.5, 3.4, 0.95
        sp.moveTo(sx, sy - ro)
        sp.quadTo(sx + rm, sy - rm, sx + ro, sy)
        sp.quadTo(sx + rm, sy + rm, sx, sy + ro)
        sp.quadTo(sx - rm, sy + rm, sx - ro, sy)
        sp.quadTo(sx - rm, sy - rm, sx, sy - ro)
        sp.closeSubpath()
        p.setPen(Qt.PenStyle.NoPen)
        p.setBrush(QColor(color_hex))
        p.drawPath(sp)

    elif name == "batch_repair":
        # Stacked multi-file folder with music note inside + top-right completion sparkle
        # Subtle back-layer tab indicating multiple/batch items
        back_layer = QPainterPath()
        back_layer.moveTo(5.8, 4.2)
        back_layer.lineTo(14.0, 4.2)
        p.drawPath(back_layer)
        # Main folder outline
        folder_path = QPainterPath()
        folder_path.moveTo(2.8, 7.0)
        folder_path.lineTo(8.8, 7.0)
        folder_path.lineTo(10.8, 9.0)
        folder_path.lineTo(20.6, 9.0)
        folder_path.lineTo(20.6, 19.6)
        folder_path.lineTo(2.8, 19.6)
        folder_path.closeSubpath()
        p.drawPath(folder_path)
        # Music note centered inside folder
        p.drawEllipse(QRectF(8.4, 14.8, 3.2, 2.4))
        p.drawLine(QPointF(11.6, 15.9), QPointF(11.6, 11.0))
        p.drawLine(QPointF(11.6, 11.0), QPointF(14.8, 12.1))
        # Crisp 4-point completion sparkle at top-right
        sp = QPainterPath()
        sx, sy, ro, rm = 18.8, 4.8, 3.0, 0.85
        sp.moveTo(sx, sy - ro)
        sp.quadTo(sx + rm, sy - rm, sx + ro, sy)
        sp.quadTo(sx + rm, sy + rm, sx, sy + ro)
        sp.quadTo(sx - rm, sy + rm, sx - ro, sy)
        sp.quadTo(sx - rm, sy - rm, sx, sy - ro)
        sp.closeSubpath()
        p.setPen(Qt.PenStyle.NoPen)
        p.setBrush(QColor(color_hex))
        p.drawPath(sp)

    elif name == "file_audio":
        path = QPainterPath()
        path.moveTo(5.5, 3.5)
        path.lineTo(14.0, 3.5)
        path.lineTo(18.5, 8.0)
        path.lineTo(18.5, 20.5)
        path.lineTo(5.5, 20.5)
        path.closeSubpath()
        p.drawPath(path)
        fold = QPainterPath()
        fold.moveTo(14.0, 3.5)
        fold.lineTo(14.0, 8.0)
        fold.lineTo(18.5, 8.0)
        p.drawPath(fold)
        p.drawEllipse(QRectF(9.0, 14.8, 3.4, 2.6))
        p.drawLine(QPointF(12.4, 16.0), QPointF(12.4, 11.2))
        p.drawLine(QPointF(12.4, 11.2), QPointF(15.2, 12.2))

    elif name == "folder_plus":
        path = QPainterPath()
        path.moveTo(3.0, 6.5)
        path.lineTo(9.0, 6.5)
        path.lineTo(11.0, 8.5)
        path.lineTo(21.0, 8.5)
        path.lineTo(21.0, 18.5)
        path.lineTo(3.0, 18.5)
        path.closeSubpath()
        p.drawPath(path)
        p.drawLine(QPointF(12.0, 11.2), QPointF(12.0, 16.0))
        p.drawLine(QPointF(9.6, 13.6), QPointF(14.4, 13.6))

    elif name == "queue":
        p.drawLine(QPointF(4.0, 6.5), QPointF(17.0, 6.5))
        p.drawLine(QPointF(4.0, 11.5), QPointF(13.0, 11.5))
        p.drawLine(QPointF(4.0, 16.5), QPointF(11.0, 16.5))
        p.drawLine(QPointF(17.0, 11.0), QPointF(17.0, 18.2))
        p.drawLine(QPointF(14.5, 15.6), QPointF(17.0, 18.2))
        p.drawLine(QPointF(19.5, 15.6), QPointF(17.0, 18.2))

    elif name == "app_window":
        p.drawRoundedRect(QRectF(3.5, 4.5, 17.0, 15.0), 2.5, 2.5)
        p.drawLine(QPointF(3.5, 9.0), QPointF(20.5, 9.0))
        p.drawPoint(QPointF(6.8, 6.8))
        p.drawPoint(QPointF(9.6, 6.8))

    elif name == "log_out":
        path = QPainterPath()
        path.moveTo(10.5, 4.5)
        path.lineTo(5.5, 4.5)
        path.lineTo(5.5, 19.5)
        path.lineTo(10.5, 19.5)
        p.drawPath(path)
        p.drawLine(QPointF(10.0, 12.0), QPointF(19.0, 12.0))
        p.drawLine(QPointF(15.5, 8.5), QPointF(19.0, 12.0))
        p.drawLine(QPointF(15.5, 15.5), QPointF(19.0, 12.0))

    elif name in ("shuffle", "shuffle_off"):
        p.drawLine(QPointF(4.0, 7.0), QPointF(8.5, 7.0))
        p.drawLine(QPointF(8.5, 7.0), QPointF(15.5, 17.0))
        p.drawLine(QPointF(15.5, 17.0), QPointF(20.0, 17.0))
        p.drawLine(QPointF(17.2, 14.5), QPointF(20.0, 17.0))
        p.drawLine(QPointF(17.2, 19.5), QPointF(20.0, 17.0))
        p.drawLine(QPointF(4.0, 17.0), QPointF(8.5, 17.0))
        p.drawLine(QPointF(8.5, 17.0), QPointF(15.5, 7.0))
        p.drawLine(QPointF(15.5, 7.0), QPointF(20.0, 7.0))
        p.drawLine(QPointF(17.2, 4.5), QPointF(20.0, 7.0))
        p.drawLine(QPointF(17.2, 9.5), QPointF(20.0, 7.0))
        if name == "shuffle_off":
            p.drawLine(QPointF(4.5, 4.5), QPointF(19.5, 19.5))

    elif name == "skip_prev":
        p.drawLine(QPointF(6.0, 6.0), QPointF(6.0, 18.0))
        tri = QPainterPath()
        tri.moveTo(18.0, 6.2)
        tri.lineTo(9.5, 12.0)
        tri.lineTo(18.0, 17.8)
        tri.closeSubpath()
        p.setBrush(QColor(color_hex))
        p.drawPath(tri)

    elif name == "skip_next":
        tri = QPainterPath()
        tri.moveTo(6.0, 6.2)
        tri.lineTo(14.5, 12.0)
        tri.lineTo(6.0, 17.8)
        tri.closeSubpath()
        p.setBrush(QColor(color_hex))
        p.drawPath(tri)
        p.drawLine(QPointF(18.0, 6.0), QPointF(18.0, 18.0))

    elif name in ("rewind_10", "forward_10"):
        is_back = name == "rewind_10"
        if is_back:
            p.drawArc(QRectF(4.5, 5.0, 15.0, 14.5), 18 * 16, 132 * 16)
            p.drawLine(QPointF(5.5, 8.2), QPointF(5.2, 4.6))
            p.drawLine(QPointF(5.5, 8.2), QPointF(9.1, 7.8))
        else:
            p.drawArc(QRectF(4.5, 5.0, 15.0, 14.5), 30 * 16, 132 * 16)
            p.drawLine(QPointF(18.5, 8.2), QPointF(18.8, 4.6))
            p.drawLine(QPointF(18.5, 8.2), QPointF(14.9, 7.8))
        num_font = QFont("Segoe UI")
        num_font.setPixelSize(9)
        num_font.setBold(True)
        p.setFont(num_font)
        p.setPen(QColor(color_hex))
        p.drawText(QRectF(2.0, 10.5, 20.0, 11.0), Qt.AlignmentFlag.AlignCenter, "10")

    elif name in ("repeat", "repeat_one", "repeat_off"):
        top = QPainterPath()
        top.moveTo(4.5, 10.5)
        top.lineTo(4.5, 8.0)
        top.quadTo(4.5, 6.5, 6.5, 6.5)
        top.lineTo(18.5, 6.5)
        p.drawPath(top)
        p.drawLine(QPointF(16.0, 4.2), QPointF(18.8, 6.5))
        p.drawLine(QPointF(16.0, 8.8), QPointF(18.8, 6.5))

        bot = QPainterPath()
        bot.moveTo(19.5, 13.5)
        bot.lineTo(19.5, 16.0)
        bot.quadTo(19.5, 17.5, 17.5, 17.5)
        bot.lineTo(5.5, 17.5)
        p.drawPath(bot)
        p.drawLine(QPointF(8.0, 15.2), QPointF(5.2, 17.5))
        p.drawLine(QPointF(8.0, 19.8), QPointF(5.2, 17.5))

        if name == "repeat_one":
            one_font = QFont("Segoe UI")
            one_font.setPixelSize(8)
            one_font.setBold(True)
            p.setFont(one_font)
            p.setPen(QColor(color_hex))
            p.drawText(QRectF(7.0, 8.0, 10.0, 8.5), Qt.AlignmentFlag.AlignCenter, "1")
        elif name == "repeat_off":
            p.drawLine(QPointF(4.5, 4.5), QPointF(19.5, 19.5))


@lru_cache(maxsize=256)
def make_pixmap(name: str, color_hex: str, size: int = 18) -> QPixmap:
    """Render a crisp 2x-DPR QPixmap vector icon in `color_hex`."""
    dpr = 2
    pm = QPixmap(size * dpr, size * dpr)
    pm.fill(Qt.GlobalColor.transparent)
    pm.setDevicePixelRatio(dpr)

    painter = QPainter(pm)
    painter.setRenderHint(QPainter.RenderHint.Antialiasing, True)
    scale = size / 24.0
    painter.scale(scale, scale)
    _draw_glyph(painter, name, color_hex)
    painter.end()
    return pm


def make_icon(name: str, color_hex: str, size: int = 18) -> QIcon:
    """Return a QIcon wrapping a cached high-DPI QPixmap glyph."""
    return QIcon(make_pixmap(name, color_hex, size=size))


@lru_cache(maxsize=64)
def make_text_check_icon(normal_hex: str, active_hex: str, size: int = 16, dpr: int = 2) -> QIcon:
    """Render the original crisp '✓' checkmark glyph centered in a fixed HiDPI icon slot."""

    def _render(color_hex: str) -> QPixmap:
        pm = QPixmap(size * dpr, size * dpr)
        pm.fill(Qt.GlobalColor.transparent)
        pm.setDevicePixelRatio(float(dpr))
        p = QPainter(pm)
        p.setRenderHint(QPainter.RenderHint.Antialiasing, True)
        p.setRenderHint(QPainter.RenderHint.TextAntialiasing, True)
        font = QFont("Microsoft JhengHei UI")
        font.setPixelSize(max(12, size - 2))
        p.setFont(font)
        p.setPen(QColor(color_hex))
        p.drawText(QRectF(0.0, 0.0, float(size), float(size)), Qt.AlignmentFlag.AlignCenter, "✓")
        p.end()
        return pm

    icon = QIcon()
    icon.addPixmap(_render(normal_hex), QIcon.Mode.Normal)
    icon.addPixmap(_render(active_hex), QIcon.Mode.Active)
    return icon


@lru_cache(maxsize=32)
def make_blank_icon(width: int = 14, height: int | None = None, dpr: int = 2) -> QIcon:
    """Return a transparent HiDPI placeholder icon so menu labels share one exact left gutter."""
    h = width if height is None else height
    pm = QPixmap(max(1, width * dpr), max(1, h * dpr))
    pm.fill(Qt.GlobalColor.transparent)
    pm.setDevicePixelRatio(float(dpr))
    return QIcon(pm)


@lru_cache(maxsize=64)
def make_color_dot_icon(color_hex: str, size: int = 12, dpr: int = 2) -> QIcon:
    """Create a crisp 2x circular color dot icon for menus, pills, and custom pickers."""
    px = size * dpr
    pm = QPixmap(px, px)
    pm.fill(Qt.GlobalColor.transparent)
    pm.setDevicePixelRatio(float(dpr))
    p = QPainter(pm)
    p.setRenderHint(QPainter.RenderHint.Antialiasing, True)
    margin = 1.0
    diam = float(size) - margin * 2.0
    p.setPen(QPen(QColor(0, 0, 0, 42), 0.75))
    p.setBrush(QColor(color_hex))
    p.drawEllipse(QRectF(margin, margin, diam, diam))
    p.end()
    return QIcon(pm)


@lru_cache(maxsize=64)
def make_menu_color_dot_icon(
    color_hex: str,
    *,
    checked: bool = False,
    size: int = 16,
    dpr: int = 2,
) -> QIcon:
    """Create a 16x16 square color dot menu icon with an embedded high-contrast check when active."""
    pm = QPixmap(size * dpr, size * dpr)
    pm.fill(Qt.GlobalColor.transparent)
    pm.setDevicePixelRatio(float(dpr))
    p = QPainter(pm)
    p.setRenderHint(QPainter.RenderHint.Antialiasing, True)
    diam = float(size) - (2.0 if checked else 4.0)
    offset = (float(size) - diam) / 2.0
    p.setPen(QPen(QColor(0, 0, 0, 56), 0.75))
    p.setBrush(QColor(color_hex))
    p.drawEllipse(QRectF(offset, offset, diam, diam))
    if checked:
        fg = QColor(accent_fg_hex(color_hex))
        pen = QPen(fg)
        pen.setWidthF(1.75)
        pen.setCapStyle(Qt.PenCapStyle.RoundCap)
        pen.setJoinStyle(Qt.PenJoinStyle.RoundJoin)
        p.setPen(pen)
        p.setBrush(Qt.BrushStyle.NoBrush)
        s = float(size)
        p.drawLine(QPointF(s * 0.30, s * 0.52), QPointF(s * 0.44, s * 0.67))
        p.drawLine(QPointF(s * 0.44, s * 0.67), QPointF(s * 0.71, s * 0.36))
    p.end()
    return QIcon(pm)


def load_rounded_icon_pixmap(icon_path: Path, size: int = 24, radius: int | None = None) -> QPixmap:
    """Load an app icon at HiDPI optical resolution and clip cleanly to rounded corners."""
    dpr = 2
    target_px = max(16, size * dpr)
    src = QPixmap(str(icon_path))
    if src.isNull() or src.width() < target_px:
        ic = QIcon(str(icon_path))
        optical = ic.pixmap(QSize(target_px, target_px), 1.0)
        if not optical.isNull() and optical.width() >= target_px:
            src = optical
        else:
            fallback = ic.pixmap(QSize(256, 256), 1.0)
            if not fallback.isNull():
                src = fallback
    if src.isNull():
        return QPixmap()

    scaled = src.scaled(
        target_px,
        target_px,
        Qt.AspectRatioMode.KeepAspectRatio,
        Qt.TransformationMode.SmoothTransformation,
    )
    scaled.setDevicePixelRatio(1.0)

    out = QPixmap(target_px, target_px)
    out.fill(Qt.GlobalColor.transparent)
    out.setDevicePixelRatio(float(dpr))

    r = float(radius if radius is not None else max(4, round(size * 0.24)))
    painter = QPainter(out)
    painter.setRenderHint(QPainter.RenderHint.Antialiasing, True)
    painter.setRenderHint(QPainter.RenderHint.SmoothPixmapTransform, True)
    clip = QPainterPath()
    clip.addRoundedRect(0.0, 0.0, float(size), float(size), r, r)
    painter.setClipPath(clip)
    painter.drawPixmap(
        QRectF(0.0, 0.0, float(size), float(size)),
        scaled,
        QRectF(0.0, 0.0, float(scaled.width()), float(scaled.height())),
    )
    painter.end()
    return out
