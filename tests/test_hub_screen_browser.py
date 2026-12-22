"""Screen Control in real Chromium against a hub and a synthetic listener desktop, without Relay credentials."""

from __future__ import annotations

import threading
import time
from pathlib import Path

import pytest
from hub_fakes import FakeListener, Hub
from screen_fakes import LEFT, PRIMARY, SyntheticDesktop, presses

from privy.hub.app import HubHTTPServer
from privy.screen import ScreenManager, virtual_bounds
from privy.transfer import TransferResult

browser_api = pytest.importorskip("playwright.sync_api", reason="optional browser checks require playwright")
BOX = "dev/box1_windows"
PAGE = "http://127.0.0.1:7750/ui/screen?target=dev%2Fbox1_windows"
PRIMARY_RGB, LEFT_RGB = (160, 90, 40), (40, 70, 150)


@pytest.fixture
def screen_browser(tmp_path):
    desktop = SyntheticDesktop()
    manager = ScreenManager(backend_factory=lambda: desktop, banner_factory=None)
    received: list[tuple[bytes, str]] = []

    def transfer(direction, local, remote, overwrite, progress):
        data = Path(local).read_bytes()
        received.append((data, remote))
        return TransferResult(direction, str(local), str(remote), len(data), "a" * 64, "t")

    listener = FakeListener(
        info={
            "hostname": "screen-host",
            "platform": {"system": "Windows"},
            "capabilities": {"languages": ["powershell"], "screen": manager.capabilities()},
        },
        screen=manager,
        transfer=transfer,
    )
    hub = Hub(tmp_path, {BOX: listener})
    hub.app.rest.screens.set_staging_root(tmp_path / "staging")
    hub.app.set_port(7750)
    server = HubHTTPServer(("127.0.0.1", 7750), hub.app)
    thread = threading.Thread(target=server.serve_forever, daemon=True)
    thread.start()
    try:
        with browser_api.sync_playwright() as playwright:
            browser = playwright.chromium.launch()
            context = browser.new_context(
                viewport={"width": 1500, "height": 1100}, permissions=["clipboard-read", "clipboard-write"]
            )
            page = context.new_page()
            errors: list[str] = []
            page.on("pageerror", lambda error: errors.append(str(error)))
            page.on(
                "console", lambda message: errors.append(message.text) if message.type == "error" else None
            )
            yield page, desktop, manager, received, errors
            browser.close()
    finally:
        hub.app.rest.screens.close()
        manager.close()
        server.shutdown()
        server.server_close()
        thread.join(timeout=5)


def state(page) -> dict[str, str]:
    return page.locator("#screen-control").evaluate("root => ({...root.dataset})")


def wait_frames(page, count: int) -> None:
    page.wait_for_function(
        "count => Number(document.querySelector('#screen-control').dataset.frames || 0) >= count", arg=count
    )


def connect(page) -> None:
    page.goto(PAGE)
    wait_frames(page, 1)


def select(page, value: str) -> None:
    before = state(page)
    page.select_option("#screen-display", value)
    page.wait_for_function(
        "epoch => document.querySelector('#screen-control').dataset.epoch !== epoch", arg=before["epoch"]
    )
    wait_frames(page, int(before["frames"]) + 1)


def pixel(page, fx: float, fy: float) -> list[int]:
    return page.evaluate(
        """([fx, fy]) => {
          const canvas = document.querySelector("#screen-canvas");
          const x = Math.floor(canvas.width * fx), y = Math.floor(canvas.height * fy);
          return [...canvas.getContext("2d").getImageData(x, y, 1, 1).data.slice(0, 3)];
        }""",
        [fx, fy],
    )


def close_to(actual, expected) -> bool:
    return all(abs(a - b) <= 12 for a, b in zip(actual, expected))


