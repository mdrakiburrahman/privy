"""Screen Control hub bridge: capability gating, ownership, the browser stream, input, and uploads."""

from __future__ import annotations

import base64
import json
import queue
import struct
import threading
import time
from pathlib import Path

import pytest
from hub_fakes import FakeListener, Hub
from screen_fakes import RecordingBanner, SyntheticDesktop, presses, unpack_update

from privy.hub.app import HubApp
from privy.hub.screens import KIND_JSON, KIND_UPDATE, safe_file_name
from privy.screen import ScreenManager
from privy.transfer import TransferResult

BOX = "dev/box1_windows"
OTHER = "dev/box2_windows"
OWNER = "screen-owner-0123456789"
REQUEST = "screen-request-0123456789"


@pytest.fixture
def screen_hub(tmp_path):
    desktop = SyntheticDesktop()
    manager = ScreenManager(backend_factory=lambda: desktop, banner_factory=RecordingBanner, max_sessions=1)
    listener = FakeListener(
        info={
            "hostname": "desk",
            "platform": {"system": "Windows"},
            "capabilities": {"languages": ["powershell"], "screen": manager.capabilities()},
        },
        screen=manager,
    )
    hub = Hub(tmp_path, {BOX: listener})
    hub.app.rest.screens.set_staging_root(tmp_path / "staging")
    yield hub, desktop, listener, manager
    hub.app.rest.screens.close()
    manager.close()


def open_screen(hub, **extra):
    return hub.call("POST", "/v1/screens", {"target": BOX, "owner": OWNER, "request_id": REQUEST, **extra})


def call(hub, route, **args):
    return hub.call("POST", f"/v1/screens/{REQUEST}/{route}", {"owner": OWNER, **args})


def click(x, y):
    return [{"t": "down", "x": x, "y": y, "b": "left"}, {"t": "up", "x": x, "y": y, "b": "left"}]


class Stream:
    """The page's end of ``/stream``: decodes ``[kind][length][payload]`` messages as they arrive."""

    def __init__(self, hub) -> None:
        response = call(hub, "stream")
        assert response.status == 200 and response.content_type == "application/octet-stream"
        self.messages: queue.Queue = queue.Queue()
        self.buffer = b""
        self.thread = threading.Thread(target=response.stream, args=(self.write,), daemon=True)
        self.thread.start()

    def write(self, data: bytes) -> None:
        self.buffer += data
        while len(self.buffer) >= 5:
            kind, length = struct.unpack(">BI", self.buffer[:5])
            if len(self.buffer) < 5 + length:
                return
            payload, self.buffer = self.buffer[5 : 5 + length], self.buffer[5 + length :]
            self.messages.put((kind, json.loads(payload) if kind == KIND_JSON else payload))

    def next(self, kind: int, message_type: str | None = None):
        deadline = time.monotonic() + 10
        while True:
            got, payload = self.messages.get(timeout=max(0.01, deadline - time.monotonic()))
            if got == kind and (message_type is None or payload["type"] == message_type):
                return payload


def test_screens_need_a_capable_listener_and_belong_to_their_workspace(screen_hub):
    hub, _, _, manager = screen_hub
    legacy = hub.call("POST", "/v1/screens", {"target": OTHER, "owner": OWNER, "request_id": REQUEST})
    assert (legacy.status, legacy.payload["error"]["code"]) == (409, "screen_unavailable")
    assert hub.call("GET", "/v1/screens").status == 405
    assert hub.call("POST", "/v1/screens", b"{}", headers={"Content-Type": "text/plain"}).status == 415

    opened = open_screen(hub)
    assert opened.status == 200
    assert [d["left"] for d in opened.payload["displays"]] == [0, -480]
    assert opened.payload["downloads_dir"] == "C:\\Users\\tester\\Downloads"
    assert open_screen(hub).payload["error"]["code"] == "already_opened"
    stranger = hub.call(
        "POST", f"/v1/screens/{REQUEST}/input", {"owner": "someone-else-0123456789", "seq": 1}
    )
    assert stranger.status == 403
    busy = open_screen(hub, request_id="screen-request-another-01")
    assert (busy.status, busy.payload["error"]["code"]) == (429, "screen_capacity")

    hub.app.rest.screens.close()
    deadline = time.monotonic() + 5
    while manager.active_sessions and time.monotonic() < deadline:
        time.sleep(0.02)
    assert manager.active_sessions == 0
    assert call(hub, "input", seq=2).payload["error"]["code"] == "screen_closed"


