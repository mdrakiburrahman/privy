"""Screen Control's Windows backend against this machine's real desktop (skipped elsewhere)."""

from __future__ import annotations

import ctypes
import os
import sys
import threading

import pytest

from privy.screen import virtual_bounds

pytestmark = pytest.mark.skipif(sys.platform != "win32", reason="the Screen Control backend is Windows-only")

if sys.platform == "win32":
    from ctypes import wintypes

    from privy import screen_windows

#: Keys whose scan codes only exist on Japanese, Korean, and Brazilian keyboard layouts.
LAYOUT_SPECIFIC = {"KanaMode", "Lang1", "Lang2", "Convert", "NonConvert", "IntlYen", "IntlRo", "NumpadComma"}


def _virtual_key(scan: int, extended: bool) -> int:
    user32 = ctypes.WinDLL("user32")
    user32.MapVirtualKeyW.restype = ctypes.c_uint
    user32.MapVirtualKeyW.argtypes = [ctypes.c_uint, ctypes.c_uint]
    return user32.MapVirtualKeyW(scan | (0xE000 if extended else 0), 3)


def test_scan_codes_are_the_keys_windows_expects():
    assert ctypes.sizeof(screen_windows.INPUT) == (40 if ctypes.sizeof(ctypes.c_void_p) == 8 else 28)
    codes = screen_windows.SCANCODES
    assert [
        code for code, spec in codes.items() if code not in LAYOUT_SPECIFIC and not _virtual_key(*spec)
    ] == []
    assert [_virtual_key(*codes[f"F{n}"]) for n in range(1, 25)] == list(range(0x70, 0x88))
    sides = {"ShiftRight": 0xA1, "ControlRight": 0xA3, "AltRight": 0xA5, "MetaLeft": 0x5B, "MetaRight": 0x5C}
    assert {code: _virtual_key(*codes[code]) for code in sides} == sides


@pytest.fixture
def backend():
    supported, reason = screen_windows.support()
    if not supported:
        pytest.skip(reason)
    backend = screen_windows.WindowsScreenBackend()
    yield backend
    backend.release_thread()


def test_listing_displays_leaves_the_calling_threads_dpi_awareness_alone():
    user32 = ctypes.WinDLL("user32")
    user32.GetThreadDpiAwarenessContext.restype = ctypes.c_void_p
    user32.GetAwarenessFromDpiAwarenessContext.argtypes = [ctypes.c_void_p]

    def awareness():
        return user32.GetAwarenessFromDpiAwarenessContext(user32.GetThreadDpiAwarenessContext())

    seen = []

    def probe():
        before = awareness()
        screen_windows.WindowsScreenBackend().monitors()
        seen.append((before, awareness()))

    thread = threading.Thread(target=probe)
    thread.start()
    thread.join()
    assert seen and seen[0][0] == seen[0][1]


def test_every_display_captures_at_its_physical_size(backend):
    displays = backend.monitors()
    assert displays and displays[0].primary and sum(display.primary for display in displays) == 1
    for display in displays:
        frame = backend.capture(display)
        assert (frame.width, frame.height, frame.stride) == (display.width, display.height, display.width * 4)
        assert len(frame.data) == frame.stride * frame.height


@pytest.mark.skipif(
    os.environ.get("PRIVY_TEST_DESKTOP_INPUT") != "1",
    reason="moves the real mouse and borrows the clipboard; set PRIVY_TEST_DESKTOP_INPUT=1",
)
def test_pointer_reaches_every_corner_of_every_display_and_clipboard_round_trips(backend):
    clip = wintypes.RECT()
    ctypes.windll.user32.GetClipCursor(ctypes.byref(clip))
    bounds = virtual_bounds(backend.monitors())
    if (clip.left, clip.top, clip.right - clip.left, clip.bottom - clip.top) != (
        bounds.left,
        bounds.top,
        bounds.width,
        bounds.height,
    ):
        pytest.skip("another app (such as a full-screen game) confines the cursor with ClipCursor")
    cursor = backend.cursor()
    clipboard = backend.clipboard_text()
    try:
        for display in backend.monitors():
            right, bottom = display.left + display.width - 1, display.top + display.height - 1
            middle = (display.left + display.width // 2, display.top + display.height // 2)
            for point in (
                (display.left, display.top),
                (right, display.top),
                (display.left, bottom),
                (right, bottom),
                middle,
            ):
                backend.move(*point)
                assert backend.cursor()[:2] == point, display
        text = "privy ✓ 日本語 🚀\nsecond line"
        backend.set_clipboard_text(text)
        assert backend.clipboard_text() == text
    finally:
        if cursor is not None:
            backend.move(*cursor[:2])
        if clipboard is not None:
            backend.set_clipboard_text(clipboard)
