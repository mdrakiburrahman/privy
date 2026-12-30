"""Screen Control listener: protocol checks, tile encoding, sessions, and the WebSocket channel."""

from __future__ import annotations

import json
import os
import queue
import random
import socket
import threading
import time
from concurrent.futures import ThreadPoolExecutor

import pytest
import websocket
from PIL import Image, ImageChops
from screen_fakes import MemoryChannel, RecordingBanner, SyntheticDesktop, presses, unpack_update

from privy._wschannel import ChannelClosed, WebSocketChannel
from privy.screen import (
    MAX_EVENTS,
    MAX_TEXT_CHARS,
    QUALITIES,
    TILE,
    WINDOW_UPDATES,
    DesktopUnavailable,
    Frame,
    Monitor,
    ProtocolError,
    ScreenManager,
    TileEncoder,
    merge_tiles,
    pack_update,
    parse_events,
    parse_hello,
)

HELLO = {
    "type": "hello",
    "kind": "screen",
    "protocol_version": 1,
    "viewer": {"user": "ana", "host": "laptop"},
}


class Viewer:
    """The hub's end of one session, speaking protocol v1 directly to a manager."""

    def __init__(self, manager: ScreenManager, **hello) -> None:
        self.channel, listener = MemoryChannel.pair()
        self.thread = threading.Thread(target=manager.serve, args=(listener,), daemon=True)
        self.thread.start()
        self.seq = 0
        self.send(**HELLO, **hello)
        self.ready = self.expect("ready", "error")

    def send(self, **message) -> None:
        self.channel.send(json.dumps(message))

    def input(self, *events, epoch: int | None = None) -> None:
        self.seq += 1
        self.send(
            type="input", epoch=self.ready["epoch"] if epoch is None else epoch, seq=self.seq, events=events
        )

    def next(self, predicate, timeout: float = 10.0):
        deadline = time.monotonic() + timeout
        while (remaining := deadline - time.monotonic()) > 0:
            message = self.channel.recv(remaining)
            if message is not None and predicate(message):
                return message
        return None

    def expect(self, *types: str, timeout: float = 10.0) -> dict:
        message = self.next(lambda m: isinstance(m, str) and json.loads(m)["type"] in types, timeout)
        assert message is not None, f"no {'/'.join(types)} message arrived"
        return json.loads(message)

    def update(self, timeout: float = 10.0):
        tiles = []
        while True:
            message = self.next(lambda m: isinstance(m, bytes), timeout)
            if message is None:
                return None
            header, part = unpack_update(message)
            tiles += part
            if header["final"]:
                return header, tiles

    def close(self) -> dict:
        self.send(type="close")
        closed = self.expect("closed")
        self.thread.join(5)
        assert not self.thread.is_alive()
        return closed


def click(x: int, y: int, button: str = "left") -> tuple[dict, dict]:
    return {"t": "down", "x": x, "y": y, "b": button}, {"t": "up", "x": x, "y": y, "b": button}


def manager_for(desktop: SyntheticDesktop, **options) -> ScreenManager:
    return ScreenManager(backend_factory=lambda: desktop, banner_factory=None, **options)


def frame_of(image: Image.Image) -> Frame:
    return Frame(image.width, image.height, image.width * 4, bytearray(image.tobytes("raw", "BGRX")))


def noise(size: tuple[int, int], seed: int = 1) -> Image.Image:
    return Image.frombytes("RGB", size, random.Random(seed).randbytes(size[0] * size[1] * 3))


# ---- protocol ---------------------------------------------------------------------------------


@pytest.mark.parametrize(
    ("message", "code"),
    [
        ("not json", "bad_request"),
        (b"\x00binary", "bad_request"),
        (json.dumps({**HELLO, "kind": "terminal"}), "bad_request"),
        (json.dumps({**HELLO, "protocol_version": 2}), "unsupported_version"),
        (json.dumps({**HELLO, "fps": 0}), "bad_request"),
        (json.dumps({**HELLO, "quality": "best"}), "bad_request"),
        (json.dumps({**HELLO, "view_only": "yes"}), "bad_request"),
        (json.dumps({**HELLO, "display": -1}), "bad_request"),
    ],
)
def test_hello_must_be_a_valid_v1_screen_hello(message, code):
    with pytest.raises(ProtocolError) as error:
        parse_hello(message)
    assert error.value.code == code


