"""Screen Control: share this machine's displays with a hub over a Relay WebSocket.

A hub opens a Hybrid Connection WebSocket (the sender ``connect`` role); the listener accepts it
on its own thread and runs one :class:`ScreenSession` per socket. Protocol version 1:

* The first message is a JSON ``hello`` (``kind="screen"``, ``protocol_version=1``) naming the
  viewer and the display, size, quality, and view-only choice. The listener answers ``ready`` with
  the display layout, or ``error`` and closes.
* Screen updates are binary messages: a 4-byte big-endian header length, a JSON header (``seq``,
  ``epoch``, ``width``, ``height``, ``key``, ``final``, ``tiles`` as ``[x, y, w, h, bytes]``), then
  the JPEG of every listed tile. Only tiles that changed are sent. An update may span several
  messages; its last one has ``final``. At most :data:`WINDOW_UPDATES` updates (and about
  :data:`WINDOW_BYTES`) wait for the viewer's ``ack``, so capture never outruns the Relay.
* Everything else is JSON text. From the viewer: ``input``, ``ack``, ``settings``, ``refresh``,
  ``clipboard``, ``clipboard_get``, ``pause``, ``resume``, ``presence``, ``ping``, and ``close``.
  From the listener: ``geometry``, ``displays``, ``cursor``, ``clipboard``, ``state``, ``notice``,
  ``pong``, ``heartbeat``, ``error``, and ``closed``.

Pointer coordinates are pixels of the current stream. An ``epoch`` that changes with every
geometry change keeps a click from landing on the wrong display after a switch. Pressed keys and
buttons are tracked and released when the viewer asks, when input is disabled, and when the
session ends for any reason.
"""

from __future__ import annotations

import ctypes
import getpass
import io
import json
import logging
import math
import re
import socket
import struct
import sys
import threading
import time
import uuid
from collections.abc import Callable, Iterable
from concurrent.futures import Future
from concurrent.futures import TimeoutError as FutureTimeout
from dataclasses import dataclass, replace
from typing import Any

import websocket

from privy._logfmt import short_id
from privy._relay import create_reject_url, redact_relay_secrets
from privy._wschannel import ChannelClosed, WebSocketChannel

log = logging.getLogger(__name__)

SCREEN_KIND = "screen"
PROTOCOL_VERSION = 1
MAX_SESSIONS = 3
DEFAULT_IDLE_TTL_S = 3600.0
HELLO_TIMEOUT_S = 20.0
ACCEPT_TIMEOUT_S = 25.0
DISPLAY_TIMEOUT_S = 8.0
DOWNLOADS_TIMEOUT_S = 0.15
FIRST_FRAME_TIMEOUT_S = 20.0
MAX_PENDING_ACCEPTS = 8
LIVENESS_TIMEOUT_S = 60.0
HEARTBEAT_S = 15.0
CURSOR_POLL_S = 1 / 30
CLIPBOARD_POLL_S = 0.5
DISPLAY_POLL_S = 2.0
DESKTOP_POLL_S = 1.0
ACTIVE_S = 2.0
IDLE_POLL_S = 0.3
REFINE_AFTER_S = 0.5
WINDOW_UPDATES = 4
WINDOW_BYTES = 4 * 1024 * 1024
MESSAGE_BYTES = 256 * 1024
MAX_TEXT_MESSAGE_BYTES = 1024 * 1024
MAX_CLIPBOARD_BYTES = 512 * 1024
MAX_EVENTS = 512
MAX_TEXT_CHARS = 4096
MAX_TEXT_PER_MESSAGE = 16384
MAX_WHEEL = 120 * 50
TILE = 64
MAX_RECT_W = 1024
MAX_RECT_H = 256
BUTTONS = ("left", "right", "middle", "x1", "x2")
_KEY_CODE = re.compile(r"[A-Za-z0-9]{1,32}")
_PRINTABLE = re.compile(r"[^\x20-\x7e]")


class ProtocolError(ValueError):
    """A viewer message broke protocol version 1; ``code`` is sent back in an ``error``."""

    def __init__(self, code: str, message: str) -> None:
        super().__init__(message)
        self.code = code


class DesktopUnavailable(RuntimeError):
    """The interactive desktop cannot be captured right now (locked, secure desktop, or asleep)."""


class DisplayInterrupted(DesktopUnavailable):
    """The display surface disappeared; the desktop itself may still be accessible."""


@dataclass(frozen=True)
class Monitor:
    """A display's rectangle in physical virtual-desktop pixels."""

    left: int
    top: int
    width: int
    height: int
    primary: bool = False
    name: str = ""

    def describe(self, index: int) -> dict[str, Any]:
        return {
            "index": index,
            "left": self.left,
            "top": self.top,
            "width": self.width,
            "height": self.height,
            "primary": self.primary,
            "name": self.name,
        }


def virtual_bounds(monitors: Iterable[Monitor]) -> Monitor:
    rects = list(monitors)
    if not rects:
        raise DesktopUnavailable("no displays are attached")
    left = min(m.left for m in rects)
    top = min(m.top for m in rects)
    right = max(m.left + m.width for m in rects)
    bottom = max(m.top + m.height for m in rects)
    return Monitor(left, top, right - left, bottom - top, name="all")


@dataclass(frozen=True)
class Frame:
    """One capture: ``height`` rows of ``stride`` bytes in BGRX order, top-down, in a writable buffer."""

    width: int
    height: int
    stride: int
    data: Any


@dataclass(frozen=True)
class Settings:
    display: int | None = None
    view_only: bool = False
    quality: str = "auto"
    max_width: int = 1920
    max_height: int = 1080
    fps: int = 20
    clipboard: bool = True

    def describe(self) -> dict[str, Any]:
        return {
            "display": self.display,
            "view_only": self.view_only,
            "quality": self.quality,
            "max_width": self.max_width,
            "max_height": self.max_height,
            "fps": self.fps,
            "clipboard": self.clipboard,
        }