def test_stream_input_and_settings_reach_the_listener_without_recording_content(screen_hub):
    hub, desktop, _, _ = screen_hub
    ready = open_screen(hub, display=2, max_width=240, max_height=320).payload
    stream = Stream(hub)
    assert stream.next(KIND_JSON)["type"] == "attached"
    header, tiles = unpack_update(stream.next(KIND_UPDATE))
    assert header["key"] and header["epoch"] == ready["epoch"] and tiles

    events = [
        *click(0, 0),
        {"t": "key", "code": "KeyS", "down": True},
        {"t": "key", "code": "KeyS", "down": False},
    ]
    first = call(hub, "input", seq=1, epoch=ready["epoch"], events=events, ack=header["seq"])
    assert first.payload == {"ok": True, "duplicate": False}
    assert call(hub, "input", seq=1, epoch=ready["epoch"], events=click(5, 5)).payload["duplicate"] is True
    call(hub, "input", seq=2, epoch=ready["epoch"], events=[{"t": "key", "code": "Enter", "down": True}])
    recorded = desktop.wait_for(lambda events: ("key", "Enter", True) in events)
    assert presses(recorded) == [("left", (-479, 41))]

    assert call(hub, "control", action="settings", display=1).status == 200
    assert stream.next(KIND_JSON, "geometry")["display"] == 1
    assert call(hub, "control", action="clipboard", text="secret clipboard ✓").status == 200
    desktop.wait_for(lambda events: ("clipboard", "secret clipboard ✓") in events)
    large = "line of clipboard text\n" * 15000
    assert call(hub, "control", action="clipboard", text=large).status == 200
    desktop.wait_for(lambda events: ("clipboard", large) in events)

    assert call(hub, "close").payload["state"] == "closed"
    assert stream.next(KIND_JSON, "closed")
    stream.thread.join(5)
    assert not stream.thread.is_alive()
    desktop.wait_for(lambda _: not desktop.pressed_keys)
    audit = hub.audit_path.read_text(encoding="utf-8")
    assert '"screen.open"' in audit and '"screen.close"' in audit
    assert "secret clipboard" not in audit and "KeyS" not in audit and OWNER not in audit
    body = json.dumps({"owner": OWNER, "action": "clipboard", "text": "secret clipboard"}).encode()
    label = HubApp.describe("POST", f"/v1/screens/{REQUEST}/control", body)
    assert OWNER not in label and "secret clipboard" not in label


def test_dropped_files_are_staged_then_uploaded_by_the_transfer_job(screen_hub, tmp_path):
    hub, _, listener, _ = screen_hub
    received = []

    def transfer(direction, local, remote, overwrite, progress):
        received.append((direction, Path(local).read_bytes(), remote, overwrite))
        return TransferResult(direction, str(local), str(remote), 11, "a" * 64, "t")

    listener.transfer = transfer
    open_screen(hub)
    begun = call(hub, "files", action="begin", name="..\\..\\Windows\\report?.txt", size=11).payload
    assert begun["name"] == "report_.txt"
    upload = begun["upload_id"]
    downloads = "C:\\Users\\tester\\Downloads"
    assert call(hub, "files", action="commit", upload_id=upload, directory=downloads).status == 409
    chunk = base64.b64encode(b"hello world").decode()
    assert call(hub, "files", action="chunk", upload_id=upload, offset=5, data_b64=chunk).status == 409
    assert (
        call(hub, "files", action="chunk", upload_id=upload, offset=0, data_b64=chunk).payload["received"]
        == 11
    )
    assert call(hub, "files", action="commit", upload_id=upload, directory="Downloads").status == 400

    committed = call(
        hub, "files", action="commit", upload_id=upload, directory=downloads, name=begun["name"]
    ).payload
    assert committed["remote_path"] == "C:\\Users\\tester\\Downloads\\report_.txt"
    staging = tmp_path / "staging"
    deadline = time.monotonic() + 10
    while any(path.is_file() for path in staging.rglob("*")) and time.monotonic() < deadline:
        time.sleep(0.05)
    assert hub.jobs.get(committed["job_id"]).state == "succeeded"
    assert received == [("upload", b"hello world", committed["remote_path"], False)]
    assert not any(path.is_file() for path in staging.rglob("*"))


@pytest.mark.parametrize(
    ("name", "expected"),
    [
        ("report.txt", "report.txt"),
        ("..\\..\\Windows\\win.ini", "win.ini"),
        ("../../etc/passwd", "passwd"),
        ("a:b|c?.txt", "a_b_c_.txt"),
        ("CON", "_CON"),
        ("lpt1.txt", "_lpt1.txt"),
        ("trailing. ", "trailing"),
        ("..", None),
        ("", None),
        (None, None),
    ],
)
def test_dropped_file_names_are_safe_on_windows(name, expected):
    assert safe_file_name(name) == expected