def aim(page, display, point):
    """Where to click on the page to hit a physical point, and where the listener will inject it."""
    box = page.locator("#screen-canvas").bounding_box()
    width, height = page.locator("#screen-canvas").evaluate("canvas => [canvas.width, canvas.height]")
    cx = (point[0] - display.left) * width // display.width
    cy = (point[1] - display.top) * height // display.height
    position = (box["x"] + (cx + 0.5) * box["width"] / width, box["y"] + (cy + 0.5) * box["height"] / height)
    landed = (
        display.left + min(display.width - 1, (2 * cx + 1) * display.width // (2 * width)),
        display.top + min(display.height - 1, (2 * cy + 1) * display.height // (2 * height)),
    )
    return position, landed


def test_each_display_renders_and_input_lands_where_it_was_aimed(screen_browser):
    page, desktop, _, _, errors = screen_browser
    connect(page)
    assert page.locator("#screen-display option").all_text_contents()[-1] == "All displays"
    assert close_to(pixel(page, 0.5, 0.5), PRIMARY_RGB)

    select(page, "2")
    assert close_to(pixel(page, 0.5, 0.5), LEFT_RGB)
    corners = [(LEFT.left, LEFT.top), (LEFT.left + LEFT.width - 1, LEFT.top + LEFT.height - 1)]
    expected = []
    for corner, button in zip(corners, ("left", "right")):
        position, landed = aim(page, LEFT, corner)
        page.mouse.click(*position, button=button)
        expected.append((button, landed))
        assert abs(landed[0] - corner[0]) <= 2 and abs(landed[1] - corner[1]) <= 2
    page.mouse.wheel(0, 240)
    events = desktop.wait_for(
        lambda events: len(presses(events)) == 2 and any(e[0] == "wheel" for e in events)
    )
    assert presses(events) == expected
    assert next(e for e in events if e[0] == "wheel")[1:3] == (0, 288)

    page.keyboard.press("Shift+KeyA")
    page.keyboard.press("F5")
    page.keyboard.insert_text("日本 ✓")
    events = desktop.wait_for(lambda events: ("text", "日本 ✓") in events)
    keys = [(e[1], e[2]) for e in events if e[0] == "key"]
    assert keys == [
        ("ShiftLeft", True),
        ("KeyA", True),
        ("KeyA", False),
        ("ShiftLeft", False),
        ("F5", True),
        ("F5", False),
    ]

    select(page, "0")
    position, landed = aim(page, virtual_bounds(desktop.displays), (PRIMARY.left + 5, PRIMARY.top + 5))
    page.mouse.click(*position)
    events = desktop.wait_for(lambda events: len(presses(events)) == 3)
    assert presses(events)[-1] == ("left", landed)
    assert not errors


def test_view_only_blocks_input_and_leaving_focus_releases_held_keys(screen_browser):
    page, desktop, manager, _, errors = screen_browser
    connect(page)
    position, _ = aim(page, PRIMARY, (320, 180))
    page.mouse.click(*position)
    page.keyboard.down("ControlLeft")
    desktop.wait_for(lambda _: desktop.pressed_keys == {"ControlLeft"})
    page.locator("h1").click()
    desktop.wait_for(lambda _: not desktop.pressed_keys)
    page.keyboard.up("ControlLeft")

    page.check("#screen-view-only")
    page.wait_for_function("() => document.querySelector('[data-keys=win]').disabled")
    count = len(desktop.events)
    page.mouse.click(*position)
    page.keyboard.press("KeyQ")
    page.mouse.wheel(0, 120)
    time.sleep(1)
    assert desktop.events[count:] == []
    assert page.locator("#screen-clipboard-send").is_disabled()

    page.uncheck("#screen-view-only")
    page.wait_for_function("() => !document.querySelector('[data-keys=win]').disabled")
    page.mouse.click(*position)
    page.keyboard.down("AltLeft")
    desktop.wait_for(lambda _: desktop.pressed_keys == {"AltLeft"})
    page.click("#screen-disconnect")
    page.wait_for_function("() => document.querySelector('#screen-control').dataset.state === 'idle'")
    desktop.wait_for(lambda _: not desktop.pressed_keys)
    deadline = time.monotonic() + 5
    while manager.active_sessions and time.monotonic() < deadline:
        time.sleep(0.05)
    assert manager.active_sessions == 0
    assert not errors


def test_clipboard_flows_both_ways_and_dropped_files_reach_the_upload_job(screen_browser):
    page, desktop, _, received, errors = screen_browser
    connect(page)
    page.evaluate("text => navigator.clipboard.writeText(text)", "from the browser ✓")
    page.click("#screen-clipboard-send")
    desktop.wait_for(lambda events: ("clipboard", "from the browser ✓") in events)

    position, _ = aim(page, PRIMARY, (320, 180))
    page.mouse.click(*position)
    desktop.copy_remotely("copied on the remote machine")
    page.wait_for_function(
        "async () => (await navigator.clipboard.readText()) === 'copied on the remote machine'", polling=200
    )

    page.locator("#screen-stage").evaluate(
        """stage => {
          const transfer = new DataTransfer();
          transfer.items.add(new File(["hello from a drop"], "notes.txt", {type: "text/plain"}));
          for (const type of ["dragenter", "dragover", "drop"]) {
            stage.dispatchEvent(new DragEvent(type, {dataTransfer: transfer, bubbles: true, cancelable: true}));
          }
        }"""
    )
    browser_api.expect(page.locator("#screen-upload-folder")).to_have_value("C:\\Users\\tester\\Downloads")
    page.click("#screen-upload-start")
    browser_api.expect(page.locator("#screen-upload-list li .state").last).to_have_text(
        "Saved to C:\\Users\\tester\\Downloads\\notes.txt", timeout=15000
    )
    assert received == [(b"hello from a drop", "C:\\Users\\tester\\Downloads\\notes.txt")]
    assert not errors
