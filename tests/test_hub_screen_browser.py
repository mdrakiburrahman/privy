"""Screen Control in real Chromium against a hub and a synthetic listener desktop, without Relay credentials."""

from __future__ import annotations

import contextlib
import threading
import time
from pathlib import Path

import pytest
from hub_fakes import FakeListener, Hub
from screen_fakes import LEFT, PRIMARY, SyntheticDesktop, presses

from privy.hub.app import HubHTTPServer
from privy.screen import Monitor, ScreenManager, virtual_bounds
from privy.transfer import TransferResult

browser_api = pytest.importorskip("playwright.sync_api", reason="optional browser checks require playwright")
BOX = "dev/box1_windows"
PAGE = "http://127.0.0.1:7750/ui/screen?target=dev%2Fbox1_windows"
PRIMARY_RGB, LEFT_RGB = (160, 90, 40), (40, 70, 150)
# Larger than the page, so Fit shows them below 100% and zooming in needs sharper frames.
WIDE = Monitor(0, 0, 1600, 900, primary=True, name="SYNTHETIC1")
TALL = Monitor(-900, 60, 900, 1600, name="SYNTHETIC2")


@contextlib.contextmanager
def workspace(tmp_path, displays=None, viewport=(1500, 1100)):
    desktop = SyntheticDesktop(displays)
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
                viewport={"width": viewport[0], "height": viewport[1]},
                permissions=["clipboard-read", "clipboard-write"],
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


@pytest.fixture
def screen_browser(tmp_path):
    with workspace(tmp_path) as parts:
        yield parts


@pytest.fixture
def zoom_browser(tmp_path):
    with workspace(tmp_path, [WIDE, TALL], viewport=(1500, 950)) as parts:
        yield parts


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


def test_scroll_pad_sends_each_direction_to_the_clicked_window_and_stops_in_view_only(screen_browser):
    page, desktop, _, _, errors = screen_browser
    connect(page)
    position, landed = aim(page, PRIMARY, (320, 180))
    page.mouse.click(*position)
    desktop.wait_for(lambda events: presses(events))

    def wheels(events):
        return [(e[1], e[2], e[3]) for e in events if e[0] == "wheel"]

    for direction, expected in (
        ("down", (0, 240)),
        ("up", (0, -240)),
        ("left", (-240, 0)),
        ("right", (240, 0)),
    ):
        count = len(wheels(desktop.events))
        page.click(f"[data-scroll={direction}]")
        desktop.wait_for(lambda events, count=count: len(wheels(events)) > count)
        dx, dy, where = wheels(desktop.events)[count]
        assert (dx, dy) == expected
        assert abs(where[0] - landed[0]) <= 2 and abs(where[1] - landed[1]) <= 2

    page.check("#screen-view-only")
    page.wait_for_function("() => document.querySelector('[data-scroll=down]').disabled")
    count = len(desktop.events)
    page.locator("#screen-scroll-stick").dispatch_event("keydown", {"key": "ArrowDown"})
    time.sleep(0.5)
    assert desktop.events[count:] == []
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


def view_state(page) -> dict:
    return page.locator("#screen-viewport").evaluate(
        """viewport => ({
          left: viewport.scrollLeft, top: viewport.scrollTop,
          maxLeft: viewport.scrollWidth - viewport.clientWidth, maxTop: viewport.scrollHeight - viewport.clientHeight,
          width: viewport.clientWidth, arrows: [...document.querySelectorAll(".screen-pan")]
            .filter(button => !button.hidden).map(button => button.dataset.pan).sort()
        })"""
    )


def wait_view(page, condition: str) -> dict:
    page.wait_for_function(
        f"""() => {{
          const v = document.querySelector("#screen-viewport");
          const left = v.scrollLeft, top = v.scrollTop;
          const maxLeft = v.scrollWidth - v.clientWidth, maxTop = v.scrollHeight - v.clientHeight;
          return {condition};
        }}"""
    )
    page.wait_for_timeout(120)
    return view_state(page)


def zoom_to(page, label: str) -> None:
    page.click("#screen-zoom-level" if label == "100%" else "#screen-zoom-in")
    browser_api.expect(page.locator("#screen-zoom-level")).to_have_text(label)


