"""Pure-Qt image operations and lightweight binary header inspection (zero Pillow dependency)."""

from __future__ import annotations

import struct
from dataclasses import dataclass
from typing import TYPE_CHECKING

if TYPE_CHECKING:
    from PySide6.QtGui import QImage

_FORMAT_TO_MIME = {
    "JPEG": "image/jpeg",
    "JPG": "image/jpeg",
    "PNG": "image/png",
    "WEBP": "image/webp",
    "GIF": "image/gif",
    "BMP": "image/bmp",
}


@dataclass(frozen=True)
class ImageHeaderInfo:
    """Metadata parsed directly from raw image container headers without full pixel decoding."""

    fmt: str = ""
    mime: str = ""
    width: int = 0
    height: int = 0
    is_progressive: bool = False
    is_cmyk: bool = False
    has_alpha: bool = False


def _inspect_png_header(raw: bytes) -> ImageHeaderInfo:
    if len(raw) < 26 or raw[:8] != b"\x89PNG\r\n\x1a\n" or raw[12:16] != b"IHDR":
        return ImageHeaderInfo(fmt="PNG", mime="image/png")
    width, height = struct.unpack(">II", raw[16:24])
    color_type = raw[25]
    has_alpha = color_type in (4, 6)
    if not has_alpha and color_type == 3:
        # Palette PNGs can carry transparency in a tRNS chunk before IDAT.
        idat_pos = raw.find(b"IDAT")
        trns_pos = raw.find(b"tRNS")
        has_alpha = trns_pos != -1 and (idat_pos == -1 or trns_pos < idat_pos)
    return ImageHeaderInfo(
        fmt="PNG",
        mime="image/png",
        width=width,
        height=height,
        has_alpha=has_alpha,
    )


def _inspect_jpeg_header(raw: bytes) -> ImageHeaderInfo:
    n = len(raw)
    pos = 2
    width = 0
    height = 0
    is_progressive = False
    is_cmyk = False
    adobe_transform: int | None = None

    while pos + 1 < n:
        if raw[pos] != 0xFF:
            pos += 1
            continue
        while pos < n and raw[pos] == 0xFF:
            pos += 1
        if pos >= n:
            break
        marker = raw[pos]
        pos += 1
        if marker in (0xD8, 0xD9, 0x01) or (0xD0 <= marker <= 0xD7):
            if marker == 0xD9:
                break
            continue
        if marker == 0xDA:  # Start of Scan (entropy-coded payload begins)
            break
        if pos + 2 > n:
            break
        seg_len = struct.unpack(">H", raw[pos : pos + 2])[0]
        if seg_len < 2 or pos + seg_len > n:
            break
        seg = raw[pos + 2 : pos + seg_len]
        if marker == 0xEE and len(seg) >= 12 and seg[:5] == b"Adobe":
            adobe_transform = seg[11]
        elif marker in (
            0xC0,
            0xC1,
            0xC2,
            0xC3,
            0xC5,
            0xC6,
            0xC7,
            0xC9,
            0xCA,
            0xCB,
            0xCD,
            0xCE,
            0xCF,
        ):
            if marker in (0xC2, 0xC6, 0xCA, 0xCE):
                is_progressive = True
            if len(seg) >= 6:
                height, width = struct.unpack(">HH", seg[1:5])
                components = seg[5]
                if components == 4:
                    is_cmyk = True
        pos += seg_len

    if adobe_transform in (1, 2) and not is_cmyk:
        # Transform=2 specifically denotes YCCK (4-channel CMYK family).
        if adobe_transform == 2:
            is_cmyk = True

    return ImageHeaderInfo(
        fmt="JPEG",
        mime="image/jpeg",
        width=width,
        height=height,
        is_progressive=is_progressive,
        is_cmyk=is_cmyk,
        has_alpha=False,
    )


def inspect_image_header(raw_bytes: bytes) -> ImageHeaderInfo:
    """Parse container format, dimensions, progressive flag, CMYK mode, and alpha from raw bytes."""
    if not raw_bytes:
        return ImageHeaderInfo()
    if raw_bytes.startswith(b"\x89PNG\r\n\x1a\n"):
        return _inspect_png_header(raw_bytes)
    if raw_bytes.startswith(b"\xff\xd8"):
        return _inspect_jpeg_header(raw_bytes)
    if len(raw_bytes) >= 12 and raw_bytes[:4] == b"RIFF" and raw_bytes[8:12] == b"WEBP":
        return ImageHeaderInfo(fmt="WEBP", mime="image/webp")
    if raw_bytes.startswith((b"GIF87a", b"GIF89a")):
        w, h = struct.unpack("<HH", raw_bytes[6:10]) if len(raw_bytes) >= 10 else (0, 0)
        return ImageHeaderInfo(fmt="GIF", mime="image/gif", width=w, height=h)
    return ImageHeaderInfo()


def load_qimage(raw_bytes: bytes) -> QImage:
    """Decode ``raw_bytes`` into a valid ``QImage`` via ``QImageReader``, raising ValueError on failure."""
    if not raw_bytes:
        raise ValueError("空的圖片資料")
    from PySide6.QtCore import QBuffer, QByteArray, QIODevice
    from PySide6.QtGui import QImageReader

    ba = QByteArray(raw_bytes)
    buf = QBuffer(ba)
    if not buf.open(QIODevice.OpenModeFlag.ReadOnly):
        raise ValueError("無法開啟圖片記憶體緩衝區")
    try:
        reader = QImageReader(buf)
        reader.setAutoTransform(True)
        img = reader.read()
    finally:
        buf.close()
    if img.isNull() or img.width() <= 0 or img.height() <= 0:
        raise ValueError("無法解碼圖片資料")
    return img


