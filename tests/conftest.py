"""Shared pytest session configuration ensuring a stable offscreen QApplication instance across all test orders."""

from __future__ import annotations

import os

os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")

import pytest
from PySide6.QtWidgets import QApplication

_SESSION_APP: QApplication | None = None


@pytest.fixture(scope="session", autouse=True)
def _ensure_qapplication() -> QApplication:
    global _SESSION_APP
    inst = QApplication.instance()
    if isinstance(inst, QApplication):
        _SESSION_APP = inst
    else:
        _SESSION_APP = QApplication([])
    return _SESSION_APP
