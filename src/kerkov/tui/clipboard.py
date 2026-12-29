"""Copy text from the TUI, including where the terminal cannot.

Textual copies through the OSC 52 escape sequence, which Windows Terminal
supports and the classic console window does not. On Windows the text also
goes to the system clipboard through the Win32 API, so copying works in
both hosts.
"""

from __future__ import annotations

import os
import sys
import time
from contextlib import contextmanager
from typing import TYPE_CHECKING, Any, Iterator, Optional

from kerkov.core.logging.logger_factory import get_logger

if TYPE_CHECKING:
    from textual.app import App

logger = get_logger("TuiClipboard")

_CF_UNICODETEXT = 13
_GMEM_MOVEABLE = 0x0002
# Parent handle that makes a window message-only: never shown, no taskbar entry.
_HWND_MESSAGE = -3
_OPEN_ATTEMPTS = 5
_OPEN_RETRY_SECONDS = 0.01


def copy_text(app: "App[Any]", text: str) -> bool:
    """Copy `text`; True when a native clipboard also took it."""
    app.copy_to_clipboard(text)
    if sys.platform == "win32":
        try:
            return _windows_copy(text)
        except Exception as exc:
            logger.warning(f"Windows clipboard copy failed: {exc}")
    return False


def paste_text(app: "App[Any]") -> str:
    """The system clipboard's text where it can be read, else the app's own.

    Where the terminal pastes itself (bracketed paste), `ctrl+v` never reaches
    the app; the classic console sends it as a key, and Textual alone would
    paste only what was copied inside Kerkov.
    """
    if sys.platform == "win32":
        try:
            text = _windows_paste()
        except Exception as exc:
            logger.warning(f"Windows clipboard paste failed: {exc}")
            text = None
        if text is not None:
            return text.replace("\r\n", "\n")
    return app.clipboard


def terminal_pastes_right_click() -> bool:
    """True in VS Code, whose terminal pastes on right-click and still reports it."""
    return os.environ.get("TERM_PROGRAM") == "vscode"


def _libraries() -> tuple[Any, Any]:
    """user32 and kernel32 with the signatures the copy needs."""
    import ctypes
    from ctypes import wintypes

    if not hasattr(ctypes, "WinDLL"):
        raise OSError("The Windows clipboard requires WinDLL")
    user32 = ctypes.WinDLL("user32", use_last_error=True)
    kernel32 = ctypes.WinDLL("kernel32", use_last_error=True)
    user32.CreateWindowExW.restype = wintypes.HWND
    user32.CreateWindowExW.argtypes = (
        wintypes.DWORD,
        wintypes.LPCWSTR,
        wintypes.LPCWSTR,
        wintypes.DWORD,
        ctypes.c_int,
        ctypes.c_int,
        ctypes.c_int,
        ctypes.c_int,
        wintypes.HWND,
        wintypes.HMENU,
        wintypes.HINSTANCE,
        wintypes.LPVOID,
    )
    user32.DestroyWindow.argtypes = (wintypes.HWND,)
    user32.OpenClipboard.argtypes = (wintypes.HWND,)
    user32.SetClipboardData.restype = wintypes.HANDLE
    user32.SetClipboardData.argtypes = (wintypes.UINT, wintypes.HANDLE)
    user32.GetClipboardData.restype = wintypes.HANDLE
    user32.GetClipboardData.argtypes = (wintypes.UINT,)
    user32.IsClipboardFormatAvailable.argtypes = (wintypes.UINT,)
    kernel32.GlobalAlloc.restype = wintypes.HGLOBAL
    kernel32.GlobalAlloc.argtypes = (wintypes.UINT, ctypes.c_size_t)
    kernel32.GlobalLock.restype = wintypes.LPVOID
    kernel32.GlobalLock.argtypes = (wintypes.HGLOBAL,)
    kernel32.GlobalUnlock.argtypes = (wintypes.HGLOBAL,)
    kernel32.GlobalFree.argtypes = (wintypes.HGLOBAL,)
    return user32, kernel32


@contextmanager
def _owner_window(user32: Any) -> Iterator[Any]:
    """A hidden message-only window to own the clipboard while it is written.

    `EmptyClipboard` after `OpenClipboard(NULL)` leaves the clipboard without
    an owner, and `SetClipboardData` then fails after the old contents are
    already gone.
    """
    from ctypes import wintypes

    hwnd = user32.CreateWindowExW(
        0, "STATIC", None, 0, 0, 0, 0, 0, wintypes.HWND(_HWND_MESSAGE), None, None, None
    )
    if not hwnd:
        raise OSError("could not create a clipboard owner window")
    try:
        yield hwnd
    finally:
        user32.DestroyWindow(hwnd)


def _open_clipboard(user32: Any, owner: Any) -> bool:
    # Another process may hold the clipboard for a moment.
    for attempt in range(_OPEN_ATTEMPTS):
        if user32.OpenClipboard(owner):
            return True
        if attempt + 1 < _OPEN_ATTEMPTS:
            time.sleep(_OPEN_RETRY_SECONDS)
    return False


def _windows_paste() -> Optional[str]:
    import ctypes

    user32, kernel32 = _libraries()
    if not user32.IsClipboardFormatAvailable(_CF_UNICODETEXT):
        return None
    if not _open_clipboard(user32, None):
        return None
    try:
        handle = user32.GetClipboardData(_CF_UNICODETEXT)
        if not handle:
            return None
        pointer = kernel32.GlobalLock(handle)
        if not pointer:
            return None
        try:
            return ctypes.wstring_at(pointer)
        finally:
            kernel32.GlobalUnlock(handle)
    finally:
        user32.CloseClipboard()


def _windows_copy(text: str) -> bool:
    import ctypes

    user32, kernel32 = _libraries()
    data = text.encode("utf-16-le") + b"\x00\x00"
    # Fill the buffer before emptying the clipboard, so a failure here leaves
    # the previous contents in place.
    handle = kernel32.GlobalAlloc(_GMEM_MOVEABLE, len(data))
    if not handle:
        return False
    pointer = kernel32.GlobalLock(handle)
    if not pointer:
        kernel32.GlobalFree(handle)
        return False
    ctypes.memmove(pointer, data, len(data))
    kernel32.GlobalUnlock(handle)
    owned_by_system = False
    try:
        with _owner_window(user32) as owner:
            if not _open_clipboard(user32, owner):
                return False
            try:
                if not user32.EmptyClipboard():
                    return False
                owned_by_system = bool(user32.SetClipboardData(_CF_UNICODETEXT, handle))
                return owned_by_system
            finally:
                user32.CloseClipboard()
    finally:
        # Ownership passes to the system only when SetClipboardData succeeds.
        if not owned_by_system:
            kernel32.GlobalFree(handle)