def validate_and_probe_image(raw_bytes: bytes) -> tuple[str, str, int, int]:
    """Decode-validate ``raw_bytes`` and return ``(fmt_upper, mime, width, height)``."""
    if not raw_bytes:
        raise ValueError("空的圖片資料")
    from PySide6.QtCore import QBuffer, QByteArray, QIODevice
    from PySide6.QtGui import QImageReader

    hdr = inspect_image_header(raw_bytes)
    ba = QByteArray(raw_bytes)
    buf = QBuffer(ba)
    if not buf.open(QIODevice.OpenModeFlag.ReadOnly):
        raise ValueError("無法開啟圖片記憶體緩衝區")
    try:
        reader = QImageReader(buf)
        reader.setAutoTransform(True)
        raw_fmt = bytes(reader.format()).decode("ascii", errors="ignore").upper()
        img = reader.read()
    finally:
        buf.close()

    if img.isNull() or img.width() <= 0 or img.height() <= 0:
        raise ValueError("圖片解碼失敗或資料已損毀")

    fmt = hdr.fmt or ("JPEG" if raw_fmt in ("JPEG", "JPG") else raw_fmt) or "JPEG"
    mime = _FORMAT_TO_MIME.get(fmt, "image/jpeg")
    return fmt, mime, img.width(), img.height()


def to_rgb_qimage(img: QImage) -> QImage:
    """Convert any ``QImage`` to opaque 24-bit RGB (compositing alpha over pure white)."""
    from PySide6.QtCore import Qt
    from PySide6.QtGui import QImage, QPainter

    if not img.hasAlphaChannel():
        return img.convertToFormat(QImage.Format.Format_RGB888)

    bg = QImage(img.width(), img.height(), QImage.Format.Format_RGB888)
    bg.fill(Qt.GlobalColor.white)
    painter = QPainter(bg)
    try:
        painter.drawImage(0, 0, img)
    finally:
        painter.end()
    return bg


def scale_down_keep_aspect(img: QImage, max_dim: int) -> QImage:
    """Scale ``img`` down proportionally so ``max(width, height) <= max_dim``."""
    from PySide6.QtCore import Qt

    w, h = img.width(), img.height()
    longest = max(w, h)
    if longest <= max_dim or longest <= 0:
        return img
    if w >= h:
        new_w = max_dim
        new_h = max(1, int(round(h * max_dim / w)))
    else:
        new_h = max_dim
        new_w = max(1, int(round(w * max_dim / h)))
    return img.scaled(
        new_w,
        new_h,
        Qt.AspectRatioMode.IgnoreAspectRatio,
        Qt.TransformationMode.SmoothTransformation,
    )


def encode_qimage(img: QImage, fmt: str = "JPEG", quality: int = 90) -> bytes:
    """Encode ``QImage`` to bytes in memory (JPEG output is always Baseline RGB)."""
    from PySide6.QtCore import QBuffer, QByteArray, QIODevice

    fmt_upper = fmt.upper()
    target = to_rgb_qimage(img) if fmt_upper in ("JPEG", "JPG") else img
    qt_fmt = "JPG" if fmt_upper in ("JPEG", "JPG") else fmt_upper

    ba = QByteArray()
    buf = QBuffer(ba)
    if not buf.open(QIODevice.OpenModeFlag.WriteOnly):
        raise ValueError("無法建立圖片編碼緩衝區")
    try:
        ok = target.save(buf, qt_fmt, int(quality)) if qt_fmt != "PNG" else target.save(buf, "PNG")
    finally:
        buf.close()
    if not ok or ba.isEmpty():
        raise ValueError(f"圖片編碼失敗: {fmt_upper}")
    return bytes(ba.data())


def sample_rgb_pixels(raw_bytes: bytes, size: int = 32) -> list[tuple[int, int, int]]:
    """Decode and downsample an image to ``size x size`` RGB tuples for dominant-accent extraction."""
    from PySide6.QtCore import Qt
    from PySide6.QtGui import QImage

    img = load_qimage(raw_bytes)
    rgb = img.convertToFormat(QImage.Format.Format_RGB888).scaled(
        size,
        size,
        Qt.AspectRatioMode.IgnoreAspectRatio,
        Qt.TransformationMode.FastTransformation,
    )
    w = rgb.width()
    h = rgb.height()
    stride = rgb.bytesPerLine()
    raw = bytes(rgb.constBits())
    pixels: list[tuple[int, int, int]] = []
    for y in range(h):
        row_start = y * stride
        row = raw[row_start : row_start + w * 3]
        for x in range(0, w * 3, 3):
            pixels.append((row[x], row[x + 1], row[x + 2]))
    return pixels


def make_solid_image_bytes(
    width: int,
    height: int,
    rgb: tuple[int, int, int],
    *,
    fmt: str = "JPEG",
    quality: int = 90,
) -> bytes:
    """Create a solid-color image in memory using pure Qt (for smoke tests and unit tests)."""
    from PySide6.QtGui import QColor, QImage

    img = QImage(width, height, QImage.Format.Format_RGB888)
    img.fill(QColor(rgb[0], rgb[1], rgb[2]))
    return encode_qimage(img, fmt=fmt, quality=quality)


def make_rgba_noise_png_bytes(width: int, height: int, raw_rgba: bytes) -> bytes:
    """Encode raw RGBA bytes into a lossless 32-bit PNG using pure Qt."""
    from PySide6.QtGui import QImage

    expected = width * height * 4
    if len(raw_rgba) < expected:
        raise ValueError(f"RGBA 資料長度不足: {len(raw_rgba)} < {expected}")
    img = QImage(raw_rgba, width, height, width * 4, QImage.Format.Format_RGBA8888).copy()
    return encode_qimage(img, fmt="PNG")