@dataclass(frozen=True)
class Geometry:
    epoch: int
    display: int
    rect: Monitor
    width: int
    height: int

    def to_screen(self, x: int, y: int) -> tuple[int, int]:
        rect = self.rect
        sx = rect.left + min(rect.width - 1, (2 * x + 1) * rect.width // (2 * self.width))
        sy = rect.top + min(rect.height - 1, (2 * y + 1) * rect.height // (2 * self.height))
        return sx, sy


@dataclass(frozen=True)
class Quality:
    quality: int
    subsampling: int
    refine: tuple[int, int] | None = None


QUALITIES = {
    "speed": Quality(50, 2),
    "auto": Quality(70, 2, (90, 0)),
    "quality": Quality(88, 0),
}


# ---- validation ---------------------------------------------------------------------------------


def _clean(value: Any, limit: int = 128) -> str | None:
    if not isinstance(value, str):
        return None
    text = _PRINTABLE.sub("?", value.strip())[:limit]
    return text or None


def _int(value: Any, name: str, low: int, high: int) -> int:
    if type(value) is not int or not low <= value <= high:
        raise ProtocolError("bad_request", f"{name} must be an integer from {low} to {high}")
    return value


def _bool(value: Any, name: str) -> bool:
    if type(value) is not bool:
        raise ProtocolError("bad_request", f"{name} must be true or false")
    return value


SETTING_NAMES = ("display", "view_only", "quality", "max_width", "max_height", "fps", "clipboard")


def parse_settings(obj: dict[str, Any], *, base: Settings | None = None) -> Settings:
    """Settings named in ``obj`` applied over ``base``; anything malformed raises :class:`ProtocolError`."""
    changes: dict[str, Any] = {}
    for name in SETTING_NAMES:
        if name not in obj:
            continue
        value = obj[name]
        if name == "display":
            changes[name] = None if value is None else _int(value, name, 0, 64)
        elif name == "quality":
            if value not in QUALITIES:
                raise ProtocolError("bad_request", "quality must be auto, speed, or quality")
            changes[name] = value
        elif name in ("max_width", "max_height"):
            changes[name] = _int(value, name, 64, 16384)
        elif name == "fps":
            changes[name] = _int(value, name, 1, 30)
        else:
            changes[name] = _bool(value, name)
    return replace(base or Settings(), **changes)


def parse_hello(message: Any) -> tuple[dict[str, str | None], Settings]:
    if not isinstance(message, str) or len(message) > 64 * 1024:
        raise ProtocolError("bad_request", "the first message must be a JSON screen hello")
    try:
        obj = json.loads(message)
    except ValueError:
        raise ProtocolError("bad_request", "the first message must be a JSON screen hello") from None
    if not isinstance(obj, dict) or obj.get("kind") != SCREEN_KIND or obj.get("type") != "hello":
        raise ProtocolError("bad_request", "the first message must be a JSON screen hello")
    if obj.get("protocol_version") != PROTOCOL_VERSION:
        raise ProtocolError("unsupported_version", f"this listener speaks screen protocol {PROTOCOL_VERSION}")
    viewer = obj.get("viewer") if isinstance(obj.get("viewer"), dict) else {}
    identity = {"user": _clean(viewer.get("user")), "host": _clean(viewer.get("host"))}
    if isinstance(obj.get("session"), str) and 0 < len(obj["session"]) <= 128:
        identity["session"] = obj["session"]
    return identity, parse_settings(obj)


def parse_events(obj: dict[str, Any]) -> list[dict[str, Any]]:
    """Validate an ``input`` message's events (shape and ranges, not geometry)."""
    events = obj.get("events")
    if not isinstance(events, list) or len(events) > MAX_EVENTS:
        raise ProtocolError("bad_request", f"events must be a list of at most {MAX_EVENTS} events")
    text_chars = 0
    for event in events:
        kind = event.get("t") if isinstance(event, dict) else None
        if kind in ("move", "down", "up", "wheel"):
            _int(event.get("x"), "x", 0, 16383)
            _int(event.get("y"), "y", 0, 16383)
            if kind in ("down", "up") and event.get("b") not in BUTTONS:
                raise ProtocolError("bad_request", "b must be left, right, middle, x1, or x2")
            if kind == "wheel":
                _int(event.get("dx", 0), "dx", -MAX_WHEEL, MAX_WHEEL)
                _int(event.get("dy", 0), "dy", -MAX_WHEEL, MAX_WHEEL)
        elif kind == "key":
            code = event.get("code")
            if not isinstance(code, str) or not _KEY_CODE.fullmatch(code):
                raise ProtocolError("bad_request", "code must be a KeyboardEvent.code value")
            _bool(event.get("down"), "down")
        elif kind == "text":
            text = event.get("s")
            if not isinstance(text, str) or not 0 < len(text) <= MAX_TEXT_CHARS:
                raise ProtocolError("bad_request", f"s must be 1 to {MAX_TEXT_CHARS} characters")
            text_chars += len(text)
        elif kind == "locks":
            for name in ("caps", "num"):
                if name in event:
                    _bool(event[name], name)
        elif kind != "release":
            raise ProtocolError("bad_request", f"unknown input event {kind!r}")
    if text_chars > MAX_TEXT_PER_MESSAGE:
        raise ProtocolError("bad_request", f"at most {MAX_TEXT_PER_MESSAGE} characters of text per message")
    return events


def output_size(rect: Monitor, settings: Settings) -> tuple[int, int]:
    scale = min(settings.max_width / rect.width, settings.max_height / rect.height, 1.0)
    return max(1, round(rect.width * scale)), max(1, round(rect.height * scale))


def pack_update(
    tiles: list[tuple[int, int, int, int, bytes]], header: dict[str, Any], limit: int = MESSAGE_BYTES
) -> list[bytes]:
    """Split one update's tiles into binary messages of about ``limit`` bytes; the last is ``final``."""
    groups: list[list[tuple[int, int, int, int, bytes]]] = [[]]
    size = 0
    for tile in tiles:
        if groups[-1] and size + len(tile[4]) > limit:
            groups.append([])
            size = 0
        groups[-1].append(tile)
        size += len(tile[4])
    messages = []
    for index, group in enumerate(groups):
        part = {
            **header,
            "final": index == len(groups) - 1,
            "tiles": [[x, y, w, h, len(data)] for x, y, w, h, data in group],
        }
        encoded = json.dumps(part, separators=(",", ":")).encode()
        messages.append(struct.pack(">I", len(encoded)) + encoded + b"".join(t[4] for t in group))
    return messages


# ---- tile encoder -------------------------------------------------------------------------------


def _load_memcmp() -> Callable[[int, int, int], int] | None:
    try:
        library = ctypes.cdll.msvcrt if sys.platform == "win32" else ctypes.CDLL(None)
        function = library.memcmp
    except (AttributeError, OSError):
        return None
    function.argtypes = [ctypes.c_void_p, ctypes.c_void_p, ctypes.c_size_t]
    function.restype = ctypes.c_int
    return function


_MEMCMP = _load_memcmp()


def _address(buffer: Any, size: int) -> int:
    return ctypes.addressof((ctypes.c_char * size).from_buffer(buffer))


def merge_tiles(
    tiles: Iterable[tuple[int, int]], *, max_w: int, max_h: int
) -> list[tuple[int, int, int, int]]:
    """Group tile cells ``(column, row)`` into rectangles ``(c0, r0, c1, r1)`` of at most max_w×max_h cells."""
    rows: dict[int, list[int]] = {}
    for column, row in tiles:
        rows.setdefault(row, []).append(column)
    rects: list[list[int]] = []
    open_runs: dict[tuple[int, int], list[int]] = {}
    for row in sorted(rows):
        runs: list[tuple[int, int]] = []
        for column in sorted(set(rows[row])):
            if runs and runs[-1][1] == column and runs[-1][1] - runs[-1][0] < max_w:
                runs[-1] = (runs[-1][0], column + 1)
            else:
                runs.append((column, column + 1))
        current: dict[tuple[int, int], list[int]] = {}
        for run in runs:
            rect = open_runs.get(run)
            if rect is not None and rect[3] == row and rect[3] - rect[1] < max_h:
                rect[3] = row + 1
            else:
                rect = [run[0], row, run[1], row + 1]
                rects.append(rect)
            current[run] = rect
        open_runs = current
    return [(r[0], r[1], r[2], r[3]) for r in rects]


class TileEncoder:
    """Scale frames to the viewer's size and JPEG-encode only the tiles that changed.

    Change detection compares each capture with the last encoded one: ``memcmp`` finds the first
    and last changed rows, Pillow finds the changed columns in that band. Only the output tiles
    covering the change are re-rendered (Pillow's box-mapped resampling of the full-width source
    band gives the same pixels as scaling the whole frame), compared with what the viewer has, and
    sent. In ``auto`` quality, tiles sent while the screen moves are re-sent sharper once it rests.
    """

    def __init__(self) -> None:
        from PIL import Image, ImageChops

        self._image = Image
        self._chops = ImageChops
        self.reset()

    def reset(self) -> None:
        self._geometry: tuple[int, int, int, int] | None = None
        self._ref: bytearray | None = None
        self._canvas: Any = None
        self._lossy: set[tuple[int, int]] = set()

    @property
    def size(self) -> tuple[int, int] | None:
        return None if self._geometry is None else self._geometry[2:]

    def encode(
        self, frame: Frame, width: int, height: int, quality: Quality, *, key: bool = False
    ) -> list[tuple[int, int, int, int, bytes]]:
        geometry = (frame.width, frame.height, width, height)
        size = frame.stride * frame.height
        if key or geometry != self._geometry or self._ref is None or len(self._ref) != size:
            self._geometry = geometry
            self._ref = bytearray(size)
            ctypes.memmove(_address(self._ref, size), _address(frame.data, size), size)
            self._canvas = self._render(frame, 0, height)
            self._lossy.clear()
            cells = {(c, r) for r in range(-(-height // TILE)) for c in range(-(-width // TILE))}
            return self._encode_cells(cells, quality.quality, quality.subsampling, quality.refine is not None)
        runs = self._dirty_rows(frame)
        if not runs:
            return []
        cells: set[tuple[int, int]] = set()
        for top, bottom in self._output_bands(runs):
            image = self._render(frame, top, bottom)
            cells |= self._changed_cells(image, top)
            self._canvas.paste(image, (0, top))
        reference, current = _address(self._ref, size), _address(frame.data, size)
        for top, bottom in runs:
            start, end = top * frame.stride, bottom * frame.stride
            ctypes.memmove(reference + start, current + start, end - start)
        if not cells:
            return []
        return self._encode_cells(cells, quality.quality, quality.subsampling, quality.refine is not None)

    def refine(self, quality: Quality) -> list[tuple[int, int, int, int, bytes]]:
        """Re-send tiles last sent at motion quality, at the profile's resting quality."""
        if quality.refine is None or not self._lossy:
            return []
        cells, self._lossy = self._lossy, set()
        return self._encode_cells(cells, quality.refine[0], quality.refine[1], False)

    @property
    def refinable(self) -> bool:
        return bool(self._lossy)

    def _dirty_rows(self, frame: Frame) -> list[tuple[int, int]]:
        """Runs ``(top, bottom)`` of source rows that differ from the last encoded frame."""
        assert self._ref is not None
        stride, height = frame.stride, frame.height
        size = stride * height
        if _MEMCMP is None:
            current, reference = bytes(frame.data), bytes(self._ref)
            dirty = [
                y
                for y in range(height)
                if current[y * stride : (y + 1) * stride] != reference[y * stride : (y + 1) * stride]
            ]
        else:
            current_at, reference_at = _address(frame.data, size), _address(self._ref, size)
            if _MEMCMP(current_at, reference_at, size) == 0:
                return []
            dirty = [
                y
                for y in range(height)
                if _MEMCMP(current_at + y * stride, reference_at + y * stride, stride)
            ]
        runs: list[list[int]] = []
        for y in dirty:
            if runs and y == runs[-1][1]:
                runs[-1][1] = y + 1
            else:
                runs.append([y, y + 1])
        return [(top, bottom) for top, bottom in runs]

    def _output_bands(self, runs: list[tuple[int, int]]) -> list[tuple[int, int]]:
        """Tile-aligned output row bands covering every pixel the changed source rows can affect."""
        assert self._geometry is not None
        _, source_h, _, height = self._geometry
        sy = source_h / height
        bands: list[list[int]] = []
        for top, bottom in runs:
            y0 = max(0, int(top / sy) - 2) // TILE * TILE
            y1 = min(height, -(-min(height, math.ceil(bottom / sy) + 2) // TILE) * TILE)
            if bands and y0 <= bands[-1][1]:
                bands[-1][1] = max(bands[-1][1], y1)
            else:
                bands.append([y0, y1])
        return [(y0, y1) for y0, y1 in bands]

    def _band(self, buffer: Any, stride: int, top: int, bottom: int, width: int) -> Any:
        view = (ctypes.c_char * ((bottom - top) * stride)).from_buffer(buffer, top * stride)
        return self._image.frombuffer("RGBX", (width, bottom - top), view, "raw", "RGBX", stride, 1)

    def _render(self, frame: Frame, top: int, bottom: int) -> Any:
        """Output rows ``top..bottom`` (full width), pixel-identical to scaling the whole frame.

        Large reductions first average ``factor``×``factor`` blocks (``reduce``), aligned to the
        frame's origin, then resample bilinearly; both steps read only source rows near the band.
        """
        assert self._geometry is not None
        source_w, source_h, width, height = self._geometry
        if (source_w, source_h) == (width, height):
            image = self._band(frame.data, frame.stride, top, bottom, source_w)
        else:
            sx, sy = source_w / width, source_h / height
            factor = max(1, int(min(sx, sy) + 1e-9))
            box_top, box_bottom = top * sy, bottom * sy
            margin = factor * (math.ceil(max(sx, sy) / factor) + 2)
            band_top = max(0, math.floor(box_top) - margin) // factor * factor
            band_bottom = min(source_h, math.ceil(box_bottom) + margin)
            image = self._band(frame.data, frame.stride, band_top, band_bottom, source_w)
            if factor > 1:
                image = image.reduce(factor)
            image = image.resize(
                (width, bottom - top),
                self._image.Resampling.BILINEAR,
                box=(0, (box_top - band_top) / factor, source_w / factor, (box_bottom - band_top) / factor),
            )
        blue, green, red, _ = image.split()
        return self._image.merge("RGB", (red, green, blue))

    def _changed_cells(self, image: Any, top: int) -> set[tuple[int, int]]:
        width, height = image.size
        difference = self._chops.difference(image, self._canvas.crop((0, top, width, top + height)))
        bbox = difference.getbbox()
        if bbox is None:
            return set()
        cells = set()
        for row in range(bbox[1] // TILE, (bbox[3] - 1) // TILE + 1):
            for column in range(bbox[0] // TILE, (bbox[2] - 1) // TILE + 1):
                cell = (
                    column * TILE,
                    row * TILE,
                    min((column + 1) * TILE, width),
                    min((row + 1) * TILE, height),
                )
                if difference.crop(cell).getbbox() is not None:
                    cells.add((column, top // TILE + row))
        return cells

    def _encode_cells(
        self, cells: set[tuple[int, int]], quality: int, subsampling: int, lossy: bool
    ) -> list[tuple[int, int, int, int, bytes]]:
        if lossy:
            self._lossy |= cells
        else:
            self._lossy -= cells
        width, height = self._canvas.size
        tiles = []
        for c0, r0, c1, r1 in merge_tiles(cells, max_w=MAX_RECT_W // TILE, max_h=MAX_RECT_H // TILE):
            x, y = c0 * TILE, r0 * TILE
            w, h = min(c1 * TILE, width) - x, min(r1 * TILE, height) - y
            buffer = io.BytesIO()
            self._canvas.crop((x, y, x + w, y + h)).save(
                buffer, "JPEG", quality=quality, subsampling=subsampling
            )
            tiles.append((x, y, w, h, buffer.getvalue()))
        return tiles


# ---- sessions -----------------------------------------------------------------------------------


class ScreenSession:
    """One viewer's live view of (and control over) this machine's displays."""

    def __init__(
        self,
        manager: ScreenManager,
        channel: Any,
        viewer: dict[str, str | None],
        settings: Settings,
        *,
        idle_ttl_s: float = DEFAULT_IDLE_TTL_S,
        clock: Callable[[], float] = time.monotonic,
    ) -> None:
        self.id = uuid.uuid4().hex
        self.viewer = viewer
        self.started_at = time.time()
        self._manager = manager
        self._channel = channel
        self._idle_ttl_s = idle_ttl_s
        self._clock = clock
        self._cond = threading.Condition()
        self._settings = settings
        self._displays = manager.displays()
        self._backend = manager._shared_backend()
        self._epoch = 0
        self._geo = self._geometry_locked(announce=False)
        self._ended = threading.Event()
        self._end_reason: str | None = None
        self._paused = False
        self._keyframe = True
        self._reopen_capture = False
        self._seq = 0
        self._inflight: dict[int, int] = {}
        self._last_input_seq: int | None = None
        self._keys: set[str] = set()
        self._buttons: set[str] = set()
        now = clock()
        self._last_activity = now
        self._last_message = now
        self._last_capture = -math.inf
        self._active_until = now + ACTIVE_S
        self._notices: dict[str, float] = {}
        self._cursor: tuple[Any, ...] | None = None
        self._clipboard_seq: int | None = None
        self._own_clipboard_seq: int | None = None
        self._encoder = TileEncoder()
        self.frames = 0
        self.first_frame_s: float | None = None
        self._desktop_locked = False
        self._resume_after_seq: int | None = None
        self._first_deadline = math.inf

    # ---- public -----------------------------------------------------------------------------

    @property
    def view_only(self) -> bool:
        with self._cond:
            return self._settings.view_only

    @property
    def end_reason(self) -> str | None:
        return self._end_reason

    def end(self, reason: str) -> None:
        with self._cond:
            if self._end_reason is None:
                self._end_reason = reason
            self._ended.set()
            self._cond.notify_all()

    def _ready(self) -> None:
        geo = self._geo
        started = self._clock()
        downloads = self._manager.downloads()
        if self._ended.is_set():
            return
        self._send(
            {
                "type": "ready",
                "protocol_version": PROTOCOL_VERSION,
                "session_id": self.id,
                "host": socket.gethostname(),
                "user": _current_user(),
                "displays": [m.describe(i) for i, m in enumerate(self._displays, 1)],
                "display": geo.display,
                "epoch": geo.epoch,
                "width": geo.width,
                "height": geo.height,
                "settings": self._settings.describe(),
                "downloads_dir": downloads,
                "idle_ttl_s": self._idle_ttl_s,
                "limits": {
                    "clipboard_bytes": MAX_CLIPBOARD_BYTES,
                    "events": MAX_EVENTS,
                    "text_chars": MAX_TEXT_PER_MESSAGE,
                },
            }
        )
        log.info("SCREEN ready queued %s metadata=%.3fs", short_id(self.id), self._clock() - started)

    def run(self) -> None:
        """Serve the viewer until either side ends the session; always releases input."""
        capture = None
        try:
            if self._ended.is_set():
                return
            self._ready()
            if self._ended.is_set():
                return
            self._first_deadline = self._clock() + FIRST_FRAME_TIMEOUT_S
            capture = threading.Thread(
                target=self._capture_loop, name=f"privy-screen-{self.id[:8]}", daemon=True
            )
            capture.start()
            self._clipboard_seq = self._safe(self._backend.clipboard_sequence)
            self._control_loop()
        except ChannelClosed:
            self.end("viewer_disconnected")
        except Exception:  # noqa: BLE001 - a session bug must not take the listener down
            log.exception("Screen session %s failed", short_id(self.id))
            self.end("error")
        finally:
            self.end(self._end_reason or "closed")
            self._release_all()
            if capture is not None and capture.is_alive():
                capture.join(timeout=0.5)
            try:
                self._send({"type": "closed", "reason": self._end_reason})
            except ChannelClosed:
                pass
            self._channel.close(self._end_reason or "closed")

    # ---- control thread ---------------------------------------------------------------------

    def _control_loop(self) -> None:
        next_cursor = next_clipboard = next_heartbeat = self._clock()
        while not self._ended.is_set():
            try:
                message = self._channel.recv(CURSOR_POLL_S)
            except ChannelClosed:
                self.end("viewer_disconnected")
                return
            now = self._clock()
            if message is not None:
                self._last_message = now
                self._dispatch(message)
            if self._paused or self._desktop_locked:
                self._first_deadline = now + FIRST_FRAME_TIMEOUT_S
                if self._desktop_locked and (self._keys or self._buttons):
                    self._release_all()
            elif not self.frames and now >= self._first_deadline:
                log.warning("SCREEN first frame timeout %s", short_id(self.id))
                self.end("first_frame_timeout")
                return
            if now - self._last_message > LIVENESS_TIMEOUT_S:
                self.end("viewer_lost")
            elif now - self._last_activity > self._idle_ttl_s:
                self.end("idle")
            if not self._desktop_locked and now >= next_cursor:
                next_cursor = now + CURSOR_POLL_S
                self._poll_cursor()
            if not self._desktop_locked and now >= next_clipboard:
                next_clipboard = now + CLIPBOARD_POLL_S
                self._poll_clipboard()
            if now >= next_heartbeat:
                next_heartbeat = now + HEARTBEAT_S
                self._send({"type": "heartbeat"})

    def _dispatch(self, message: str | bytes) -> None:
        try:
            if isinstance(message, bytes) or len(message) > MAX_TEXT_MESSAGE_BYTES:
                raise ProtocolError("bad_request", "viewer messages must be JSON text under 1 MiB")
            try:
                obj = json.loads(message)
            except ValueError:
                raise ProtocolError("bad_request", "viewer messages must be JSON objects") from None
            if not isinstance(obj, dict):
                raise ProtocolError("bad_request", "viewer messages must be JSON objects")
            kind = obj.get("type")
            if kind == "ping":
                self._send(
                    {"type": "pong", "t": obj.get("t") if isinstance(obj.get("t"), (int, float)) else None}
                )
                return
            if kind == "ack":
                self._ack(_int(obj.get("seq"), "seq", 0, 2**53))
                return
            if kind == "close":
                self.end("viewer_closed")
                return
            self._last_activity = self._clock()
            if kind in ("clipboard", "clipboard_get") and self._desktop_locked:
                self._notice("desktop_unavailable", "Clipboard is paused until the picture returns.")
            elif kind == "input":
                self._input(obj)
            elif kind == "settings":
                self._apply_settings(obj)
            elif kind == "refresh":
                self._request_keyframe(reopen=True)
            elif kind == "pause":
                with self._cond:
                    self._paused = True
                self._release_all()
            elif kind == "resume":
                with self._cond:
                    self._paused = False
                self._request_keyframe()
            elif kind == "clipboard":
                self._set_clipboard(obj.get("text"))
            elif kind == "clipboard_get":
                self._send_clipboard("get")
            elif kind != "presence":
                raise ProtocolError("bad_request", f"unknown message type {kind!r}")
        except ProtocolError as exc:
            self._notice(exc.code, str(exc), throttle=False)

    def _ack(self, seq: int) -> None:
        with self._cond:
            if seq not in self._inflight:
                return
            if self._resume_after_seq is not None and seq >= self._resume_after_seq:
                self._desktop_locked = False
                self._resume_after_seq = None
                self._cursor = None
            for done in [s for s in self._inflight if s <= seq]:
                del self._inflight[done]
            self._cond.notify_all()

    def _request_keyframe(self, *, reopen: bool = False) -> None:
        with self._cond:
            self._reopen_capture |= reopen
            self._keyframe = True
            self._inflight.clear()
            self._active_until = self._clock() + ACTIVE_S
            self._cond.notify_all()

    def _apply_settings(self, obj: dict[str, Any]) -> None:
        unknown = set(obj) - {"type", *SETTING_NAMES}
        if unknown:
            raise ProtocolError("bad_request", f"unknown settings: {', '.join(sorted(unknown))}")
        release = False
        with self._cond:
            old = self._settings
            new = parse_settings(obj, base=old)
            self._settings = new
            release = new.view_only and not old.view_only
            if (new.display, new.max_width, new.max_height) != (old.display, old.max_width, old.max_height):
                self._geo = self._geometry_locked(announce=True)
            elif new.quality != old.quality:
                self._keyframe = True
            self._active_until = self._clock() + ACTIVE_S
            self._cond.notify_all()
        if release:
            self._release_all()
        if new.view_only != old.view_only:
            self._manager._update_banner()

    def _geometry_locked(self, *, announce: bool) -> Geometry:
        displays = self._displays
        index = self._settings.display
        if index is None or index > len(displays):
            index = next((i for i, m in enumerate(displays, 1) if m.primary), 1 if displays else 0)
        rect = virtual_bounds(displays) if index == 0 else displays[index - 1]
        width, height = output_size(rect, self._settings)
        self._epoch += 1
        geo = Geometry(self._epoch, index, rect, width, height)
        self._keyframe = True
        if announce:
            self._send(
                {
                    "type": "geometry",
                    "epoch": geo.epoch,
                    "display": index,
                    "width": width,
                    "height": height,
                    "displays": [m.describe(i) for i, m in enumerate(displays, 1)],
                }
            )
        return geo

    def _input(self, obj: dict[str, Any]) -> None:
        events = parse_events(obj)
        if self._desktop_locked:
            self._release_all()
            return
        seq = obj.get("seq")
        with self._cond:
            if self._settings.view_only:
                view_only = True
            else:
                view_only = False
                geo = self._geo
                self._active_until = self._clock() + ACTIVE_S
                if type(seq) is int:
                    self._last_input_seq = seq
                self._cond.notify_all()
        if view_only:
            if any(event.get("t") != "release" for event in events):
                self._notice("view_only", "This session is view only; input was not sent.")
            return
        stale = obj.get("epoch") != geo.epoch
        backend = self._backend
        try:
            for event in events:
                kind = event["t"]
                if kind in ("move", "down", "up", "wheel"):
                    aimed = not stale and event["x"] < geo.width and event["y"] < geo.height
                    if kind == "up" and not aimed:
                        # A release aimed at an older picture still lets go of a button pressed here.
                        if event["b"] in self._buttons:
                            backend.button(event["b"], False)
                            self._buttons.discard(event["b"])
                        continue
                    if not aimed:
                        continue
                    backend.move(*geo.to_screen(event["x"], event["y"]))
                    if kind == "wheel":
                        backend.wheel(event.get("dx", 0), event.get("dy", 0))
                    elif kind == "down":
                        backend.button(event["b"], True)
                        self._buttons.add(event["b"])
                    elif kind == "up":
                        backend.button(event["b"], False)
                        self._buttons.discard(event["b"])
                elif kind == "key":
                    if backend.key(event["code"], event["down"]):
                        (self._keys.add if event["down"] else self._keys.discard)(event["code"])
                elif kind == "text":
                    backend.text(event["s"])
                elif kind == "locks":
                    backend.set_locks(event.get("caps"), event.get("num"))
                elif kind == "release":
                    self._release_all()
        except Exception as exc:  # noqa: BLE001 - report, keep the session
            log.warning("Screen input failed: %s: %s", type(exc).__name__, exc)
            self._notice("input_failed", "The remote machine did not accept that input.")

    def _release_all(self) -> None:
        keys, self._keys = self._keys, set()
        buttons, self._buttons = self._buttons, set()
        for code in sorted(keys):
            self._safe(lambda code=code: self._backend.key(code, False))
        for button in sorted(buttons):
            self._safe(lambda button=button: self._backend.button(button, False))

    def _set_clipboard(self, text: Any) -> None:
        if not isinstance(text, str):
            raise ProtocolError("bad_request", "clipboard text must be a string")
        if len(text.encode("utf-8", "surrogatepass")) > MAX_CLIPBOARD_BYTES:
            raise ProtocolError("clipboard_too_large", "Clipboard text is limited to 512 KiB.")
        if self.view_only:
            self._notice(
                "view_only", "This session is view only; the clipboard was not changed.", throttle=False
            )
            return
        try:
            self._backend.set_clipboard_text(text)
            self._own_clipboard_seq = self._clipboard_seq = self._backend.clipboard_sequence()
        except Exception as exc:  # noqa: BLE001 - clipboard owners can refuse
            log.warning("Setting the clipboard failed: %s", exc)
            self._notice("clipboard_failed", "The remote clipboard is busy; try again.", throttle=False)
            return
        self._send({"type": "notice", "code": "clipboard_set", "message": "Remote clipboard updated."})

    def _send_clipboard(self, reason: str) -> None:
        try:
            text = self._backend.clipboard_text()
        except Exception as exc:  # noqa: BLE001
            log.warning("Reading the clipboard failed: %s", exc)
            self._notice("clipboard_failed", "The remote clipboard is busy; try again.", throttle=False)
            return
        if text is None:
            if reason == "get":
                self._notice("clipboard_empty", "The remote clipboard has no text.", throttle=False)
            return
        if len(text.encode("utf-8", "surrogatepass")) > MAX_CLIPBOARD_BYTES:
            self._notice("clipboard_too_large", "The remote clipboard holds more than 512 KiB of text.")
            return
        self._send({"type": "clipboard", "text": text, "reason": reason})

    def _poll_clipboard(self) -> None:
        with self._cond:
            enabled = self._settings.clipboard
        if not enabled:
            return
        sequence = self._safe(self._backend.clipboard_sequence)
        if sequence is None or sequence == self._clipboard_seq:
            return
        self._clipboard_seq = sequence
        if sequence != self._own_clipboard_seq:
            self._send_clipboard("copy")

    def _poll_cursor(self) -> None:
        cursor = self._safe(self._backend.cursor)
        if cursor is None:
            return
        x, y, visible, shape = cursor
        with self._cond:
            geo = self._geo
        rect = geo.rect
        ix = (x - rect.left) * geo.width // rect.width
        iy = (y - rect.top) * geo.height // rect.height
        inside = 0 <= ix < geo.width and 0 <= iy < geo.height
        state = (geo.epoch, ix, iy, bool(visible and inside), shape)
        if state != self._cursor:
            self._cursor = state
            self._send(
                {
                    "type": "cursor",
                    "epoch": geo.epoch,
                    "x": ix,
                    "y": iy,
                    "visible": state[3],
                    "shape": shape,
                }
            )

    def _notice(self, code: str, message: str, *, throttle: bool = True) -> None:
        now = self._clock()
        if throttle and now - self._notices.get(code, -math.inf) < 5:
            return
        self._notices[code] = now
        self._send({"type": "notice", "code": code, "message": message})

    def _send(self, payload: dict[str, Any]) -> None:
        # ASCII escapes keep lone UTF-16 surrogates (possible in Windows clipboard text) encodable.
        self._channel.send(json.dumps(payload, separators=(",", ":")))

    def _safe(self, function: Callable[[], Any]) -> Any:
        try:
            return function()
        except Exception as exc:  # noqa: BLE001 - optional facts and best-effort cleanup
            log.debug("Screen backend call failed: %s: %s", type(exc).__name__, exc)
            return None

    # ---- capture thread ---------------------------------------------------------------------

    def _capture_loop(self) -> None:
        # A stuck native capture cannot be killed safely. Keep it charged against the
        # worker limit even after the viewer and its input have been released.
        if not self._manager.capture_slots.acquire(blocking=False):
            self.end("capacity")
            return
        last_change = -math.inf
        next_desktop = self._clock()
        next_displays = next_desktop + DISPLAY_POLL_S
        unavailable = None

        def suspend(reason: str) -> None:
            nonlocal unavailable
            with self._cond:
                self._desktop_locked = True
                self._resume_after_seq = None
            self._safe(self._backend.release_thread)
            if reason != unavailable:
                unavailable = reason
                self._send(
                    {
                        "type": "state",
                        "desktop": "unavailable",
                        "reason": reason,
                        "message": "Windows is not providing a picture. Retrying capture."
                        if reason != "desktop"
                        else "The Windows desktop is inaccessible. Check for a lock or secure prompt.",
                    }
                )

        capture_s = 0.0
        try:
            while True:
                with self._cond:
                    if not self._wait_for_capture_locked(capture_s):
                        return
                    geo, settings, key = self._geo, self._settings, self._keyframe
                    self._keyframe = False
                    reopen, self._reopen_capture = self._reopen_capture, False
                now = self._clock()
                if reopen:
                    # GDI resources belong to this thread, not the control thread requesting refresh.
                    log.info("SCREEN reopening capture %s frames=%d", short_id(self.id), self.frames)
                    self._safe(self._backend.release_thread)
                    next_desktop = next_displays = now
                if unavailable and now < next_desktop:
                    with self._cond:
                        self._cond.wait(next_desktop - now)
                    continue
                if now >= next_desktop:
                    next_desktop = now + DESKTOP_POLL_S
                    available = self._safe(self._backend.desktop_available)
                    if self._ended.is_set():
                        return
                    if not available:
                        suspend("desktop")
                        continue
                    if unavailable:
                        next_displays = now
                        key = True
                if now >= next_displays:
                    next_displays = now + DISPLAY_POLL_S
                    self._check_displays()
                    with self._cond:
                        if self._geo.epoch != geo.epoch:
                            continue
                started = self._clock()
                if self._ended.is_set():
                    return
                try:
                    frame = self._backend.capture(geo.rect)
                except DesktopUnavailable as exc:
                    reason = "display" if isinstance(exc, DisplayInterrupted) else "capture"
                    if unavailable != reason:
                        log.debug("Reopening screen capture: %s", exc)
                    suspend(reason)
                    next_desktop = self._clock() + DESKTOP_POLL_S
                    continue
                quality = QUALITIES[settings.quality]
                if self._ended.is_set():
                    return
                with self._cond:
                    if self._geo.epoch != geo.epoch:
                        self._keyframe = True
                        continue
                tiles = self._encoder.encode(frame, geo.width, geo.height, quality, key=key)
                finished = self._clock()
                capture_s = finished - started
                with self._cond:
                    self._last_capture = started
                if tiles:
                    if unavailable:
                        unavailable = None
                        # A recovered surface isn't interactive until the viewer has its new picture.
                        with self._cond:
                            self._resume_after_seq = self._seq + 1
                        self._send({"type": "state", "desktop": "available", "message": None})
                    last_change = finished
                    with self._cond:
                        self._active_until = max(self._active_until, finished + ACTIVE_S)
                    self._send_update(tiles, geo, key)
                elif self._encoder.refinable and finished - last_change >= REFINE_AFTER_S:
                    self._send_update(self._encoder.refine(quality), geo, False)
        except ChannelClosed:
            self.end("viewer_disconnected")
        except Exception:  # noqa: BLE001
            log.exception("Screen capture failed")
            self.end("capture_failed")
        finally:
            self._safe(self._backend.release_thread)
            self._manager.capture_slots.release()

    def _wait_for_capture_locked(self, capture_s: float) -> bool:
        while True:
            if self._ended.is_set():
                return False
            now = self._clock()
            in_flight = len(self._inflight) >= WINDOW_UPDATES or (
                self._inflight and sum(self._inflight.values()) >= WINDOW_BYTES
            )
            if self._paused or in_flight:
                self._cond.wait(0.5)
                continue
            if self._keyframe:
                return True
            fast = now < self._active_until
            interval = 1 / self._settings.fps if fast else max(IDLE_POLL_S, capture_s * 5)
            due = self._last_capture + interval
            if now >= due:
                return True
            self._cond.wait(due - now)

    def _check_displays(self) -> None:
        displays = self._safe(self._backend.monitors)
        if not displays or displays == self._displays:
            return
        # A console/RDP switch can replace the display device without changing its dimensions.
        self._safe(self._backend.release_thread)
        with self._cond:
            old_rect = self._geo.rect
            self._displays = displays
            index = self._geo.display
            rect = (
                virtual_bounds(displays)
                if index == 0
                else (displays[index - 1] if index <= len(displays) else None)
            )
            if rect != old_rect:
                self._geo = self._geometry_locked(announce=True)
            else:
                self._send(
                    {"type": "displays", "displays": [m.describe(i) for i, m in enumerate(displays, 1)]}
                )
            self._cond.notify_all()

    def _send_update(self, tiles: list[tuple[int, int, int, int, bytes]], geo: Geometry, key: bool) -> None:
        if not tiles or self._ended.is_set():
            return
        with self._cond:
            self._seq += 1
            seq = self._seq
            header = {
                "seq": seq,
                "epoch": geo.epoch,
                "width": geo.width,
                "height": geo.height,
                "key": key,
                "input": self._last_input_seq,
            }
            # An immediate ack or refresh can arrive before the last send returns.
            self._inflight[seq] = 0
        total = 0
        for message in pack_update(tiles, header):
            self._channel.send(message)
            total += len(message)
        with self._cond:
            if seq in self._inflight:
                self._inflight[seq] = total
        self.frames += 1
        if self.first_frame_s is None:
            self.first_frame_s = time.time() - self.started_at
            log.info("SCREEN first frame queued %s elapsed=%.3fs", short_id(self.id), self.first_frame_s)


def _current_user() -> str | None:
    try:
        return getpass.getuser()
    except Exception:  # noqa: BLE001 - getuser raises when no login name can be found
        return None


# ---- manager ------------------------------------------------------------------------------------


class ScreenManager:
    """Accept Screen Control WebSockets for a listener, within session caps, behind a local banner."""

    def __init__(
        self,
        *,
        enabled: bool | None = None,
        backend_factory: Callable[[], Any] | None = None,
        banner_factory: Callable[[Callable[[], None]], Any] | None = None,
        max_sessions: int = MAX_SESSIONS,
        idle_ttl_s: float = DEFAULT_IDLE_TTL_S,
        connect: Callable[..., Any] = websocket.create_connection,
    ) -> None:
        self._lock = threading.Lock()
        self._backend_lock = threading.Lock()
        self._lookups: dict[str, Future[Any]] = {}
        self.capture_slots = threading.BoundedSemaphore(max_sessions)
        self._viewers: set[str] = set()
        self._stopped: dict[str, float] = {}
        self._stop_generation = 0
        self._sessions: dict[str, ScreenSession] = {}
        self._reserved = 0
        self._accepting = 0
        self._closed = False
        self._backend: Any = None
        self._banner: Any = None
        self._max_sessions = max_sessions
        self._idle_ttl_s = idle_ttl_s
        self._connect = connect
        self._banner_factory = banner_factory
        self.unavailable_reason: str | None = None
        if enabled is False:
            backend_factory = None
            self.unavailable_reason = "disabled by --no-screen or PRIVY_SCREEN=0"
        elif backend_factory is None:
            if sys.platform != "win32":
                self.unavailable_reason = "Screen Control requires a Windows listener"
            else:
                from privy import screen_windows

                supported, self.unavailable_reason = screen_windows.support()
                if supported:
                    backend_factory = screen_windows.WindowsScreenBackend
                    if banner_factory is None:
                        self._banner_factory = screen_windows.SessionBanner
        self._backend_factory = backend_factory

    @property
    def available(self) -> bool:
        return self._backend_factory is not None and not self._closed

    @property
    def active_sessions(self) -> int:
        with self._lock:
            return len(self._sessions)

    def capabilities(self) -> dict[str, Any] | None:
        if not self.available:
            return None
        try:
            displays = len(self.displays())
        except Exception as exc:  # noqa: BLE001 - e.g. the desktop went away
            log.debug("Screen Control display count unavailable: %s", exc)
            return None
        return {
            "version": PROTOCOL_VERSION,
            "displays": displays,
            "max_sessions": self._max_sessions,
            "active_sessions": self.active_sessions,
            "idle_ttl_s": int(self._idle_ttl_s),
            "input": True,
            "clipboard": True,
        }

    def describe(self) -> str:
        if not self.available:
            return f"off ({self.unavailable_reason})"
        capability = self.capabilities()
        if capability is None:
            return "on (no displays found yet)"
        count = capability["displays"]
        return f"on ({count} display{'s' if count != 1 else ''})"

    def accept(self, accept: dict[str, Any]) -> None:
        """Handle a Relay ``accept`` notification without blocking the control loop."""
        address = accept.get("address")
        if not isinstance(address, str) or not address.startswith("wss://"):
            log.warning("Ignoring a WebSocket accept without a valid address.")
            return
        with self._lock:
            if not self.available:
                rejection: tuple[int, str] | None = (403, "Screen Control is disabled on this listener")
            elif self._accepting >= MAX_PENDING_ACCEPTS:
                rejection = (503, "Too many pending Screen Control connections")
            else:
                rejection = None
                self._accepting += 1
        if rejection is None:
            thread = threading.Thread(
                target=self._accept, args=(address,), name="privy-screen-accept", daemon=True
            )
        else:
            thread = threading.Thread(
                target=self._reject, args=(address, *rejection), name="privy-screen-reject", daemon=True
            )
        thread.start()

    def _reject(self, address: str, status: int, description: str) -> None:
        try:
            ws = self._connect(create_reject_url(address, status, description), timeout=ACCEPT_TIMEOUT_S)
            ws.close()
        except websocket.WebSocketBadStatusException:
            pass
        except Exception as exc:  # noqa: BLE001
            log.debug("Rejecting a WebSocket failed: %s", redact_relay_secrets(str(exc)))
        log.info("SCREEN rejected an incoming connection: %s", description)

    def _accept(self, address: str) -> None:
        started = time.monotonic()
        try:
            ws = self._connect(address, timeout=ACCEPT_TIMEOUT_S)
        except Exception as exc:  # noqa: BLE001
            log.warning(
                "Accepting a Screen Control connection failed after %.3fs (%s: %s)",
                time.monotonic() - started,
                type(exc).__name__,
                "late accept"
                if "accepted connection too late" in str(exc)
                else redact_relay_secrets(str(exc)),
            )
            return
        finally:
            with self._lock:
                self._accepting -= 1
        self.serve(WebSocketChannel(ws, name="screen"), accept_s=time.monotonic() - started)

    def serve(self, channel: Any, *, accept_s: float = 0) -> None:
        """Run one session over an accepted channel until it ends (blocks the calling thread)."""
        started = time.monotonic()
        claimed = None
        with self._lock:
            generation = self._stop_generation
        try:
            try:
                message = channel.recv(HELLO_TIMEOUT_S)
                if message is None:
                    raise ProtocolError("bad_request", "no screen hello arrived in time")
                viewer, settings = parse_hello(message)
            except ChannelClosed:
                log.info("SCREEN disconnected before hello after %.3fs", time.monotonic() - started)
                return
            except ProtocolError as exc:
                _send_error(channel, exc.code, str(exc))
                return
            hello_at = time.monotonic()
            token = viewer.get("session")
            with self._lock:
                self._stopped = {key: until for key, until in self._stopped.items() if until > hello_at}
                if not self.available:
                    error = ("unavailable", "Screen Control is not available on this listener.")
                elif generation != self._stop_generation or token in self._stopped:
                    error = ("stopped_locally", "The person at the remote machine stopped the session.")
                elif token and token in self._viewers:
                    error = ("session_pending", "The previous connection is still closing.")
                elif len(self._sessions) + self._reserved >= self._max_sessions:
                    error = (
                        "capacity",
                        f"This listener already serves {self._max_sessions} screen sessions.",
                    )
                else:
                    error = None
                    self._reserved += 1
                    if token:
                        self._viewers.add(token)
                        claimed = token
            if error is not None:
                _send_error(channel, *error)
                return
            try:
                session = ScreenSession(self, channel, viewer, settings, idle_ttl_s=self._idle_ttl_s)
            except Exception as exc:  # noqa: BLE001 - e.g. no displays or no Pillow
                with self._lock:
                    self._reserved -= 1
                    stopped = self._closed or generation != self._stop_generation
                if stopped:
                    _send_error(
                        channel, "stopped_locally", "The person at the remote machine stopped the session."
                    )
                    return
                log.warning(
                    "SCREEN setup failed after %.3fs (%s)", time.monotonic() - hello_at, type(exc).__name__
                )
                code = "startup_timeout" if isinstance(exc, FutureTimeout) else "unavailable"
                _send_error(channel, code, "The remote desktop cannot be captured right now.")
                return
            with self._lock:
                self._reserved -= 1
                stopped = self._closed or generation != self._stop_generation
                if not stopped and not channel.closed:
                    self._sessions[session.id] = session
            if stopped:
                _send_error(
                    channel, "stopped_locally", "The person at the remote machine stopped the session."
                )
                return
            try:
                if channel.closed:
                    session.end("viewer_disconnected")
                    return
                self._update_banner()
                who = f"{viewer.get('user') or 'someone'}@{viewer.get('host') or 'unknown'}"
                log.info(
                    "SCREEN open %s by %s (display %s, %s) accept=%.3fs hello=%.3fs setup=%.3fs",
                    short_id(session.id),
                    who,
                    settings.display if settings.display is not None else "primary",
                    "view only" if settings.view_only else "control",
                    accept_s,
                    hello_at - started,
                    time.monotonic() - hello_at,
                )
                session.run()
            finally:
                with self._lock:
                    self._sessions.pop(session.id, None)
                self._update_banner()
                log.info(
                    "SCREEN close %s reason=%s after %ss, %d updates, first frame %s",
                    short_id(session.id),
                    session.end_reason,
                    int(time.time() - session.started_at),
                    session.frames,
                    "n/a" if session.first_frame_s is None else f"{session.first_frame_s:.2f}s",
                )
        finally:
            if claimed:
                with self._lock:
                    self._viewers.discard(claimed)
            channel.close()

    def stop_all(self, reason: str) -> None:
        with self._lock:
            self._stop_generation += 1
            if reason == "stopped_locally":
                # If the final close notice is lost, retries from that page must still
                # respect Stop. An explicit Connect creates a fresh viewer token.
                self._stopped.update(dict.fromkeys(self._viewers, time.monotonic() + 600))
            sessions = list(self._sessions.values())
        for session in sessions:
            session.end(reason)

    def close(self) -> None:
        with self._lock:
            self._closed = True
        self.stop_all("listener_shutdown")
        banner = self._banner
        if banner is not None:
            try:
                banner.close()
            except Exception:  # noqa: BLE001 - best effort at shutdown
                log.debug("Closing the screen banner failed", exc_info=True)

    def _shared_backend(self) -> Any:
        with self._backend_lock:
            if self._backend is None:
                if self._backend_factory is None:
                    raise RuntimeError("Screen Control is not available")
                self._backend = self._backend_factory()
            return self._backend

    def _lookup(self, name: str, timeout: float) -> Any:
        # Share a single outstanding native call per operation. A hung shell extension
        # must not grow a new thread for each connection or hold the admission lock.
        def resolve() -> None:
            try:
                result.set_result(getattr(self._shared_backend(), name)())
            except Exception as exc:  # noqa: BLE001 - propagate backend failures to the caller
                result.set_exception(exc)

        with self._lock:
            result = self._lookups.get(name)
            if result is None or result.done():
                result = self._lookups[name] = Future()
                threading.Thread(target=resolve, name=f"privy-screen-{name}", daemon=True).start()
        return result.result(timeout=timeout)

    def displays(self) -> list[Monitor]:
        return self._lookup("monitors", DISPLAY_TIMEOUT_S)

    def downloads(self) -> str | None:
        try:
            return self._lookup("downloads_dir", DOWNLOADS_TIMEOUT_S)
        except Exception as exc:  # noqa: BLE001 - an optional upload destination
            log.warning("SCREEN optional Downloads lookup skipped (%s)", type(exc).__name__)
            return None

    def _update_banner(self) -> None:
        with self._lock:
            sessions = list(self._sessions.values())
            if self._banner is None and sessions and self._banner_factory is not None and not self._closed:
                try:
                    self._banner = self._banner_factory(lambda: self.stop_all("stopped_locally"))
                except Exception as exc:  # noqa: BLE001 - the banner is a courtesy, not a gate
                    log.warning("The Screen Control banner is unavailable: %s", exc)
                    self._banner_factory = None
            banner = self._banner
        if banner is None:
            return
        try:
            banner.update(banner_text(sessions))
        except Exception as exc:  # noqa: BLE001
            log.warning("Updating the Screen Control banner failed: %s", exc)


def banner_text(sessions: list[ScreenSession]) -> str:
    """What the person at this machine sees while anyone is viewing or controlling it."""
    if not sessions:
        return ""

    def who(session: ScreenSession) -> str:
        user, host = session.viewer.get("user"), session.viewer.get("host")
        return f"{user}@{host}" if user and host else user or host or "Someone"

    if len(sessions) == 1:
        session = sessions[0]
        verb = "viewing" if session.view_only else "controlling"
        return f"{who(session)} is {verb} this screen with privy"
    names = ", ".join(f"{who(s)} ({'view' if s.view_only else 'control'})" for s in sessions)
    return f"{len(sessions)} people are connected with privy: {names}"


def _send_error(channel: Any, code: str, message: str) -> None:
    try:
        channel.send(json.dumps({"type": "error", "code": code, "message": message}))
    except ChannelClosed:
        pass
