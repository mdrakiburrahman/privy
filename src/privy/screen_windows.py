"""Windows backend for Screen Control: GDI capture, SendInput, clipboard, cursor, and a banner.

Everything is plain ctypes over user32, gdi32, and kernel32, so the listener needs no native
packages beyond Pillow. Every thread that touches coordinates opts into per-monitor DPI awareness
(v2), so captures, cursor positions, and injected input all use physical pixels on every display.
Keys are injected by scan code from the browser's ``KeyboardEvent.code``, so the remote keyboard
layout decides what a key types, as on a local keyboard.
"""

from __future__ import annotations

import contextlib
import ctypes
import logging
import os
import sys
import threading
from collections.abc import Callable, Iterator
from ctypes import wintypes as wt
from typing import Any

from privy.screen import DesktopUnavailable, DisplayInterrupted, Frame, Monitor

if sys.platform != "win32":  # pragma: no cover - imported only on Windows
    raise ImportError("privy.screen_windows requires Windows")

log = logging.getLogger(__name__)

ULONG_PTR = ctypes.c_size_t
LRESULT = ctypes.c_ssize_t

user32 = ctypes.WinDLL("user32", use_last_error=True)
gdi32 = ctypes.WinDLL("gdi32", use_last_error=True)
kernel32 = ctypes.WinDLL("kernel32", use_last_error=True)
shell32 = ctypes.WinDLL("shell32")
ole32 = ctypes.WinDLL("ole32")


def _fn(library: Any, name: str, restype: Any, *argtypes: Any) -> Any:
    function = getattr(library, name)
    function.restype = restype
    function.argtypes = argtypes
    return function


class MONITORINFOEXW(ctypes.Structure):
    _fields_ = [
        ("cbSize", wt.DWORD),
        ("rcMonitor", wt.RECT),
        ("rcWork", wt.RECT),
        ("dwFlags", wt.DWORD),
        ("szDevice", wt.WCHAR * 32),
    ]


class BITMAPINFOHEADER(ctypes.Structure):
    _fields_ = [
        ("biSize", wt.DWORD),
        ("biWidth", wt.LONG),
        ("biHeight", wt.LONG),
        ("biPlanes", wt.WORD),
        ("biBitCount", wt.WORD),
        ("biCompression", wt.DWORD),
        ("biSizeImage", wt.DWORD),
        ("biXPelsPerMeter", wt.LONG),
        ("biYPelsPerMeter", wt.LONG),
        ("biClrUsed", wt.DWORD),
        ("biClrImportant", wt.DWORD),
    ]


class BITMAPINFO(ctypes.Structure):
    _fields_ = [("bmiHeader", BITMAPINFOHEADER), ("bmiColors", wt.DWORD * 3)]


class CURSORINFO(ctypes.Structure):
    _fields_ = [("cbSize", wt.DWORD), ("flags", wt.DWORD), ("hCursor", wt.HANDLE), ("ptScreenPos", wt.POINT)]


class MOUSEINPUT(ctypes.Structure):
    _fields_ = [
        ("dx", wt.LONG),
        ("dy", wt.LONG),
        ("mouseData", wt.DWORD),
        ("dwFlags", wt.DWORD),
        ("time", wt.DWORD),
        ("dwExtraInfo", ULONG_PTR),
    ]


class KEYBDINPUT(ctypes.Structure):
    _fields_ = [
        ("wVk", wt.WORD),
        ("wScan", wt.WORD),
        ("dwFlags", wt.DWORD),
        ("time", wt.DWORD),
        ("dwExtraInfo", ULONG_PTR),
    ]


class HARDWAREINPUT(ctypes.Structure):
    _fields_ = [("uMsg", wt.DWORD), ("wParamL", wt.WORD), ("wParamH", wt.WORD)]


class _INPUTUNION(ctypes.Union):
    _fields_ = [("mi", MOUSEINPUT), ("ki", KEYBDINPUT), ("hi", HARDWAREINPUT)]


class INPUT(ctypes.Structure):
    _fields_ = [("type", wt.DWORD), ("u", _INPUTUNION)]


class USEROBJECTFLAGS(ctypes.Structure):
    _fields_ = [("fInherit", wt.BOOL), ("fReserved", wt.BOOL), ("dwFlags", wt.DWORD)]


class GUID(ctypes.Structure):
    _fields_ = [("Data1", wt.DWORD), ("Data2", wt.WORD), ("Data3", wt.WORD), ("Data4", ctypes.c_ubyte * 8)]


WNDPROC = ctypes.WINFUNCTYPE(LRESULT, wt.HWND, wt.UINT, wt.WPARAM, wt.LPARAM)


class WNDCLASSEXW(ctypes.Structure):
    _fields_ = [
        ("cbSize", wt.UINT),
        ("style", wt.UINT),
        ("lpfnWndProc", WNDPROC),
        ("cbClsExtra", ctypes.c_int),
        ("cbWndExtra", ctypes.c_int),
        ("hInstance", wt.HINSTANCE),
        ("hIcon", wt.HICON),
        ("hCursor", wt.HANDLE),
        ("hbrBackground", wt.HBRUSH),
        ("lpszMenuName", wt.LPCWSTR),
        ("lpszClassName", wt.LPCWSTR),
        ("hIconSm", wt.HICON),
    ]


class PAINTSTRUCT(ctypes.Structure):
    _fields_ = [
        ("hdc", wt.HDC),
        ("fErase", wt.BOOL),
        ("rcPaint", wt.RECT),
        ("fRestore", wt.BOOL),
        ("fIncUpdate", wt.BOOL),
        ("rgbReserved", ctypes.c_byte * 32),
    ]


MONITORENUMPROC = ctypes.WINFUNCTYPE(wt.BOOL, wt.HMONITOR, wt.HDC, ctypes.POINTER(wt.RECT), wt.LPARAM)

_SetThreadDpiAwarenessContext = getattr(user32, "SetThreadDpiAwarenessContext", None)
if _SetThreadDpiAwarenessContext is not None:
    _SetThreadDpiAwarenessContext.restype = ctypes.c_void_p
    _SetThreadDpiAwarenessContext.argtypes = [ctypes.c_void_p]