def remote_point(page, rect, fx: float, fy: float) -> tuple[int, int]:
    """The remote pixel shown at a fraction of the visible view."""
    x, y = page.locator("#screen-canvas").evaluate(
        """(canvas, [fx, fy]) => {
          const box = canvas.getBoundingClientRect(), port = document.querySelector("#screen-viewport").getBoundingClientRect();
          return [Math.floor((port.left + fx * port.width - box.left) * canvas.width / box.width),
                  Math.floor((port.top + fy * port.height - box.top) * canvas.height / box.height)];
        }""",
        [fx, fy],
    )
    return rect.left + x, rect.top + y


def click_remote(page, desktop, rect, point) -> None:
    """Click the middle of one remote pixel through the zoomed, panned view and check exactly where it landed."""
    assert page.locator("#screen-canvas").evaluate("canvas => [canvas.width, canvas.height]") == [
        rect.width,
        rect.height,
    ]
    x, y, visible = page.locator("#screen-canvas").evaluate(
        """(canvas, [x, y]) => {
          const box = canvas.getBoundingClientRect(), port = document.querySelector("#screen-viewport").getBoundingClientRect();
          const px = box.left + (x + 0.5) * box.width / canvas.width, py = box.top + (y + 0.5) * box.height / canvas.height;
          return [px, py, px >= port.left && px < port.right && py >= port.top && py < port.bottom];
        }""",
        [point[0] - rect.left, point[1] - rect.top],
    )
    assert visible, point
    count = len(presses(desktop.events))
    page.mouse.click(x, y)
    events = desktop.wait_for(
        lambda events: len(presses(events)) > count and events[-1][:3] == ("button", "left", False)
    )
    assert presses(events)[-1] == ("left", point)


def test_zoom_streams_sharper_frames_and_clicks_stay_exact_after_arrow_and_minimap_pans(zoom_browser):
    page, desktop, _, _, errors = zoom_browser
    connect(page)
    assert state(page)["zoom"] == "fit"
    assert page.locator("#screen-canvas").evaluate("canvas => canvas.width") < WIDE.width
    assert page.locator("#screen-zoom-out").is_disabled() and page.locator("#screen-minimap").is_hidden()

    zoom_to(page, "100%")
    page.wait_for_function(
        "width => document.querySelector('#screen-canvas').width === width", arg=WIDE.width
    )
    browser_api.expect(page.locator("#screen-minimap")).to_be_visible()

    frame = page.locator("#screen-minimap-canvas").bounding_box()
    before = len(desktop.events)
    page.mouse.click(frame["x"] + 1, frame["y"] + 1)
    view = wait_view(page, "left === 0 && top === 0")
    assert view["arrows"] == ["down", "right"] and len(desktop.events) == before
    click_remote(page, desktop, WIDE, remote_point(page, WIDE, 0.01, 0.01))

    epoch = state(page)["epoch"]
    zoom_to(page, "150%")
    zoom_to(page, "200%")
    assert state(page)["epoch"] == epoch, "zooming past 100% must not ask for a new stream"
    start = view_state(page)
    before = len(desktop.events)
    page.click(".screen-pan[data-pan='right']")
    view = wait_view(page, f"Math.abs(left - {start['left'] + 0.45 * start['width']}) < 2")
    assert "left" in view["arrows"] and "right" in view["arrows"]
    box = page.locator(".screen-pan[data-pan='right']").bounding_box()
    page.mouse.move(box["x"] + box["width"] / 2, box["y"] + box["height"] / 2)
    page.mouse.down()
    view = wait_view(page, "left >= maxLeft - 0.5")
    page.mouse.up()
    assert "right" not in view["arrows"] and len(desktop.events) == before
    edge = remote_point(page, WIDE, 0.999, 0.5)
    assert edge[0] >= WIDE.width - 2
    click_remote(page, desktop, WIDE, edge)

    view_box = page.locator("#screen-minimap-view").bounding_box()
    before = len(desktop.events)
    page.mouse.move(view_box["x"] + view_box["width"] / 2, view_box["y"] + view_box["height"] / 2)
    page.mouse.down()
    page.mouse.move(view_box["x"] - 400, view_box["y"] + 400, steps=6)
    page.mouse.up()
    view = wait_view(page, "left === 0 && top >= maxTop - 0.5")
    assert view["arrows"] == ["right", "up"] and len(desktop.events) == before
    corner = remote_point(page, WIDE, 0.001, 0.999)
    assert corner[0] <= 1 and corner[1] >= WIDE.height - 2
    click_remote(page, desktop, WIDE, corner)
    assert not errors


