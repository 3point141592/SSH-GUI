"""Put real files onto the Windows clipboard so they can be pasted in Explorer.

This uses the CF_HDROP clipboard format via ctypes, so there is no extra
dependency (no pywin32 required). On non-Windows platforms the functions are
no-ops that report failure, letting the caller fall back gracefully.
"""

from __future__ import annotations

import sys

IS_WINDOWS = sys.platform == "win32"

if IS_WINDOWS:
    import ctypes
    from ctypes import wintypes

    _CF_HDROP = 15
    _GMEM_MOVEABLE = 0x0002

    _kernel32 = ctypes.windll.kernel32
    _user32 = ctypes.windll.user32

    _kernel32.GlobalAlloc.restype = wintypes.HGLOBAL
    _kernel32.GlobalAlloc.argtypes = [wintypes.UINT, ctypes.c_size_t]
    _kernel32.GlobalLock.restype = wintypes.LPVOID
    _kernel32.GlobalLock.argtypes = [wintypes.HGLOBAL]
    _kernel32.GlobalUnlock.argtypes = [wintypes.HGLOBAL]
    _user32.OpenClipboard.argtypes = [wintypes.HWND]
    _user32.SetClipboardData.restype = wintypes.HANDLE
    _user32.SetClipboardData.argtypes = [wintypes.UINT, wintypes.HANDLE]

    class _DROPFILES(ctypes.Structure):
        _fields_ = [
            ("pFiles", wintypes.DWORD),
            ("pt_x", wintypes.LONG),
            ("pt_y", wintypes.LONG),
            ("fNC", wintypes.BOOL),
            ("fWide", wintypes.BOOL),
        ]


def copy_files_to_clipboard(paths: list[str]) -> bool:
    """Place the given absolute file paths on the clipboard as CF_HDROP.

    Returns True on success. After this, the user can paste in File Explorer.
    """
    if not IS_WINDOWS or not paths:
        return False

    # The file list is a sequence of null-terminated wide strings, ending with
    # an extra null terminator. Encode as UTF-16-LE.
    file_block = ("\0".join(paths) + "\0\0").encode("utf-16-le")

    header = _DROPFILES()
    header.pFiles = ctypes.sizeof(_DROPFILES)
    header.fWide = True

    total_size = ctypes.sizeof(_DROPFILES) + len(file_block)
    h_global = _kernel32.GlobalAlloc(_GMEM_MOVEABLE, total_size)
    if not h_global:
        return False

    ptr = _kernel32.GlobalLock(h_global)
    if not ptr:
        return False
    try:
        ctypes.memmove(ptr, ctypes.byref(header), ctypes.sizeof(_DROPFILES))
        ctypes.memmove(
            ptr + ctypes.sizeof(_DROPFILES), file_block, len(file_block)
        )
    finally:
        _kernel32.GlobalUnlock(h_global)

    if not _user32.OpenClipboard(None):
        return False
    try:
        _user32.EmptyClipboard()
        # Ownership of h_global passes to the system on success.
        if not _user32.SetClipboardData(_CF_HDROP, h_global):
            return False
    finally:
        _user32.CloseClipboard()
    return True