_GetDpiForWindow = getattr(user32, "GetDpiForWindow", None)
if _GetDpiForWindow is not None:
    _GetDpiForWindow.restype = wt.UINT
    _GetDpiForWindow.argtypes = [wt.HWND]
_SetWindowDisplayAffinity = getattr(user32, "SetWindowDisplayAffinity", None)
if _SetWindowDisplayAffinity is not None:
    _SetWindowDisplayAffinity.restype = wt.BOOL
    _SetWindowDisplayAffinity.argtypes = [wt.HWND, wt.DWORD]

_EnumDisplayMonitors = _fn(
    user32, "EnumDisplayMonitors", wt.BOOL, wt.HDC, ctypes.c_void_p, MONITORENUMPROC, wt.LPARAM
)
_GetMonitorInfoW = _fn(user32, "GetMonitorInfoW", wt.BOOL, wt.HMONITOR, ctypes.POINTER(MONITORINFOEXW))
_MonitorFromPoint = _fn(user32, "MonitorFromPoint", wt.HMONITOR, wt.POINT, wt.DWORD)
_GetSystemMetrics = _fn(user32, "GetSystemMetrics", ctypes.c_int, ctypes.c_int)
_GetDC = _fn(user32, "GetDC", wt.HDC, wt.HWND)
_ReleaseDC = _fn(user32, "ReleaseDC", ctypes.c_int, wt.HWND, wt.HDC)
_GetCursorInfo = _fn(user32, "GetCursorInfo", wt.BOOL, ctypes.POINTER(CURSORINFO))
_GetCursorPos = _fn(user32, "GetCursorPos", wt.BOOL, ctypes.POINTER(wt.POINT))
_SetCursorPos = _fn(user32, "SetCursorPos", wt.BOOL, ctypes.c_int, ctypes.c_int)
_LoadCursorW = _fn(user32, "LoadCursorW", wt.HANDLE, wt.HINSTANCE, ctypes.c_void_p)
_SetCursor = _fn(user32, "SetCursor", wt.HANDLE, wt.HANDLE)
_SendInput = _fn(user32, "SendInput", wt.UINT, wt.UINT, ctypes.POINTER(INPUT), ctypes.c_int)
_GetKeyState = _fn(user32, "GetKeyState", ctypes.c_short, ctypes.c_int)
_MapVirtualKeyW = _fn(user32, "MapVirtualKeyW", wt.UINT, wt.UINT, wt.UINT)
_OpenClipboard = _fn(user32, "OpenClipboard", wt.BOOL, wt.HWND)
_CloseClipboard = _fn(user32, "CloseClipboard", wt.BOOL)
_EmptyClipboard = _fn(user32, "EmptyClipboard", wt.BOOL)
_GetClipboardData = _fn(user32, "GetClipboardData", wt.HANDLE, wt.UINT)
_SetClipboardData = _fn(user32, "SetClipboardData", wt.HANDLE, wt.UINT, wt.HANDLE)
_IsClipboardFormatAvailable = _fn(user32, "IsClipboardFormatAvailable", wt.BOOL, wt.UINT)
_GetClipboardSequenceNumber = _fn(user32, "GetClipboardSequenceNumber", wt.DWORD)
_GetProcessWindowStation = _fn(user32, "GetProcessWindowStation", wt.HANDLE)
_GetUserObjectInformationW = _fn(
    user32,
    "GetUserObjectInformationW",
    wt.BOOL,
    wt.HANDLE,
    ctypes.c_int,
    ctypes.c_void_p,
    wt.DWORD,
    ctypes.POINTER(wt.DWORD),
)
_OpenInputDesktop = _fn(user32, "OpenInputDesktop", wt.HANDLE, wt.DWORD, wt.BOOL, wt.DWORD)
_CloseDesktop = _fn(user32, "CloseDesktop", wt.BOOL, wt.HANDLE)
_CreateWindowExW = _fn(
    user32,
    "CreateWindowExW",
    wt.HWND,
    wt.DWORD,
    wt.LPCWSTR,
    wt.LPCWSTR,
    wt.DWORD,
    ctypes.c_int,
    ctypes.c_int,
    ctypes.c_int,
    ctypes.c_int,
    wt.HWND,
    wt.HMENU,
    wt.HINSTANCE,
    ctypes.c_void_p,
)
_DestroyWindow = _fn(user32, "DestroyWindow", wt.BOOL, wt.HWND)
_RegisterClassExW = _fn(user32, "RegisterClassExW", wt.ATOM, ctypes.POINTER(WNDCLASSEXW))
_DefWindowProcW = _fn(user32, "DefWindowProcW", LRESULT, wt.HWND, wt.UINT, wt.WPARAM, wt.LPARAM)
_GetMessageW = _fn(user32, "GetMessageW", wt.BOOL, ctypes.POINTER(wt.MSG), wt.HWND, wt.UINT, wt.UINT)
_TranslateMessage = _fn(user32, "TranslateMessage", wt.BOOL, ctypes.POINTER(wt.MSG))
_DispatchMessageW = _fn(user32, "DispatchMessageW", LRESULT, ctypes.POINTER(wt.MSG))
_PostMessageW = _fn(user32, "PostMessageW", wt.BOOL, wt.HWND, wt.UINT, wt.WPARAM, wt.LPARAM)
_PostQuitMessage = _fn(user32, "PostQuitMessage", None, ctypes.c_int)
_ShowWindow = _fn(user32, "ShowWindow", wt.BOOL, wt.HWND, ctypes.c_int)
_SetWindowPos = _fn(
    user32,
    "SetWindowPos",
    wt.BOOL,
    wt.HWND,
    wt.HWND,
    ctypes.c_int,
    ctypes.c_int,
    ctypes.c_int,
    ctypes.c_int,
    wt.UINT,
)
_InvalidateRect = _fn(user32, "InvalidateRect", wt.BOOL, wt.HWND, ctypes.c_void_p, wt.BOOL)
_BeginPaint = _fn(user32, "BeginPaint", wt.HDC, wt.HWND, ctypes.POINTER(PAINTSTRUCT))
_EndPaint = _fn(user32, "EndPaint", wt.BOOL, wt.HWND, ctypes.POINTER(PAINTSTRUCT))
_FillRect = _fn(user32, "FillRect", ctypes.c_int, wt.HDC, ctypes.POINTER(wt.RECT), wt.HBRUSH)
_DrawTextW = _fn(
    user32, "DrawTextW", ctypes.c_int, wt.HDC, wt.LPCWSTR, ctypes.c_int, ctypes.POINTER(wt.RECT), wt.UINT
)
_GetClientRect = _fn(user32, "GetClientRect", wt.BOOL, wt.HWND, ctypes.POINTER(wt.RECT))
_ScreenToClient = _fn(user32, "ScreenToClient", wt.BOOL, wt.HWND, ctypes.POINTER(wt.POINT))