def test_zoom_follows_display_switches_with_exact_clicks_on_negative_offsets_and_all_displays(zoom_browser):
    page, desktop, _, _, errors = zoom_browser
    connect(page)
    zoom_to(page, "100%")
    page.wait_for_function(
        "width => document.querySelector('#screen-canvas').width === width", arg=WIDE.width
    )

    select(page, "2")
    page.wait_for_function(
        "width => document.querySelector('#screen-canvas').width === width", arg=TALL.width
    )
    browser_api.expect(page.locator("#screen-zoom-level")).to_have_text("100%")
    frame = page.locator("#screen-minimap-canvas").bounding_box()
    page.mouse.click(frame["x"] + frame["width"] / 2, frame["y"] + frame["height"] - 1)
    wait_view(page, "top >= maxTop - 0.5")
    click_remote(page, desktop, TALL, remote_point(page, TALL, 0.5, 0.97))

    everything = virtual_bounds([WIDE, TALL])
    select(page, "0")
    page.wait_for_function(
        "width => document.querySelector('#screen-canvas').width === width", arg=everything.width
    )
    frame = page.locator("#screen-minimap-canvas").bounding_box()
    page.mouse.click(frame["x"] + 1, frame["y"] + frame["height"] / 2)
    wait_view(page, "left === 0")
    left_edge = remote_point(page, everything, 0.002, 0.5)
    assert left_edge[0] <= TALL.left + 3
    click_remote(page, desktop, everything, left_edge)
    page.mouse.click(frame["x"] + frame["width"] - 1, frame["y"] + 1)
    wait_view(page, "left >= maxLeft - 0.5 && top === 0")
    click_remote(page, desktop, everything, remote_point(page, everything, 0.99, 0.02))
    assert not errors


def test_full_screen_toolbar_stays_pinned_until_hover_to_hide_and_exits_from_the_bar_in_view_only(
    zoom_browser,
):
    page, desktop, _, _, errors = zoom_browser
    page.goto(PAGE + "&view_only=1")
    wait_frames(page, 1)
    for control in ("#screen-zoom-in", "#screen-zoom-level", "#screen-minimap-toggle", "#screen-fullscreen"):
        assert page.locator(control).is_enabled(), control
    assert (
        page.locator("[data-keys=win]").is_disabled() and page.locator("#screen-clipboard-send").is_disabled()
    )

    page.click("#screen-fullscreen")
    page.wait_for_function("() => document.fullscreenElement?.id === 'screen-panel'")
    bar = page.locator("#screen-bar")
    assert bar.bounding_box()["y"] == 0
    browser_api.expect(page.locator("#screen-fullscreen")).to_have_text("Exit full screen")
    browser_api.expect(page.locator("#screen-autohide")).to_have_text("Hover to hide")

    zoom_to(page, "100%")
    page.mouse.move(750, 475)
    page.keyboard.down("Control")
    page.mouse.wheel(0, -120)
    page.keyboard.up("Control")
    browser_api.expect(page.locator("#screen-zoom-level")).to_have_text("150%")
    page.wait_for_timeout(150)
    start = view_state(page)
    assert start["maxLeft"] > 300 and start["maxTop"] > 150
    page.mouse.move(700, 500)
    page.mouse.down()
    page.mouse.move(560, 430, steps=5)
    page.mouse.up()
    dragged = view_state(page)
    assert (round(dragged["left"] - start["left"]), round(dragged["top"] - start["top"])) == (140, 70)

    page.click("#screen-autohide")
    browser_api.expect(page.locator("#screen-autohide")).to_have_text("Pin toolbar")
    page.mouse.move(700, 600)
    page.wait_for_function("() => document.querySelector('#screen-bar').getBoundingClientRect().bottom <= 0")
    browser_api.expect(page.locator("#screen-bar-handle")).to_be_visible()
    page.mouse.move(900, 1)
    page.wait_for_function("() => document.querySelector('#screen-bar').getBoundingClientRect().top === 0")
    page.click("#screen-fullscreen")
    page.wait_for_function("() => !document.fullscreenElement")
    browser_api.expect(page.locator("#screen-fullscreen")).to_have_text("Full screen")
    assert page.locator("#screen-autohide").is_hidden()
    assert not [event for event in desktop.events if event[0] in ("button", "key", "wheel")]
    assert not errors