def test_inaccessible_desktop_waits_without_accepting_input(monkeypatch):
    monkeypatch.setattr("privy.screen.DESKTOP_POLL_S", 0.05)
    desktop = SyntheticDesktop()
    desktop.available = False
    viewer = Viewer(manager_for(desktop))
    assert viewer.expect("state")["reason"] == "desktop"
    viewer.input(*click(30, 45))
    viewer.send(type="ping", t=1)
    viewer.expect("pong")
    assert not presses(desktop.events) and not desktop.captures
    desktop.available = True
    assert viewer.expect("state")["desktop"] == "available"
    assert viewer.update()[0]["key"]
    viewer.close()


def test_capture_recovers_on_fresh_device_before_advertising_control(monkeypatch):
    monkeypatch.setattr("privy.screen.DESKTOP_POLL_S", 0.05)
    desktop = SyntheticDesktop()
    capture = desktop.capture
    failures = []
    releases = []
    replacement = Monitor(0, 0, 640, 480, primary=True, name="RDP")

    def grab(rect):
        if len(failures) < 2:
            failures.append(rect)
            desktop.displays = [replacement]
            raise DesktopUnavailable("stale device context")
        assert rect == replacement and len(releases) >= 2
        return capture(rect)

    monkeypatch.setattr(desktop, "capture", grab)
    monkeypatch.setattr(desktop, "release_thread", lambda: releases.append(True))
    viewer = Viewer(manager_for(desktop))
    state = viewer.expect("state")
    assert (state["desktop"], state["reason"]) == ("unavailable", "capture")
    geometry = viewer.expect("geometry", "state")
    assert geometry["type"] == "geometry"
    assert viewer.expect("state")["desktop"] == "available"
    header, _ = viewer.update()
    assert header["key"] and header["epoch"] == geometry["epoch"]
    viewer.send(type="ack", seq=header["seq"] + 1)
    viewer.input(*click(20, 25), epoch=geometry["epoch"])
    viewer.send(type="ping", t=1)
    viewer.expect("pong")
    assert not presses(desktop.events)
    viewer.send(type="ack", seq=header["seq"])
    viewer.input(*click(30, 45), epoch=geometry["epoch"])
    desktop.wait_for(lambda events: ("left", (30, 45)) in presses(events))
    viewer.close()


def test_display_loss_releases_held_input_without_a_viewer_command(monkeypatch):
    monkeypatch.setattr("privy.screen.DESKTOP_POLL_S", 0.05)
    desktop = SyntheticDesktop()
    viewer = Viewer(manager_for(desktop))
    viewer.update()
    viewer.input({"t": "key", "code": "ShiftLeft", "down": True}, click(30, 45)[0])
    desktop.wait_for(lambda _: desktop.pressed_keys and desktop.pressed_buttons)
    desktop.available = False
    assert viewer.expect("state")["reason"] == "desktop"
    desktop.wait_for(lambda _: not desktop.pressed_keys and not desktop.pressed_buttons)
    viewer.send(type="clipboard", text="paused")
    assert viewer.expect("notice")["code"] == "desktop_unavailable"
    assert desktop.clipboard == "synthetic clipboard"
    viewer.close()


def test_hello_viewer_names_cannot_spoof_the_banner():
    viewer, settings = parse_hello(
        json.dumps({**HELLO, "viewer": {"user": "ana\x1b[2J\nroot", "host": "h" * 500}, "view_only": True})
    )
    assert viewer == {"user": "ana?[2J?root", "host": "h" * 128}
    assert settings.view_only and settings.display is None