_CreateCompatibleDC = _fn(gdi32, "CreateCompatibleDC", wt.HDC, wt.HDC)
_DeleteDC = _fn(gdi32, "DeleteDC", wt.BOOL, wt.HDC)
_CreateDIBSection = _fn(
    gdi32,
    "CreateDIBSection",
    wt.HBITMAP,
    wt.HDC,
    ctypes.POINTER(BITMAPINFO),
    wt.UINT,
    ctypes.POINTER(ctypes.c_void_p),
    wt.HANDLE,
    wt.DWORD,
)
_SelectObject = _fn(gdi32, "SelectObject", wt.HGDIOBJ, wt.HDC, wt.HGDIOBJ)
_DeleteObject = _fn(gdi32, "DeleteObject", wt.BOOL, wt.HGDIOBJ)
_BitBlt = _fn(
    gdi32,
    "BitBlt",
    wt.BOOL,
    wt.HDC,
    ctypes.c_int,
    ctypes.c_int,
    ctypes.c_int,
    ctypes.c_int,
    wt.HDC,
    ctypes.c_int,
    ctypes.c_int,
    wt.DWORD,
)
_GdiFlush = _fn(gdi32, "GdiFlush", wt.BOOL)
_CreateSolidBrush = _fn(gdi32, "CreateSolidBrush", wt.HBRUSH, wt.COLORREF)
_CreateFontW = _fn(
    gdi32,
    "CreateFontW",
    wt.HFONT,
    ctypes.c_int,
    ctypes.c_int,
    ctypes.c_int,
    ctypes.c_int,
    ctypes.c_int,
    wt.DWORD,
    wt.DWORD,
    wt.DWORD,
    wt.DWORD,
    wt.DWORD,
    wt.DWORD,
    wt.DWORD,
    wt.DWORD,
    wt.LPCWSTR,
)
_SetBkMode = _fn(gdi32, "SetBkMode", ctypes.c_int, wt.HDC, ctypes.c_int)
_SetTextColor = _fn(gdi32, "SetTextColor", wt.COLORREF, wt.HDC, wt.COLORREF)
_GetStockObject = _fn(gdi32, "GetStockObject", wt.HGDIOBJ, ctypes.c_int)
_Ellipse = _fn(gdi32, "Ellipse", wt.BOOL, wt.HDC, ctypes.c_int, ctypes.c_int, ctypes.c_int, ctypes.c_int)
_RoundRect = _fn(
    gdi32,
    "RoundRect",
    wt.BOOL,
    wt.HDC,
    ctypes.c_int,
    ctypes.c_int,
    ctypes.c_int,
    ctypes.c_int,
    ctypes.c_int,
    ctypes.c_int,
)

_GlobalAlloc = _fn(kernel32, "GlobalAlloc", wt.HGLOBAL, wt.UINT, ctypes.c_size_t)
_GlobalLock = _fn(kernel32, "GlobalLock", ctypes.c_void_p, wt.HGLOBAL)
_GlobalUnlock = _fn(kernel32, "GlobalUnlock", wt.BOOL, wt.HGLOBAL)
_GlobalFree = _fn(kernel32, "GlobalFree", wt.HGLOBAL, wt.HGLOBAL)
_GlobalSize = _fn(kernel32, "GlobalSize", ctypes.c_size_t, wt.HGLOBAL)
_ProcessIdToSessionId = _fn(kernel32, "ProcessIdToSessionId", wt.BOOL, wt.DWORD, ctypes.POINTER(wt.DWORD))
_GetCurrentProcessId = _fn(kernel32, "GetCurrentProcessId", wt.DWORD)
_GetModuleHandleW = _fn(kernel32, "GetModuleHandleW", wt.HMODULE, wt.LPCWSTR)
_SHGetKnownFolderPath = _fn(
    shell32,
    "SHGetKnownFolderPath",
    ctypes.c_long,
    ctypes.POINTER(GUID),
    wt.DWORD,
    wt.HANDLE,
    ctypes.POINTER(ctypes.c_wchar_p),
)
_CoTaskMemFree = _fn(ole32, "CoTaskMemFree", None, ctypes.c_void_p)

SRCCOPY = 0x00CC0020
SM_SWAPBUTTON = 23
SM_XVIRTUALSCREEN, SM_YVIRTUALSCREEN, SM_CXVIRTUALSCREEN, SM_CYVIRTUALSCREEN = 76, 77, 78, 79
MONITORINFOF_PRIMARY = 1
CURSOR_SHOWING = 1
INPUT_MOUSE, INPUT_KEYBOARD = 0, 1
MOUSEEVENTF_MOVE = 0x0001
MOUSEEVENTF_WHEEL = 0x0800
MOUSEEVENTF_HWHEEL = 0x1000
MOUSEEVENTF_VIRTUALDESK = 0x4000
MOUSEEVENTF_ABSOLUTE = 0x8000
KEYEVENTF_EXTENDEDKEY = 0x0001
KEYEVENTF_KEYUP = 0x0002
KEYEVENTF_UNICODE = 0x0004
KEYEVENTF_SCANCODE = 0x0008
VK_TAB, VK_RETURN, VK_CAPITAL, VK_NUMLOCK = 0x09, 0x0D, 0x14, 0x90
CF_UNICODETEXT = 13
GMEM_MOVEABLE = 0x0002
UOI_FLAGS, UOI_NAME, WSF_VISIBLE = 1, 2, 1
DESKTOP_READOBJECTS = 0x0001
WDA_EXCLUDEFROMCAPTURE = 0x00000011
HWND_MESSAGE = -3
#: Mouse buttons as (down flag, up flag, mouseData).
_BUTTONS = {
    "left": (0x0002, 0x0004, 0),
    "right": (0x0008, 0x0010, 0),
    "middle": (0x0020, 0x0040, 0),
    "x1": (0x0080, 0x0100, 1),
    "x2": (0x0080, 0x0100, 2),
}
_FOLDERID_DOWNLOADS = GUID(
    0x374DE290, 0x123F, 0x4565, (ctypes.c_ubyte * 8)(0x91, 0x64, 0x39, 0xC4, 0x92, 0x5E, 0x46, 0x7B)
)

