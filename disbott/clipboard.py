"""Minimal Windows clipboard access via ctypes (used by the web UI for secret-bearing text)."""

from __future__ import annotations

import ctypes
import sys

_CF_UNICODETEXT = 13
_GMEM_MOVEABLE = 0x0002


def _api() -> tuple[object, object] | None:
    if sys.platform != "win32":
        return None
    user32 = ctypes.windll.user32
    kernel32 = ctypes.windll.kernel32
    user32.GetClipboardData.restype = ctypes.c_void_p
    user32.SetClipboardData.argtypes = (ctypes.c_uint, ctypes.c_void_p)
    user32.SetClipboardData.restype = ctypes.c_void_p
    kernel32.GlobalAlloc.argtypes = (ctypes.c_uint, ctypes.c_size_t)
    kernel32.GlobalAlloc.restype = ctypes.c_void_p
    kernel32.GlobalLock.argtypes = (ctypes.c_void_p,)
    kernel32.GlobalLock.restype = ctypes.c_void_p
    kernel32.GlobalUnlock.argtypes = (ctypes.c_void_p,)
    kernel32.GlobalFree.argtypes = (ctypes.c_void_p,)
    return user32, kernel32


def set_text(text: str) -> bool:
    """Replace the clipboard contents with text. Returns False if the clipboard is unavailable."""
    api = _api()
    if api is None:
        return False
    user32, kernel32 = api
    data = text.encode("utf-16-le") + b"\x00\x00"
    if not user32.OpenClipboard(None):  # type: ignore[attr-defined]
        return False
    try:
        user32.EmptyClipboard()  # type: ignore[attr-defined]
        handle = kernel32.GlobalAlloc(_GMEM_MOVEABLE, len(data))  # type: ignore[attr-defined]
        if not handle:
            return False
        ptr = kernel32.GlobalLock(handle)  # type: ignore[attr-defined]
        if not ptr:
            kernel32.GlobalFree(handle)  # type: ignore[attr-defined]
            return False
        ctypes.memmove(ptr, data, len(data))
        kernel32.GlobalUnlock(handle)  # type: ignore[attr-defined]
        if not user32.SetClipboardData(_CF_UNICODETEXT, handle):  # type: ignore[attr-defined]
            kernel32.GlobalFree(handle)  # type: ignore[attr-defined]
            return False
        return True  # the clipboard now owns the memory
    finally:
        user32.CloseClipboard()  # type: ignore[attr-defined]


def get_text() -> str | None:
    """Return the clipboard's text, or None if it holds no text or is unavailable."""
    api = _api()
    if api is None:
        return None
    user32, kernel32 = api
    if not user32.OpenClipboard(None):  # type: ignore[attr-defined]
        return None
    try:
        handle = user32.GetClipboardData(_CF_UNICODETEXT)  # type: ignore[attr-defined]
        if not handle:
            return None
        ptr = kernel32.GlobalLock(handle)  # type: ignore[attr-defined]
        if not ptr:
            return None
        try:
            return ctypes.wstring_at(ptr)
        finally:
            kernel32.GlobalUnlock(handle)  # type: ignore[attr-defined]
    finally:
        user32.CloseClipboard()  # type: ignore[attr-defined]


def clear_if_equals(expected: str) -> None:
    """Empty the clipboard only if it still holds expected (so we never wipe the user's own copy)."""
    if get_text() == expected:
        set_text("")