@pytest.mark.parametrize(
    "message",
    [
        {"events": [{"t": "move", "x": -1, "y": 0}]},
        {"events": [{"t": "move", "x": True, "y": 0}]},
        {"events": [{"t": "move", "x": 1.5, "y": 0}]},
        {"events": [{"t": "down", "x": 0, "y": 0, "b": "back"}]},
        {"events": [{"t": "wheel", "x": 0, "y": 0, "dy": 10**6}]},
        {"events": [{"t": "key", "code": "Key A", "down": True}]},
        {"events": [{"t": "key", "code": "KeyA", "down": 1}]},
        {"events": [{"t": "text", "s": ""}]},
        {"events": [{"t": "text", "s": "x" * (MAX_TEXT_CHARS + 1)}]},
        {"events": [{"t": "text", "s": "x" * MAX_TEXT_CHARS}] * 5},
        {"events": [{"t": "launch", "path": "cmd.exe"}]},
        {"events": ["click"]},
        {"events": [{"t": "release"}] * (MAX_EVENTS + 1)},
        {"events": {"t": "release"}},
    ],
)
def test_malformed_input_is_rejected(message):
    with pytest.raises(ProtocolError):
        parse_events(message)


def test_updates_split_into_messages_that_reassemble_exactly():
    tiles = [(x * 64, 0, 64, 64, bytes([x]) * (100 + x)) for x in range(10)]
    messages = pack_update(tiles, {"seq": 7, "epoch": 2, "width": 640, "height": 64, "key": True}, limit=400)
    parts = [unpack_update(message) for message in messages]
    assert len(parts) > 1
    assert [header["final"] for header, _ in parts] == [False] * (len(parts) - 1) + [True]
    assert all(header["seq"] == 7 and header["epoch"] == 2 for header, _ in parts)
    assert [tile for _, group in parts for tile in group] == tiles


def test_merged_rectangles_cover_exactly_the_changed_cells():
    rng = random.Random(7)
    for _ in range(50):
        cells = {(rng.randrange(40), rng.randrange(30)) for _ in range(rng.randrange(1, 300))}
        rects = merge_tiles(cells, max_w=16, max_h=4)
        covered = [(c, r) for c0, r0, c1, r1 in rects for r in range(r0, r1) for c in range(c0, c1)]
        assert sorted(covered) == sorted(cells)
        assert all(c1 - c0 <= 16 and r1 - r0 <= 4 for c0, r0, c1, r1 in rects)


# ---- tile encoder -----------------------------------------------------------------------------


@pytest.mark.parametrize(
    ("source", "output"),
    [((300, 200), (300, 200)), ((1280, 720), (640, 360)), ((1000, 600), (640, 384))],
)
def test_encoder_sends_only_changed_tiles_and_matches_a_full_render(source, output):
    image = noise(source)
    encoder = TileEncoder()
    quality = QUALITIES["quality"]
    keyframe = encoder.encode(frame_of(image), *output, quality)
    assert sum(w * h for _, _, w, h, _ in keyframe) == output[0] * output[1]
    assert encoder.encode(frame_of(image), *output, quality) == []

    x, y = source[0] // 2, source[1] // 2
    image.paste((255, 255, 255), (x, y, x + 9, y + 5))
    delta = encoder.encode(frame_of(image), *output, quality)
    cx, cy = x * output[0] // source[0], y * output[1] // source[1]
    assert any(tx <= cx < tx + w and ty <= cy < ty + h for tx, ty, w, h, _ in delta)
    assert sum(w * h for _, _, w, h, _ in delta) <= 4 * TILE * TILE

    full = TileEncoder()
    full.encode(frame_of(image), *output, quality)
    difference = ImageChops.difference(encoder._canvas, full._canvas)
    assert max(high for _, high in difference.getextrema()) <= 1


def test_auto_quality_resends_motion_tiles_sharper_once():
    encoder = TileEncoder()
    auto = QUALITIES["auto"]
    motion = encoder.encode(frame_of(noise((256, 128))), 256, 128, auto)
    refined = encoder.refine(auto)
    assert [tile[:4] for tile in refined] == [tile[:4] for tile in motion]
    assert sum(len(tile[4]) for tile in refined) > sum(len(tile[4]) for tile in motion)
    assert encoder.refine(auto) == []


# ---- sessions ---------------------------------------------------------------------------------