#: ``KeyboardEvent.code`` to set-1 scan code and whether it carries the E0 (extended) prefix.
SCANCODES: dict[str, tuple[int, bool]] = {
    "Escape": (0x01, False),
    **{f"Digit{n}": (0x01 + n, False) for n in range(1, 10)},
    "Digit0": (0x0B, False),
    "Minus": (0x0C, False),
    "Equal": (0x0D, False),
    "Backspace": (0x0E, False),
    "Tab": (0x0F, False),
    **{f"Key{c}": (code, False) for code, c in enumerate("QWERTYUIOP", 0x10)},
    "BracketLeft": (0x1A, False),
    "BracketRight": (0x1B, False),
    "Enter": (0x1C, False),
    "ControlLeft": (0x1D, False),
    **{f"Key{c}": (code, False) for code, c in enumerate("ASDFGHJKL", 0x1E)},
    "Semicolon": (0x27, False),
    "Quote": (0x28, False),
    "Backquote": (0x29, False),
    "ShiftLeft": (0x2A, False),
    "Backslash": (0x2B, False),
    **{f"Key{c}": (code, False) for code, c in enumerate("ZXCVBNM", 0x2C)},
    "Comma": (0x33, False),
    "Period": (0x34, False),
    "Slash": (0x35, False),
    "ShiftRight": (0x36, False),
    "NumpadMultiply": (0x37, False),
    "AltLeft": (0x38, False),
    "Space": (0x39, False),
    "CapsLock": (0x3A, False),
    **{f"F{n}": (0x3A + n, False) for n in range(1, 11)},
    "ScrollLock": (0x46, False),
    "Numpad7": (0x47, False),
    "Numpad8": (0x48, False),
    "Numpad9": (0x49, False),
    "NumpadSubtract": (0x4A, False),
    "Numpad4": (0x4B, False),
    "Numpad5": (0x4C, False),
    "Numpad6": (0x4D, False),
    "NumpadAdd": (0x4E, False),
    "Numpad1": (0x4F, False),
    "Numpad2": (0x50, False),
    "Numpad3": (0x51, False),
    "Numpad0": (0x52, False),
    "NumpadDecimal": (0x53, False),
    "IntlBackslash": (0x56, False),
    "F11": (0x57, False),
    "F12": (0x58, False),
    "NumpadEqual": (0x59, False),
    **{f"F{n}": (0x57 + n, False) for n in range(13, 24)},
    "KanaMode": (0x70, False),
    "Lang2": (0x71, False),
    "Lang1": (0x72, False),
    "IntlRo": (0x73, False),
    "F24": (0x76, False),
    "Convert": (0x79, False),
    "NonConvert": (0x7B, False),
    "IntlYen": (0x7D, False),
    "NumpadComma": (0x7E, False),
    "NumpadEnter": (0x1C, True),
    "ControlRight": (0x1D, True),
    "NumpadDivide": (0x35, True),
    "AltRight": (0x38, True),
    "Home": (0x47, True),
    "ArrowUp": (0x48, True),
    "PageUp": (0x49, True),
    "ArrowLeft": (0x4B, True),
    "ArrowRight": (0x4D, True),
    "End": (0x4F, True),
    "ArrowDown": (0x50, True),
    "PageDown": (0x51, True),
    "Insert": (0x52, True),
    "Delete": (0x53, True),
    "MetaLeft": (0x5B, True),
    "MetaRight": (0x5C, True),
    "ContextMenu": (0x5D, True),
}
#: Keys sent as virtual keys (and whether extended), where scan codes do not map back reliably.
VIRTUAL_KEYS: dict[str, tuple[int, bool]] = {
    "PrintScreen": (0x2C, True),
    "Pause": (0x13, False),
    "NumLock": (0x90, True),
    "AudioVolumeMute": (0xAD, True),
    "AudioVolumeDown": (0xAE, True),
    "AudioVolumeUp": (0xAF, True),
    "MediaTrackNext": (0xB0, True),
    "MediaTrackPrevious": (0xB1, True),
    "MediaStop": (0xB2, True),
    "MediaPlayPause": (0xB3, True),
    "BrowserBack": (0xA6, True),
    "BrowserForward": (0xA7, True),
    "BrowserRefresh": (0xA8, True),
    "BrowserHome": (0xAC, True),
}
#: Standard system cursor resource ids and the CSS cursor the browser shows for them.
_CURSORS = {
    32512: "default",
    32513: "text",
    32514: "wait",
    32515: "crosshair",
    32516: "default",
    32642: "nwse-resize",
    32643: "nesw-resize",
    32644: "ew-resize",
    32645: "ns-resize",
    32646: "move",
    32648: "not-allowed",
    32649: "pointer",
    32650: "progress",
    32651: "help",
}

_tls = threading.local()


