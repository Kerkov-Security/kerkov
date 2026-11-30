"""Copy text from the TUI, including where the terminal cannot.

Textual copies through the OSC 52 escape sequence, which Windows Terminal
supports and the classic console window does not. On Windows the text also
goes to the system clipboard through the Win32 API, so copying works in
both hosts.
"""

from __future__ import annotations

import sys
from typing import TYPE_CHECKING

from kerkov.core.logging.logger_factory import get_logger

if TYPE_CHECKING:
    from textual.app import App

logger = get_logger("TuiClipboard")

_CF_UNICODETEXT = 13
_GMEM_MOVEABLE = 0x0002


def copy_text(app: "App[object]", text: str) -> bool:
    """Copy `text`; True when a native clipboard also took it."""
    app.copy_to_clipboard(text)
    if sys.platform != "win32":
        return False
    try:
        return _windows_copy(text)
    except Exception as exc:
        logger.warning(f"Windows clipboard copy failed: {exc}")
        return False


def _windows_copy(text: str) -> bool:
    import ctypes
    from ctypes import wintypes

    user32 = ctypes.WinDLL("user32", use_last_error=True)
    kernel32 = ctypes.WinDLL("kernel32", use_last_error=True)
    kernel32.GlobalAlloc.restype = wintypes.HGLOBAL
    kernel32.GlobalAlloc.argtypes = (wintypes.UINT, ctypes.c_size_t)
    kernel32.GlobalLock.restype = wintypes.LPVOID
    kernel32.GlobalLock.argtypes = (wintypes.HGLOBAL,)
    kernel32.GlobalUnlock.argtypes = (wintypes.HGLOBAL,)
    kernel32.GlobalFree.argtypes = (wintypes.HGLOBAL,)
    user32.SetClipboardData.restype = wintypes.HANDLE
    user32.SetClipboardData.argtypes = (wintypes.UINT, wintypes.HANDLE)

    data = text.encode("utf-16-le") + b"\x00\x00"
    if not user32.OpenClipboard(None):
        return False
    try:
        user32.EmptyClipboard()
        handle = kernel32.GlobalAlloc(_GMEM_MOVEABLE, len(data))
        if not handle:
            return False
        pointer = kernel32.GlobalLock(handle)
        if not pointer:
            kernel32.GlobalFree(handle)
            return False
        ctypes.memmove(pointer, data, len(data))
        kernel32.GlobalUnlock(handle)
        if not user32.SetClipboardData(_CF_UNICODETEXT, handle):
            # Ownership passes to the system only when the call succeeds.
            kernel32.GlobalFree(handle)
            return False
        return True
    finally:
        user32.CloseClipboard()
