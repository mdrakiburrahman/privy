"""In-memory Screen Control transport and a synthetic desktop for tests (no Relay, no real screen)."""

from __future__ import annotations

import collections
import json
import struct
import threading
import time
from typing import Any

from privy._wschannel import ChannelClosed
from privy.screen import Frame, Monitor

PRIMARY = Monitor(0, 0, 640, 360, primary=True, name="SYNTHETIC1")
LEFT = Monitor(-480, 40, 480, 640, name="SYNTHETIC2")
BACKGROUNDS = {PRIMARY.name: (40, 90, 160), LEFT.name: (150, 70, 40)}
MARK = 12


class MemoryChannel:
    """One end of an in-process channel with :class:`privy._wschannel.WebSocketChannel`'s interface."""

    def __init__(self) -> None:
        self._cond = threading.Condition()
        self._inbox: collections.deque[str | bytes] = collections.deque()
        self._reason: str | None = None
        self.peer: MemoryChannel | None = None
        self.sent: list[str | bytes] = []
        self.last_received = time.monotonic()

    @classmethod
    def pair(cls) -> tuple[MemoryChannel, MemoryChannel]:
        left, right = cls(), cls()
        left.peer, right.peer = right, left
        return left, right

    @property
    def closed(self) -> bool:
        with self._cond:
            return self._reason is not None

    @property
    def closed_reason(self) -> str | None:
        with self._cond:
            return self._reason

    def send(self, message: str | bytes) -> None:
        with self._cond:
            if self._reason is not None:
                raise ChannelClosed(self._reason)
            self.sent.append(message)
        assert self.peer is not None
        self.peer._deliver(message)

    def _deliver(self, message: str | bytes) -> None:
        with self._cond:
            if self._reason is None:
                self._inbox.append(message)
                self.last_received = time.monotonic()
                self._cond.notify_all()

    def recv(self, timeout: float | None = None) -> str | bytes | None:
        deadline = None if timeout is None else time.monotonic() + timeout
        with self._cond:
            while not self._inbox:
                if self._reason is not None:
                    raise ChannelClosed(self._reason)
                remaining = None if deadline is None else deadline - time.monotonic()
                if remaining is not None and remaining <= 0:
                    return None
                self._cond.wait(remaining)
            return self._inbox.popleft()

    def close(self, reason: str = "closed") -> None:
        self._finish(reason)
        if self.peer is not None:
            self.peer._finish("closed by peer")

    def _finish(self, reason: str) -> None:
        with self._cond:
            if self._reason is None:
                self._reason = reason
            self._cond.notify_all()

    def pending_send_bytes(self) -> int:
        return 0