def dpi_aware() -> None:
    """Make the calling thread per-monitor DPI aware (v2) so coordinates are physical pixels.

    Only Screen Control's own threads call this: other listener threads run submitted code, which
    keeps the process's own DPI behavior.
    """
    if getattr(_tls, "dpi_aware", False):
        return
    _tls.dpi_aware = True
    if _SetThreadDpiAwarenessContext is not None and _SetThreadDpiAwarenessContext(ctypes.c_void_p(-4)):
        return
    try:
        ctypes.windll.shcore.SetProcessDpiAwareness(2)
    except (AttributeError, OSError):
        user32.SetProcessDPIAware()


@contextlib.contextmanager
def _physical_pixels() -> Iterator[None]:
    """Per-monitor DPI awareness for one call on any thread, restoring that thread's setting."""
    if getattr(_tls, "dpi_aware", False) or _SetThreadDpiAwarenessContext is None:
        dpi_aware()
        yield
        return
    previous = _SetThreadDpiAwarenessContext(ctypes.c_void_p(-4))
    try:
        yield
    finally:
        if previous:
            _SetThreadDpiAwarenessContext(ctypes.c_void_p(previous))


def support() -> tuple[bool, str | None]:
    """Whether this process can share an interactive desktop, and why not."""
    try:
        import PIL.Image  # noqa: F401
    except ImportError:
        return False, "Screen Control requires Pillow"
    session = wt.DWORD()
    if _ProcessIdToSessionId(_GetCurrentProcessId(), ctypes.byref(session)) and session.value == 0:
        return False, "no interactive desktop (the listener runs in session 0)"
    flags = USEROBJECTFLAGS()
    needed = wt.DWORD()
    station = _GetProcessWindowStation()
    if (
        station
        and _GetUserObjectInformationW(
            station, UOI_FLAGS, ctypes.byref(flags), ctypes.sizeof(flags), ctypes.byref(needed)
        )
        and not flags.dwFlags & WSF_VISIBLE
    ):
        return False, "no interactive desktop (the listener runs in a non-interactive window station)"
    return True, None


def monitors() -> list[Monitor]:
    """Attached displays in physical pixels, primary first, then left to right and top to bottom."""
    found: list[Monitor] = []

    def collect(handle: Any, _dc: Any, _rect: Any, _data: Any) -> bool:
        info = MONITORINFOEXW()
        info.cbSize = ctypes.sizeof(info)
        if _GetMonitorInfoW(handle, ctypes.byref(info)):
            rect = info.rcMonitor
            found.append(
                Monitor(
                    rect.left,
                    rect.top,
                    rect.right - rect.left,
                    rect.bottom - rect.top,
                    bool(info.dwFlags & MONITORINFOF_PRIMARY),
                    info.szDevice,
                )
            )
        return True

    with _physical_pixels():
        _EnumDisplayMonitors(None, None, MONITORENUMPROC(collect), 0)
    found.sort(key=lambda m: (not m.primary, m.left, m.top))
    return found


def desktop_available() -> bool:
    """False while the workstation is locked or a secure desktop (such as UAC) has the input."""
    handle = _OpenInputDesktop(0, False, DESKTOP_READOBJECTS)
    if not handle:
        return False
    try:
        name = ctypes.create_unicode_buffer(256)
        needed = wt.DWORD()
        if not _GetUserObjectInformationW(handle, UOI_NAME, name, ctypes.sizeof(name), ctypes.byref(needed)):
            return False
        return name.value.lower() == "default"
    finally:
        _CloseDesktop(handle)


class _GdiCapture:
    """Per-thread GDI capture into one reusable, top-down, 32-bit DIB section."""

    def __init__(self) -> None:
        dpi_aware()
        self._screen = _GetDC(None)
        if not self._screen:
            raise DesktopUnavailable("no screen device context")
        self._memory = _CreateCompatibleDC(self._screen)
        self._bitmap: Any = None
        self._previous: Any = None
        self._buffer: Any = None
        self._size = (0, 0)

    def grab(self, rect: Monitor) -> Frame:
        if (rect.width, rect.height) != self._size:
            self._allocate(rect.width, rect.height)
        ctypes.set_last_error(0)
        if not _BitBlt(
            self._memory, 0, 0, rect.width, rect.height, self._screen, rect.left, rect.top, SRCCOPY
        ):
            error = ctypes.get_last_error()
            if error == 6:  # ERROR_INVALID_HANDLE also occurs when RDP suspends display updates.
                raise DisplayInterrupted("display capture interrupted (error 6)")
            raise DesktopUnavailable(f"screen capture failed (error {error})")
        _GdiFlush()
        return Frame(rect.width, rect.height, rect.width * 4, self._buffer)

    def _allocate(self, width: int, height: int) -> None:
        self._free_bitmap()
        info = BITMAPINFO()
        header = info.bmiHeader
        header.biSize = ctypes.sizeof(BITMAPINFOHEADER)
        header.biWidth = width
        header.biHeight = -height
        header.biPlanes = 1
        header.biBitCount = 32
        bits = ctypes.c_void_p()
        bitmap = _CreateDIBSection(self._memory, ctypes.byref(info), 0, ctypes.byref(bits), None, 0)
        if not bitmap or not bits.value:
            raise DesktopUnavailable("cannot allocate a capture bitmap")
        self._previous = _SelectObject(self._memory, bitmap)
        self._bitmap = bitmap
        self._buffer = (ctypes.c_char * (width * height * 4)).from_address(bits.value)
        self._size = (width, height)

    def _free_bitmap(self) -> None:
        if self._bitmap:
            _SelectObject(self._memory, self._previous)
            _DeleteObject(self._bitmap)
        self._bitmap = self._previous = self._buffer = None
        self._size = (0, 0)

    def close(self) -> None:
        self._free_bitmap()
        if self._memory:
            _DeleteDC(self._memory)
            self._memory = None
        if self._screen:
            _ReleaseDC(None, self._screen)
            self._screen = None


def _mouse(flags: int, dx: int = 0, dy: int = 0, data: int = 0) -> INPUT:
    item = INPUT(type=INPUT_MOUSE)
    item.u.mi = MOUSEINPUT(dx, dy, data & 0xFFFFFFFF, flags, 0, 0)
    return item


def _key(vk: int = 0, scan: int = 0, flags: int = 0) -> INPUT:
    item = INPUT(type=INPUT_KEYBOARD)
    item.u.ki = KEYBDINPUT(vk, scan, flags, 0, 0)
    return item


