# -*- mode: python ; coding: utf-8 -*-
"""PyInstaller spec for portable Windows onedir distribution of Music Toolbox."""

from __future__ import annotations

from pathlib import Path
from PyInstaller.utils.hooks import collect_data_files

ROOT = Path(SPECPATH).resolve().parent

datas = collect_data_files("certifi")
datas.append((str(ROOT / "packaging" / "icon.ico"), "packaging"))

hiddenimports = [
    "LDDC.core.api.lyrics.qm",
    "LDDC.core.api.lyrics.kg",
    "LDDC.core.api.lyrics.ne",
    "LDDC.core.api.lyrics.lrclib",
    "LDDC.core.decryptor.eapi",
    "LDDC.core.decryptor.qmc1",
    "LDDC.core.decryptor.tripledes",
    "LDDC.core.converter.lrc",
    "LDDC.core.parser.krc",
    "LDDC.core.parser.qrc",
    "LDDC.core.parser.yrc",
    "LDDC.core.parser.lrc",
    "mutagen.flac",
    "mutagen.mp3",
    "mutagen.id3",
    "mutagen.mp4",
    "mutagen.wave",
    "mutagen.oggvorbis",
    "mutagen.oggopus",
    "brotli",
    "h2",
]

excludes = [
    "LDDC.gui",
    "pytest",
    "_pytest",
    "tkinter",
    "pydoc",
    "pydoc_data",
    "doctest",
    "unittest",
    "pdb",
    "xmlrpc",
    "ftplib",
    "imaplib",
    "poplib",
    "smtplib",
    "telnetlib",
    "idlelib",
    "curses",
    "ensurepip",
    "venv",
    "pygments",
    "setuptools",
    "pkg_resources",
    "pip",
    "wheel",
    "PIL",
    "Pillow",
    # Keep sqlite3/_sqlite3: LDDC.core.api.lyrics -> diskcache requires sqlite3 at runtime.
    "PySide6.QtQml",
    "PySide6.QtQuick",
    "PySide6.QtQuickWidgets",
    "PySide6.QtSql",
    "PySide6.QtSvg",
    "PySide6.QtSvgWidgets",
    "PySide6.QtTest",
    "PySide6.QtXml",
    "PySide6.QtNetwork",
    "PySide6.QtOpenGL",
    "PySide6.QtOpenGLWidgets",
    "PySide6.QtDBus",
    "PySide6.QtPdf",
    "PySide6.QtPrintSupport",
    "PySide6.QtStateMachine",
]

a = Analysis(
    [str(ROOT / "packaging" / "launcher.py")],
    pathex=[str(ROOT / "src")],
    binaries=[],
    datas=datas,
    hiddenimports=hiddenimports,
    hookspath=[],
    hooksconfig={},
    runtime_hooks=[],
    excludes=excludes,
    noarchive=False,
    optimize=1,
)

_DROP_BINARY_FRAGMENTS = (
    "opengl32sw.dll",
    "qt6network.dll",
    "qt6svg.dll",
    "d3dcompiler_47.dll",
    "qdirect2d.dll",
    "qminimal.dll",
    "qtiff.dll",
    "qgif.dll",
    "qicns.dll",
    "qsvg.dll",
    "qsvgicon.dll",
    "qtga.dll",
    "qwbmp.dll",
    "qtuiotouchplugin.dll",
    "qmodernwindowsstyle.dll",
)


def _keep_binary(entry: tuple) -> bool:
    norm = f"{entry[0]}|{entry[1]}".replace("\\", "/").lower()
    return not any(frag in norm for frag in _DROP_BINARY_FRAGMENTS)


def _keep_data(entry: tuple) -> bool:
    norm = entry[0].replace("\\", "/").lower()
    if "pyside6/translations/" in norm and norm.endswith(".qm"):
        return "_zh_tw.qm" in norm
    return True


a.binaries = [b for b in a.binaries if _keep_binary(b)]
a.datas = [d for d in a.datas if _keep_data(d)]

pyz = PYZ(a.pure)

exe = EXE(
    pyz,
    a.scripts,
    [],
    exclude_binaries=True,
    name="MusicToolbox",
    debug=False,
    bootloader_ignore_signals=False,
    strip=False,
    upx=False,
    console=False,
    disable_windowed_traceback=False,
    argv_emulation=False,
    target_arch=None,
    codesign_identity=None,
    entitlements_file=None,
    icon=str(ROOT / "packaging" / "icon.ico"),
)

coll = COLLECT(
    exe,
    a.binaries,
    a.datas,
    strip=False,
    upx=False,
    upx_exclude=[],
    name="MusicToolbox",
)