class SyntheticDesktop:
    """Two displays drawn from solid colours; a white square marks every pressed mouse button.

    Input is recorded in physical virtual-desktop pixels, so tests can check the hub's and the
    listener's coordinate mapping, and the marks prove that a click reached the screen.
    """

    def __init__(self, displays: list[Monitor] | None = None) -> None:
        self.displays = displays or [PRIMARY, LEFT]
        self.lock = threading.Lock()
        self.events: list[tuple[Any, ...]] = []
        self.marks: list[tuple[int, int]] = []
        self.pressed_keys: set[str] = set()
        self.pressed_buttons: set[str] = set()
        self.position = (100, 100)
        self.shape = "default"
        self.clipboard: str | None = "synthetic clipboard"
        self.sequence = 1
        self.available = True
        self.captures = 0

    # ---- capture -------------------------------------------------------------------------------

    def monitors(self) -> list[Monitor]:
        return list(self.displays)

    def capture(self, rect: Monitor) -> Frame:
        with self.lock:
            self.captures += 1
            marks = list(self.marks)
        stride = rect.width * 4
        data = bytearray()
        for row in range(rect.height):
            y = rect.top + row
            line = bytearray(stride)
            for display in self.displays:
                left = max(rect.left, display.left)
                right = min(rect.left + rect.width, display.left + display.width)
                if not display.top <= y < display.top + display.height or left >= right:
                    continue
                blue, green, red = BACKGROUNDS.get(display.name, (90, 90, 90))
                line[(left - rect.left) * 4 : (right - rect.left) * 4] = bytes((blue, green, red, 0)) * (
                    right - left
                )
            data += line
        for x, y in marks:
            for my in range(max(y - rect.top, 0), min(y - rect.top + MARK, rect.height)):
                start = max(x - rect.left, 0)
                end = min(x - rect.left + MARK, rect.width)
                if start < end:
                    data[my * stride + start * 4 : my * stride + end * 4] = b"\xff\xff\xff\x00" * (
                        end - start
                    )
        return Frame(rect.width, rect.height, stride, data)

    def release_thread(self) -> None:
        pass

    def desktop_available(self) -> bool:
        return self.available

    def cursor(self) -> tuple[int, int, bool, str]:
        with self.lock:
            return (*self.position, True, self.shape)

    def downloads_dir(self) -> str:
        return "C:\\Users\\tester\\Downloads"

    # ---- input ---------------------------------------------------------------------------------

    def _record(self, *event: Any) -> None:
        with self.lock:
            self.events.append(event)

    def move(self, x: int, y: int) -> None:
        with self.lock:
            self.position = (x, y)
        self._record("move", x, y)

    def button(self, name: str, down: bool) -> None:
        with self.lock:
            (self.pressed_buttons.add if down else self.pressed_buttons.discard)(name)
            if down:
                self.marks.append(self.position)
        self._record("button", name, down, self.position)

    def wheel(self, dx: int, dy: int) -> None:
        self._record("wheel", dx, dy, self.position)

    def key(self, code: str, down: bool) -> bool:
        if code == "Unidentified":
            return False
        with self.lock:
            (self.pressed_keys.add if down else self.pressed_keys.discard)(code)
        self._record("key", code, down)
        return True

    def text(self, value: str) -> None:
        self._record("text", value)

    def set_locks(self, caps: bool | None, num: bool | None) -> None:
        self._record("locks", caps, num)

    # ---- clipboard -----------------------------------------------------------------------------

    def clipboard_sequence(self) -> int:
        with self.lock:
            return self.sequence

    def clipboard_text(self) -> str | None:
        with self.lock:
            return self.clipboard

    def set_clipboard_text(self, text: str) -> None:
        with self.lock:
            self.clipboard = text
            self.sequence += 1
        self._record("clipboard", text)

    def copy_remotely(self, text: str) -> None:
        """What a user at the remote machine does with Ctrl+C."""
        with self.lock:
            self.clipboard = text
            self.sequence += 1

    def wait_for(self, predicate: Any, timeout: float = 10.0) -> list[tuple[Any, ...]]:
        deadline = time.monotonic() + timeout
        while time.monotonic() < deadline:
            with self.lock:
                events = list(self.events)
            if predicate(events):
                return events
            time.sleep(0.02)
        raise AssertionError(f"timed out; events: {events[-20:]}")


class RecordingBanner:
    def __init__(self, on_stop: Any) -> None:
        self.on_stop = on_stop
        self.texts: list[str] = []
        self.closed = False

    def update(self, text: str) -> None:
        self.texts.append(text)

    def close(self) -> None:
        self.closed = True


def unpack_update(message: bytes) -> tuple[dict[str, Any], list[tuple[int, int, int, int, bytes]]]:
    """Split one binary screen update message into its header and ``(x, y, w, h, jpeg)`` tiles."""
    (length,) = struct.unpack(">I", message[:4])
    header = json.loads(message[4 : 4 + length])
    offset, tiles = 4 + length, []
    for x, y, w, h, size in header["tiles"]:
        tiles.append((x, y, w, h, message[offset : offset + size]))
        offset += size
    assert offset == len(message)
    return header, tiles


def presses(events: list[tuple[Any, ...]]) -> list[tuple[str, tuple[int, int]]]:
    """Mouse buttons pressed on a :class:`SyntheticDesktop`, with where they landed."""
    return [(event[1], event[3]) for event in events if event[0] == "button" and event[2]]