def test_refresh_reopens_capture_on_its_owner_thread_and_resends_unchanged_picture(monkeypatch):
    desktop = SyntheticDesktop()
    capture = desktop.capture
    owners, releases = [], []

    def grab(rect):
        owners.append(threading.get_ident())
        return capture(rect)

    monkeypatch.setattr(desktop, "capture", grab)
    monkeypatch.setattr(desktop, "release_thread", lambda: releases.append(threading.get_ident()))
    viewer = Viewer(manager_for(desktop), quality="quality")
    first, _ = viewer.update()
    viewer.send(type="refresh")
    recovered, _ = viewer.update()
    assert recovered["key"] and recovered["seq"] > first["seq"]
    assert releases == [owners[0]] and owners[-1] == owners[0]
    viewer.close()


def test_pointer_input_lands_on_the_chosen_display_and_stale_epochs_are_dropped():
    desktop = SyntheticDesktop()
    viewer = Viewer(manager_for(desktop), display=2, max_width=240, max_height=320)
    ready = viewer.ready
    assert [(d["left"], d["top"], d["primary"]) for d in ready["displays"]] == [
        (0, 0, True),
        (-480, 40, False),
    ]
    assert (ready["display"], ready["width"], ready["height"]) == (2, 240, 320)
    header, tiles = viewer.update()
    assert header["key"] and sum(w * h for _, _, w, h, _ in tiles) == 240 * 320

    viewer.input(*click(0, 0), *click(239, 319, "right"), {"t": "down", "x": 120, "y": 160, "b": "middle"})
    events = desktop.wait_for(lambda events: len(presses(events)) == 3)
    assert presses(events) == [("left", (-479, 41)), ("right", (-1, 679)), ("middle", (-239, 361))]

    viewer.send(type="settings", display=1)
    geometry = viewer.expect("geometry")
    assert geometry["epoch"] > ready["epoch"] and (geometry["width"], geometry["height"]) == (240, 135)
    stale = [
        {"t": "up", "x": 120, "y": 160, "b": "middle"},
        *click(10, 10),
        {"t": "key", "code": "KeyA", "down": True},
    ]
    viewer.input(*stale, epoch=ready["epoch"])
    viewer.input(*click(120, 67), epoch=geometry["epoch"])
    events = desktop.wait_for(lambda events: len(presses(events)) == 4)
    assert presses(events)[3] == ("left", (321, 180))
    assert ("button", "middle", False, (-239, 361)) in events
    assert ("key", "KeyA", True) in events
    viewer.close()
    assert not desktop.pressed_keys and not desktop.pressed_buttons


def test_pressed_input_is_released_when_control_stops():
    desktop = SyntheticDesktop()
    viewer = Viewer(manager_for(desktop))
    viewer.input({"t": "key", "code": "ShiftLeft", "down": True}, {"t": "down", "x": 5, "y": 5, "b": "left"})
    desktop.wait_for(lambda _: desktop.pressed_keys == {"ShiftLeft"} and desktop.pressed_buttons == {"left"})

    viewer.send(type="settings", view_only=True)
    desktop.wait_for(lambda _: not desktop.pressed_keys and not desktop.pressed_buttons)
    viewer.input({"t": "key", "code": "KeyQ", "down": True})
    viewer.send(type="clipboard", text="must not land")
    assert [viewer.expect("notice")["code"] for _ in range(2)] == ["view_only", "view_only"]
    assert ("key", "KeyQ", True) not in desktop.events and desktop.clipboard == "synthetic clipboard"

    viewer.send(type="settings", view_only=False)
    viewer.input({"t": "key", "code": "ControlLeft", "down": True})
    desktop.wait_for(lambda _: desktop.pressed_keys == {"ControlLeft"})
    viewer.channel.close()
    viewer.thread.join(5)
    assert not viewer.thread.is_alive() and not desktop.pressed_keys


def test_idle_session_ends_and_releases_input():
    desktop = SyntheticDesktop()
    viewer = Viewer(manager_for(desktop, idle_ttl_s=1.0))
    viewer.input({"t": "key", "code": "AltLeft", "down": True})
    assert viewer.expect("closed", timeout=5)["reason"] == "idle"
    assert ("key", "AltLeft", False) in desktop.events and not desktop.pressed_keys


class AnimatedDesktop(SyntheticDesktop):
    """Every capture differs: a white square moves across the primary display."""

    def capture(self, rect):
        with self.lock:
            self.marks = [(self.captures * 20 % 600, 100)]
        return super().capture(rect)