def _send(*items: INPUT) -> int:
    if not items:
        return 0
    array = (INPUT * len(items))(*items)
    return _SendInput(len(items), array, ctypes.sizeof(INPUT))


def _open_clipboard(owner: Any) -> bool:
    for _ in range(25):
        if _OpenClipboard(owner):
            return True
        threading.Event().wait(0.02)
    return False


class WindowsScreenBackend:
    """Capture, input, cursor, and clipboard for the interactive desktop this process runs on."""

    def __init__(self) -> None:
        self._cursor_shapes: dict[int, str] | None = None

    def monitors(self) -> list[Monitor]:
        return monitors()

    def capture(self, rect: Monitor) -> Frame:
        capture = getattr(_tls, "capture", None)
        if capture is None:
            capture = _tls.capture = _GdiCapture()
        return capture.grab(rect)

    def release_thread(self) -> None:
        capture = getattr(_tls, "capture", None)
        if capture is not None:
            capture.close()
            _tls.capture = None

    def desktop_available(self) -> bool:
        return desktop_available()

    def cursor(self) -> tuple[int, int, bool, str] | None:
        dpi_aware()
        info = CURSORINFO()
        info.cbSize = ctypes.sizeof(info)
        if not _GetCursorInfo(ctypes.byref(info)):
            return None
        if self._cursor_shapes is None:
            self._cursor_shapes = {
                handle: shape
                for resource, shape in _CURSORS.items()
                if (handle := _LoadCursorW(None, ctypes.c_void_p(resource)))
            }
        shape = self._cursor_shapes.get(info.hCursor or 0, "default")
        return info.ptScreenPos.x, info.ptScreenPos.y, bool(info.flags & CURSOR_SHOWING), shape

    def move(self, x: int, y: int) -> None:
        dpi_aware()
        left, top = _GetSystemMetrics(SM_XVIRTUALSCREEN), _GetSystemMetrics(SM_YVIRTUALSCREEN)
        width, height = _GetSystemMetrics(SM_CXVIRTUALSCREEN), _GetSystemMetrics(SM_CYVIRTUALSCREEN)
        nx = round((x - left) * 65535 / max(1, width - 1))
        ny = round((y - top) * 65535 / max(1, height - 1))
        _send(_mouse(MOUSEEVENTF_MOVE | MOUSEEVENTF_ABSOLUTE | MOUSEEVENTF_VIRTUALDESK, nx, ny))
        point = wt.POINT()
        if _GetCursorPos(ctypes.byref(point)) and (point.x, point.y) != (x, y):
            _SetCursorPos(x, y)

    def button(self, name: str, down: bool) -> None:
        if name in ("left", "right") and _GetSystemMetrics(SM_SWAPBUTTON):
            name = "right" if name == "left" else "left"
        pressed, released, data = _BUTTONS[name]
        _send(_mouse(pressed if down else released, data=data))

    def wheel(self, dx: int, dy: int) -> None:
        items = []
        if dy:
            items.append(_mouse(MOUSEEVENTF_WHEEL, data=-dy))
        if dx:
            items.append(_mouse(MOUSEEVENTF_HWHEEL, data=dx))
        _send(*items)

    def key(self, code: str, down: bool) -> bool:
        release = 0 if down else KEYEVENTF_KEYUP
        if code in VIRTUAL_KEYS:
            vk, extended = VIRTUAL_KEYS[code]
            flags = release | (KEYEVENTF_EXTENDEDKEY if extended else 0)
            _send(_key(vk=vk, scan=_MapVirtualKeyW(vk, 0) & 0xFF, flags=flags))
            return True
        spec = SCANCODES.get(code)
        if spec is None:
            return False
        scan, extended = spec
        _send(
            _key(scan=scan, flags=KEYEVENTF_SCANCODE | release | (KEYEVENTF_EXTENDEDKEY if extended else 0))
        )
        return True

    def text(self, value: str) -> None:
        items: list[INPUT] = []
        for char in value.replace("\r\n", "\n").replace("\r", "\n"):
            if char in "\n\t":
                vk = VK_RETURN if char == "\n" else VK_TAB
                items += [_key(vk=vk), _key(vk=vk, flags=KEYEVENTF_KEYUP)]
                continue
            encoded = char.encode("utf-16-le", "surrogatepass")
            for index in range(0, len(encoded), 2):
                unit = int.from_bytes(encoded[index : index + 2], "little")
                items += [
                    _key(scan=unit, flags=KEYEVENTF_UNICODE),
                    _key(scan=unit, flags=KEYEVENTF_UNICODE | KEYEVENTF_KEYUP),
                ]
        for start in range(0, len(items), 256):
            _send(*items[start : start + 256])

    def set_locks(self, caps: bool | None, num: bool | None) -> None:
        for vk, wanted, extended in ((VK_CAPITAL, caps, 0), (VK_NUMLOCK, num, KEYEVENTF_EXTENDEDKEY)):
            if wanted is not None and bool(_GetKeyState(vk) & 1) != wanted:
                _send(_key(vk=vk, flags=extended), _key(vk=vk, flags=extended | KEYEVENTF_KEYUP))

    def clipboard_sequence(self) -> int:
        return int(_GetClipboardSequenceNumber())

    def clipboard_text(self) -> str | None:
        if not _open_clipboard(None):
            raise OSError("the clipboard is in use by another application")
        try:
            if not _IsClipboardFormatAvailable(CF_UNICODETEXT):
                return None
            handle = _GetClipboardData(CF_UNICODETEXT)
            if not handle:
                return None
            pointer = _GlobalLock(handle)
            if not pointer:
                return None
            try:
                characters = min(_GlobalSize(handle) // 2, 4 * 1024 * 1024)
                text = ctypes.wstring_at(pointer, characters).split("\0", 1)[0]
            finally:
                _GlobalUnlock(handle)
        finally:
            _CloseClipboard()
        return text.replace("\r\n", "\n")

    def set_clipboard_text(self, text: str) -> None:
        owner = _CreateWindowExW(
            0, "STATIC", None, 0, 0, 0, 0, 0, ctypes.c_void_p(HWND_MESSAGE), None, None, None
        )
        try:
            if not _open_clipboard(owner):
                raise OSError("the clipboard is in use by another application")
            try:
                _EmptyClipboard()
                data = ctypes.create_unicode_buffer(text.replace("\r\n", "\n").replace("\n", "\r\n"))
                size = ctypes.sizeof(data)
                handle = _GlobalAlloc(GMEM_MOVEABLE, size)
                if not handle:
                    raise MemoryError("cannot allocate clipboard memory")
                pointer = _GlobalLock(handle)
                ctypes.memmove(pointer, data, size)
                _GlobalUnlock(handle)
                if not _SetClipboardData(CF_UNICODETEXT, handle):
                    _GlobalFree(handle)
                    raise OSError(f"setting the clipboard failed (error {ctypes.get_last_error()})")
            finally:
                _CloseClipboard()
        finally:
            if owner:
                _DestroyWindow(owner)

    def downloads_dir(self) -> str | None:
        path = ctypes.c_wchar_p()
        if _SHGetKnownFolderPath(ctypes.byref(_FOLDERID_DOWNLOADS), 0, None, ctypes.byref(path)) == 0:
            try:
                return path.value
            finally:
                _CoTaskMemFree(path)
        profile = os.environ.get("USERPROFILE")
        return os.path.join(profile, "Downloads") if profile else None


# ---- session banner ---------------------------------------------------------------------------

WM_DESTROY, WM_PAINT, WM_SETCURSOR, WM_MOUSEACTIVATE = 0x0002, 0x000F, 0x0020, 0x0021
WM_NCHITTEST, WM_LBUTTONUP, WM_DPICHANGED = 0x0084, 0x0202, 0x02E0
WM_APP_UPDATE, WM_APP_QUIT = 0x8001, 0x8002
WS_POPUP = 0x80000000
WS_EX_TOPMOST, WS_EX_TOOLWINDOW, WS_EX_NOACTIVATE = 0x00000008, 0x00000080, 0x08000000
SWP_NOACTIVATE, SWP_SHOWWINDOW = 0x0010, 0x0040
SW_HIDE = 0
HTCLIENT, HTCAPTION, MA_NOACTIVATE = 1, 2, 3
DT_CENTER, DT_VCENTER, DT_SINGLELINE, DT_NOPREFIX, DT_END_ELLIPSIS = 0x1, 0x4, 0x20, 0x800, 0x8000
BANNER_CLASS = "PrivyScreenControlBanner"
_BANNERS: dict[int, SessionBanner] = {}
_REGISTERED = threading.Lock()
_registered_class = False


def _rgb(red: int, green: int, blue: int) -> int:
    return red | (green << 8) | (blue << 16)


def _signed_words(value: int) -> tuple[int, int]:
    return ctypes.c_short(value & 0xFFFF).value, ctypes.c_short((value >> 16) & 0xFFFF).value


@WNDPROC
def _banner_proc(hwnd: Any, message: int, wparam: int, lparam: int) -> int:
    banner = _BANNERS.get(hwnd or 0)
    if banner is not None:
        handled = banner._message(hwnd, message, wparam, lparam)
        if handled is not None:
            return handled
    return _DefWindowProcW(hwnd, message, wparam, lparam)


class SessionBanner:
    """A small topmost strip on the shared machine: who is connected, and a Stop button.

    It never takes focus, can be dragged aside, and asks Windows to leave it out of screen
    captures (Windows 10 2004+), so the viewer does not see it over the content.
    """

    def __init__(self, on_stop: Callable[[], None]) -> None:
        self._on_stop = on_stop
        self._lock = threading.Lock()
        self._text = ""
        self._hwnd: int | None = None
        self._thread: threading.Thread | None = None
        self._ready = threading.Event()
        self._dpi = 96
        self._button = wt.RECT()
        self._brushes: dict[str, Any] = {}
        self._font: Any = None
        self.excluded_from_capture = False

    @property
    def hwnd(self) -> int | None:
        return self._hwnd

    def update(self, text: str) -> None:
        start = False
        with self._lock:
            self._text = text
            if text and self._thread is None:
                self._thread = threading.Thread(target=self._run, name="privy-screen-banner", daemon=True)
                start = True
        if start:
            self._thread.start()
            self._ready.wait(5)
        if self._hwnd:
            _PostMessageW(self._hwnd, WM_APP_UPDATE, 0, 0)

    def close(self) -> None:
        if self._hwnd:
            _PostMessageW(self._hwnd, WM_APP_QUIT, 0, 0)
        if self._thread is not None:
            self._thread.join(5)

    def _scale(self, value: float) -> int:
        return round(value * self._dpi / 96)

    def _run(self) -> None:
        global _registered_class
        try:
            dpi_aware()
            instance = _GetModuleHandleW(None)
            with _REGISTERED:
                if not _registered_class:
                    window_class = WNDCLASSEXW()
                    window_class.cbSize = ctypes.sizeof(WNDCLASSEXW)
                    window_class.lpfnWndProc = _banner_proc
                    window_class.hInstance = instance
                    window_class.hCursor = _LoadCursorW(None, ctypes.c_void_p(32512))
                    window_class.lpszClassName = BANNER_CLASS
                    if not _RegisterClassExW(ctypes.byref(window_class)) and ctypes.get_last_error() != 1410:
                        raise OSError(f"RegisterClassExW failed ({ctypes.get_last_error()})")
                    _registered_class = True
            hwnd = _CreateWindowExW(
                WS_EX_TOPMOST | WS_EX_TOOLWINDOW | WS_EX_NOACTIVATE,
                BANNER_CLASS,
                "privy Screen Control",
                WS_POPUP,
                0,
                0,
                1,
                1,
                None,
                None,
                instance,
                None,
            )
            if not hwnd:
                raise OSError(f"CreateWindowExW failed ({ctypes.get_last_error()})")
            _BANNERS[hwnd] = self
            self._hwnd = hwnd
            if _GetDpiForWindow is not None:
                self._dpi = _GetDpiForWindow(hwnd) or 96
            if _SetWindowDisplayAffinity is not None:
                self.excluded_from_capture = bool(_SetWindowDisplayAffinity(hwnd, WDA_EXCLUDEFROMCAPTURE))
            try:
                preference = ctypes.c_int(2)
                ctypes.windll.dwmapi.DwmSetWindowAttribute(hwnd, 33, ctypes.byref(preference), 4)
            except (AttributeError, OSError):
                pass
            self._make_gdi_objects()
        except Exception:  # noqa: BLE001 - the banner is a courtesy, never fatal
            log.exception("The Screen Control banner could not be created")
            self._ready.set()
            return
        self._ready.set()
        message = wt.MSG()
        while _GetMessageW(ctypes.byref(message), None, 0, 0) > 0:
            _TranslateMessage(ctypes.byref(message))
            _DispatchMessageW(ctypes.byref(message))
        _BANNERS.pop(hwnd, None)
        self._hwnd = None

    def _make_gdi_objects(self) -> None:
        for brush in self._brushes.values():
            _DeleteObject(brush)
        if self._font:
            _DeleteObject(self._font)
        self._brushes = {
            "background": _CreateSolidBrush(_rgb(0x18, 0x23, 0x2E)),
            "dot": _CreateSolidBrush(_rgb(0xE5, 0x48, 0x4D)),
            "button": _CreateSolidBrush(_rgb(0xC4, 0x31, 0x4B)),
        }
        self._font = _CreateFontW(-self._scale(13), 0, 0, 0, 600, 0, 0, 0, 1, 0, 0, 5, 0, "Segoe UI")

    def _layout(self, hwnd: Any) -> None:
        width, height = self._scale(560), self._scale(44)
        primary = MONITORINFOEXW()
        primary.cbSize = ctypes.sizeof(primary)
        _GetMonitorInfoW(_MonitorFromPoint(wt.POINT(0, 0), 1), ctypes.byref(primary))
        work = primary.rcWork
        x = work.left + (work.right - work.left - width) // 2
        y = work.top + self._scale(8)
        _SetWindowPos(hwnd, ctypes.c_void_p(-1), x, y, width, height, SWP_NOACTIVATE | SWP_SHOWWINDOW)
        self._button = wt.RECT(
            width - self._scale(84),
            (height - self._scale(28)) // 2,
            width - self._scale(10),
            (height + self._scale(28)) // 2,
        )

    def _in_button(self, x: int, y: int) -> bool:
        button = self._button
        return button.left <= x < button.right and button.top <= y < button.bottom

    def _message(self, hwnd: Any, message: int, wparam: int, lparam: int) -> int | None:
        if message == WM_APP_UPDATE:
            with self._lock:
                text = self._text
            if text:
                self._layout(hwnd)
                _InvalidateRect(hwnd, None, True)
            else:
                _ShowWindow(hwnd, SW_HIDE)
            return 0
        if message == WM_APP_QUIT:
            _DestroyWindow(hwnd)
            return 0
        if message == WM_PAINT:
            self._paint(hwnd)
            return 0
        if message == WM_NCHITTEST:
            point = wt.POINT(*_signed_words(lparam))
            _ScreenToClient(hwnd, ctypes.byref(point))
            return HTCLIENT if self._in_button(point.x, point.y) else HTCAPTION
        if message == WM_SETCURSOR and (lparam & 0xFFFF) == HTCLIENT:
            _SetCursor(_LoadCursorW(None, ctypes.c_void_p(32649)))
            return 1
        if message == WM_MOUSEACTIVATE:
            return MA_NOACTIVATE
        if message == WM_LBUTTONUP:
            if self._in_button(*_signed_words(lparam)):
                threading.Thread(target=self._on_stop, name="privy-screen-stop", daemon=True).start()
            return 0
        if message == WM_DPICHANGED:
            self._dpi = wparam & 0xFFFF or 96
            self._make_gdi_objects()
            self._layout(hwnd)
            _InvalidateRect(hwnd, None, True)
            return 0
        if message == WM_DESTROY:
            for brush in self._brushes.values():
                _DeleteObject(brush)
            if self._font:
                _DeleteObject(self._font)
            self._brushes, self._font = {}, None
            _PostQuitMessage(0)
            return 0
        return None

    def _paint(self, hwnd: Any) -> None:
        paint = PAINTSTRUCT()
        dc = _BeginPaint(hwnd, ctypes.byref(paint))
        try:
            client = wt.RECT()
            _GetClientRect(hwnd, ctypes.byref(client))
            _FillRect(dc, ctypes.byref(client), self._brushes["background"])
            null_pen = _GetStockObject(8)
            old_pen = _SelectObject(dc, null_pen)
            old_brush = _SelectObject(dc, self._brushes["dot"])
            middle, radius = client.bottom // 2, self._scale(5)
            _Ellipse(dc, self._scale(16) - radius, middle - radius, self._scale(16) + radius, middle + radius)
            _SelectObject(dc, self._brushes["button"])
            button, corner = self._button, self._scale(8)
            _RoundRect(dc, button.left, button.top, button.right, button.bottom, corner, corner)
            _SelectObject(dc, old_brush)
            _SelectObject(dc, old_pen)
            old_font = _SelectObject(dc, self._font)
            _SetBkMode(dc, 1)
            _SetTextColor(dc, _rgb(0xFF, 0xFF, 0xFF))
            with self._lock:
                text = self._text
            area = wt.RECT(self._scale(30), 0, button.left - self._scale(10), client.bottom)
            flags = DT_SINGLELINE | DT_VCENTER | DT_NOPREFIX
            _DrawTextW(dc, text, -1, ctypes.byref(area), flags | DT_END_ELLIPSIS)
            label = wt.RECT(button.left, button.top, button.right, button.bottom)
            _DrawTextW(dc, "Stop", -1, ctypes.byref(label), flags | DT_CENTER)
            _SelectObject(dc, old_font)
        finally:
            _EndPaint(hwnd, ctypes.byref(paint))