def test_capture_waits_for_the_viewer_to_acknowledge_updates():
    viewer = Viewer(manager_for(AnimatedDesktop()), fps=30)
    headers = [viewer.update()[0] for _ in range(WINDOW_UPDATES)]
    assert viewer.update(timeout=0.8) is None
    viewer.send(type="ack", seq=headers[-1]["seq"])
    assert viewer.update()[0]["seq"] == headers[-1]["seq"] + 1
    viewer.close()


def test_remote_copies_reach_the_viewer_but_its_own_clipboard_is_not_echoed():
    desktop = SyntheticDesktop()
    viewer = Viewer(manager_for(desktop))
    viewer.send(type="clipboard", text="from the viewer ✓")
    assert viewer.expect("notice")["code"] == "clipboard_set"
    assert desktop.clipboard == "from the viewer ✓"
    assert viewer.next(lambda m: isinstance(m, str) and json.loads(m)["type"] == "clipboard", 1.2) is None

    desktop.copy_remotely("copied remotely")
    assert viewer.expect("clipboard") == {"type": "clipboard", "text": "copied remotely", "reason": "copy"}
    desktop.copy_remotely("half an emoji \ud83d")
    raw = viewer.next(lambda m: isinstance(m, str) and json.loads(m)["type"] == "clipboard")
    assert raw.isascii() and json.loads(raw)["text"] == "half an emoji \ud83d"
    viewer.send(type="clipboard_get")
    assert viewer.expect("clipboard")["reason"] == "get"
    viewer.close()


def test_manager_caps_sessions_and_the_banner_stop_button_ends_them():
    banners: list[RecordingBanner] = []
    manager = ScreenManager(
        backend_factory=SyntheticDesktop,
        banner_factory=lambda stop: banners.append(RecordingBanner(stop)) or banners[-1],
        max_sessions=1,
    )
    assert manager.capabilities()["displays"] == 2
    first = Viewer(manager, view_only=True, session="viewer-1")
    assert first.ready["type"] == "ready"
    assert banners[0].texts[-1] == "ana@laptop is viewing this screen with privy"
    first.send(type="settings", view_only=False)
    deadline = time.monotonic() + 5
    while (
        banners[0].texts[-1] != "ana@laptop is controlling this screen with privy"
        and time.monotonic() < deadline
    ):
        time.sleep(0.02)
    assert banners[0].texts[-1] == "ana@laptop is controlling this screen with privy"
    assert Viewer(manager).ready["code"] == "capacity"

    banners[0].on_stop()
    assert first.expect("closed")["reason"] == "stopped_locally"
    first.thread.join(5)
    assert banners[0].texts[-1] == ""
    assert Viewer(manager, session="viewer-1").ready["code"] == "stopped_locally"
    Viewer(manager, session="viewer-2").close()
    manager.close()
    assert banners[0].closed and manager.capabilities() is None

    disabled = ScreenManager(enabled=False)
    assert disabled.capabilities() is None
    assert Viewer(disabled).ready["code"] == "unavailable"


def test_peer_gone_before_hello_or_during_ready_releases_admission(monkeypatch):
    manager = ScreenManager(backend_factory=SyntheticDesktop, max_sessions=1)
    peer, listener = MemoryChannel.pair()
    peer.close()
    manager.serve(listener)
    peer, listener = MemoryChannel.pair()
    peer.send(json.dumps(HELLO))

    def drop_ready(message):
        peer.close()
        raise ChannelClosed("closed by peer (1000)")

    monkeypatch.setattr(listener, "send", drop_ready)
    manager.serve(listener)
    assert manager.active_sessions == 0
    Viewer(manager).close()


def test_stalled_optional_folder_is_shared_and_does_not_delay_capture(monkeypatch):
    desktop = SyntheticDesktop()
    release = threading.Event()
    calls = []

    def stalled():
        calls.append(1)
        release.wait(5)

    monkeypatch.setattr(desktop, "downloads_dir", stalled)
    manager = ScreenManager(backend_factory=lambda: desktop)
    try:
        for _ in range(2):
            viewer = Viewer(manager)
            assert viewer.ready["downloads_dir"] is None and viewer.update(timeout=2)
            viewer.close()
        assert calls == [1]
    finally:
        release.set()


def test_startup_and_capture_timeouts_release_capacity_without_duplicate_sessions(monkeypatch):
    desktop = SyntheticDesktop()
    release = threading.Event()
    manager = ScreenManager(backend_factory=lambda: desktop, max_sessions=1)
    monkeypatch.setattr("privy.screen.DISPLAY_TIMEOUT_S", 0.1)
    monkeypatch.setattr("privy.screen.FIRST_FRAME_TIMEOUT_S", 0.3)
    monitors = desktop.monitors
    monkeypatch.setattr(desktop, "monitors", lambda: (release.wait(5), monitors())[1])
    try:
        assert Viewer(manager).ready["code"] == "startup_timeout"
        assert manager.active_sessions == 0
    finally:
        release.set()
    capture = desktop.capture
    unblock = threading.Event()
    monkeypatch.setattr(desktop, "capture", lambda rect: (unblock.wait(5), capture(rect))[1])
    try:
        viewer = Viewer(manager, session="page")
        assert viewer.ready["type"] == "ready"
        assert Viewer(manager, session="page").ready["code"] == "session_pending"
        assert viewer.expect("closed", timeout=2)["reason"] == "first_frame_timeout"
        viewer.thread.join(1)
        assert manager.active_sessions == 0
    finally:
        unblock.set()


class SlowDesktop(SyntheticDesktop):
    def monitors(self):
        time.sleep(0.2)
        return super().monitors()


def test_simultaneous_hellos_never_exceed_the_session_cap():
    manager = ScreenManager(backend_factory=SlowDesktop, banner_factory=None, max_sessions=2)
    with ThreadPoolExecutor(4) as pool:
        viewers = list(pool.map(lambda _: Viewer(manager), range(4)))
    assert sorted(viewer.ready["type"] for viewer in viewers) == ["error", "error", "ready", "ready"]
    for viewer in viewers:
        if viewer.ready["type"] == "ready":
            viewer.close()


def test_accept_turns_senders_away_when_disabled_and_ignores_bad_addresses():
    addresses: queue.Queue[str] = queue.Queue()

    def connect(url, timeout):
        addresses.put(url)
        raise OSError("relay unreachable")

    accept = "wss://ns.servicebus.windows.net/$hc/desktop?sb-hc-action=accept&sb-hc-id=abc"
    ScreenManager(enabled=False, connect=connect).accept({"address": accept})
    rejected = addresses.get(timeout=5)
    assert rejected.startswith(accept + "&") and "sb-hc-statusCode=403" in rejected

    manager = ScreenManager(backend_factory=SyntheticDesktop, banner_factory=None, connect=connect)
    manager.accept({"address": "https://elsewhere.example/accept"})
    manager.accept({"address": accept})
    assert addresses.get(timeout=5) == accept
    assert addresses.empty()


# ---- WebSocket channel ------------------------------------------------------------------------


def _over(sock: socket.socket) -> websocket.WebSocket:
    ws = websocket.WebSocket()
    ws.sock, ws.connected = sock, True
    return ws


def test_channel_keeps_order_reassembles_fragments_and_closes_cleanly():
    ours, theirs = socket.socketpair()
    theirs.settimeout(10)
    channel = WebSocketChannel(_over(ours), name="test")
    peer = _over(theirs)
    payload = os.urandom(3 * 1024 * 1024)
    channel.send(payload)
    channel.send("after the big one ✓")
    assert peer.recv() == payload and peer.recv() == "after the big one ✓"

    peer.send_frame(websocket.ABNF.create_frame(b"frag", websocket.ABNF.OPCODE_BINARY, fin=0))
    peer.send_frame(websocket.ABNF.create_frame(b"mented", websocket.ABNF.OPCODE_CONT, fin=1))
    peer.ping(b"are you there")
    assert channel.recv(5) == b"fragmented"
    assert peer.recv_data(control_frame=True) == (websocket.ABNF.OPCODE_PONG, b"are you there")

    channel.close("done")
    opcode, _ = peer.recv_data(control_frame=True)
    assert opcode == websocket.ABNF.OPCODE_CLOSE
    assert channel.join(5) and channel.closed_reason == "done"
    with pytest.raises(ChannelClosed):
        channel.send("too late")
    theirs.close()
