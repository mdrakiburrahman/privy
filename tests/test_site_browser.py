"""The static Screen Control site in Chromium and WebKit, against a simulated Azure Relay.

Playwright routes the page's Relay WebSocket to an in-process listener (a real ScreenManager over a
synthetic desktop), so the site's SAS signing, its Relay transport, and the listener's protocol code
all run without Relay credentials.
"""

from __future__ import annotations

import asyncio
import base64
import collections
import contextlib
import functools
import hashlib
import hmac
import http.server
import json
import threading
import time
import urllib.parse
from types import SimpleNamespace
from unittest import mock

import pytest
from screen_fakes import RecordingBanner, SyntheticDesktop, presses

from privy import _relay
from privy._wschannel import ChannelClosed
from privy.hub.screen_site import build_site
from privy.protocol import ExecRequest
from privy.screen import DisplayInterrupted, Monitor, ScreenManager

async_api = pytest.importorskip("playwright.async_api", reason="optional browser checks require playwright")

NAMESPACE = "privy-test.servicebus.windows.net"
ENTITY = "desk_windows"
KEY = base64.b64encode(bytes(range(32))).decode()
CONNECTION = f"Endpoint=sb://{NAMESPACE}/;SharedAccessKeyName=all;SharedAccessKey={KEY};EntityPath={ENTITY}"
COMMIT = "0123456789abcdef0123456789abcdef01234567"
WIDE = Monitor(0, 0, 1600, 900, primary=True, name="SYNTHETIC1")
TALL = Monitor(-900, 60, 900, 1600, name="SYNTHETIC2")


class QuietSite(http.server.SimpleHTTPRequestHandler):
    extensions_map = {
        **http.server.SimpleHTTPRequestHandler.extensions_map,
        ".js": "text/javascript",
        ".webmanifest": "application/manifest+json",
    }

    def log_message(self, *args) -> None:
        pass


@pytest.fixture(scope="module")
def site(tmp_path_factory):
    root = tmp_path_factory.mktemp("site")
    build_site(root, COMMIT)
    server = http.server.ThreadingHTTPServer(
        ("127.0.0.1", 0), functools.partial(QuietSite, directory=str(root))
    )
    thread = threading.Thread(target=server.serve_forever, daemon=True)
    thread.start()
    yield f"http://127.0.0.1:{server.server_address[1]}/"
    server.shutdown()
    server.server_close()


class RouteChannel:
    """The listener's end of one page WebSocket, routed by Playwright instead of Azure Relay."""

    def __init__(self, route, loop) -> None:
        self.route, self.loop = route, loop
        self._cond = threading.Condition()
        self._inbox: collections.deque = collections.deque()
        self._reason: str | None = None
        self.received: list[str | bytes] = []

    @property
    def closed(self) -> bool:
        with self._cond:
            return self._reason is not None

    @property
    def closed_reason(self) -> str | None:
        with self._cond:
            return self._reason

    def deliver(self, message: str | bytes) -> None:
        with self._cond:
            if self._reason is None:
                self._inbox.append(message)
                self.received.append(message)
                self._cond.notify_all()

    def finish(self, reason: str) -> None:
        with self._cond:
            if self._reason is None:
                self._reason = reason
            self._cond.notify_all()

    def send(self, message: str | bytes) -> None:
        if self.closed:
            raise ChannelClosed(self.closed_reason or "closed")

        def forward() -> None:
            with contextlib.suppress(Exception):
                self.route.send(message)

        try:
            self.loop.call_soon_threadsafe(forward)
        except RuntimeError:
            self.finish("browser closed")
            raise ChannelClosed("browser closed") from None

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
        if not self.closed:
            with contextlib.suppress(RuntimeError):
                self.loop.call_soon_threadsafe(
                    lambda: asyncio.ensure_future(self.route.close(code=1000, reason=reason))
                )
        self.finish(reason)

    def pending_send_bytes(self) -> int:
        return 0

    def hello(self) -> dict:
        return json.loads(self.received[0])


class FakeRelay:
    """Accepts the page's sender connections the way Azure Relay does and hands each to the listener."""

    def __init__(self, manager: ScreenManager) -> None:
        self.manager = manager
        self.urls: list[str] = []
        self.channels: list[RouteChannel] = []
        self.failures: list[str] = []

    async def handle(self, route) -> None:
        self.urls.append(route.url)
        channel = RouteChannel(route, asyncio.get_running_loop())
        self.channels.append(channel)
        route.on_message(channel.deliver)
        route.on_close(lambda code, reason: channel.finish("closed by peer"))
        if self.failures:
            fault = self.failures.pop(0)
            if fault == "no_ready":
                return
            if fault == "no_picture":
                send = channel.send
                channel.send = lambda message: send(message) if isinstance(message, str) else None
            else:
                route.send(json.dumps({"type": "error", "code": fault, "message": fault}))
                return
        channel.worker = threading.Thread(target=self.manager.serve, args=(channel,), daemon=True)
        channel.worker.start()

    async def drop(self) -> None:
        """The network goes away: the socket closes without the listener saying goodbye."""
        channel = self.channels[-1]
        channel.finish("network lost")
        await channel.route.close(code=4001, reason="network lost")


@contextlib.asynccontextmanager
async def workspace(engine: str, *, device: str | None = None, displays=None, init_script: str | None = None):
    desktop = SyntheticDesktop(displays or [WIDE, TALL])
    banners: list[RecordingBanner] = []

    def banner(stop):
        banners.append(RecordingBanner(stop))
        return banners[-1]

    manager = ScreenManager(backend_factory=lambda: desktop, banner_factory=banner)
    relay = FakeRelay(manager)
    async with async_api.async_playwright() as playwright:
        browser = await getattr(playwright, engine).launch()
        options = dict(playwright.devices[device]) if device else {"viewport": {"width": 1400, "height": 950}}
        context = await browser.new_context(**options)
        if init_script:
            await context.add_init_script(init_script)
        page = await context.new_page()
        errors: list[str] = []
        page.on("pageerror", lambda error: errors.append(str(error)))

        def console(message) -> None:
            # WebKit's own <select> rendering trips style-src-attr; nothing on the page uses inline styles.
            if message.type == "error" and not (engine == "webkit" and "Refused to apply" in message.text):
                errors.append(message.text)

        page.on("console", console)
        await page.route_web_socket(lambda url: url.startswith(f"wss://{NAMESPACE}/"), relay.handle)
        try:
            yield SimpleNamespace(
                page=page, context=context, desktop=desktop, relay=relay, banners=banners, errors=errors
            )
        finally:
            await browser.close()
            manager.close()


async def dataset(page) -> dict[str, str]:
    return await page.locator("#screen-control").evaluate("root => ({...root.dataset})")


async def wait_frames(page, count: int) -> None:
    await page.wait_for_function(
        "count => Number(document.querySelector('#screen-control').dataset.frames || 0) >= count", arg=count
    )


async def connect(page, site: str, connection: str = CONNECTION, *, via: str = "click") -> None:
    await page.goto(site)
    await page.fill("#screen-connection", connection)
    if via == "enter":
        await page.press("#screen-connection", "Enter")
    else:
        await getattr(page, via)("#screen-connect")
    await wait_frames(page, 1)


async def events_until(desktop: SyntheticDesktop, predicate) -> list[tuple]:
    return await asyncio.to_thread(desktop.wait_for, predicate)


async def settled(desktop: SyntheticDesktop) -> int:
    """How many events the desktop has, once input still in flight has arrived."""
    count = -1
    while count != len(desktop.events):
        count = len(desktop.events)
        await asyncio.sleep(0.4)
    return count


async def received(channel: RouteChannel, message: dict) -> None:
    text = json.dumps(message, separators=(",", ":"))
    deadline = time.monotonic() + 5
    while text not in channel.received:
        assert time.monotonic() < deadline, f"the listener never received {text}"
        await asyncio.sleep(0.02)


def signed_with_key(token: str) -> dict[str, str]:
    """The token's claims, after checking its signature against the test key the way Azure Relay does."""
    claims = dict(part.split("=", 1) for part in token.removeprefix("SharedAccessSignature ").split("&"))
    digest = hmac.new(KEY.encode(), f"{claims['sr']}\n{claims['se']}".encode(), hashlib.sha256).digest()
    assert urllib.parse.unquote(claims["sig"]) == base64.b64encode(digest).decode()
    return claims


async def canvas_point(page, rect: Monitor, x: int, y: int) -> tuple[float, float]:
    """Where on the page the remote pixel (x, y) of ``rect`` is drawn."""
    return tuple(
        await page.locator("#screen-canvas").evaluate(
            """(canvas, [x, y, left, top, width, height]) => {
              const box = canvas.getBoundingClientRect();
              const sx = Math.floor((x - left) * canvas.width / width), sy = Math.floor((y - top) * canvas.height / height);
              return [box.left + (sx + 0.5) * box.width / canvas.width, box.top + (sy + 0.5) * box.height / canvas.height];
            }""",
            [x, y, rect.left, rect.top, rect.width, rect.height],
        )
    )


def near(point: tuple[int, int], expected: tuple[int, int], slack: int = 3) -> bool:
    return abs(point[0] - expected[0]) <= slack and abs(point[1] - expected[1]) <= slack


def run(scenario) -> None:
    asyncio.run(scenario)


def test_connection_string_is_readable_validated_and_saved_only_when_asked(site):
    async def scenario():
        async with workspace("chromium") as w:
            page = w.page
            await page.goto(site)
            field = page.locator("#screen-connection")
            assert await field.get_attribute("type") == "text"
            assert not await field.get_attribute("name")
            assert await page.locator("#screen-connect").is_disabled()
            namespace_only = f"Endpoint=sb://{NAMESPACE}/;SharedAccessKeyName=all;SharedAccessKey={KEY}"
            for text, problem in (
                ("SharedAccessSignature sr=x&sig=y&se=1&skn=all", "That is a SAS token"),
                (namespace_only, "EntityPath is missing"),
                (CONNECTION.replace(f"sb://{NAMESPACE}/", "https://example.com/"), "Endpoint must look like"),
                (CONNECTION.replace(KEY, "not a key!"), "SharedAccessKey must be the policy's base64 key"),
                (CONNECTION + ";Password=x", "holds only Endpoint"),
                (CONNECTION + ";EntityPath=other", "EntityPath appears twice"),
                (CONNECTION.replace(ENTITY, "../desk"), "EntityPath must be a Hybrid Connection name"),
            ):
                await field.fill(text)
                await page.click("#screen-connect")
                await async_api.expect(page.locator("#screen-connection-error")).to_contain_text(problem)
                assert await field.get_attribute("aria-invalid") == "true"
            assert w.relay.urls == []

            await field.fill(f'  "{CONNECTION}"\n')
            await page.click("#screen-connect")
            await wait_frames(page, 1)
            assert await field.input_value() == CONNECTION
            assert await page.locator("#screen-connection-error").is_hidden()
            assert await page.evaluate("() => localStorage.length") == 0
            await page.click("#screen-disconnect")

            await page.evaluate("value => localStorage.setItem('privy.screen.connection',value)", CONNECTION)
            await page.reload()
            assert await field.input_value() == CONNECTION
            other = CONNECTION.replace(ENTITY, "other")
            await field.fill(other)
            await page.click("#screen-save")
            await page.reload()
            assert await field.input_value() == other
            saved = page.locator("#screen-saved")
            assert ENTITY in await saved.inner_text() and NAMESPACE in await saved.inner_text()
            assert KEY not in await saved.inner_text()
            await saved.select_option("1")
            await page.reload()
            assert await field.input_value() == CONNECTION
            await page.click("#screen-connect")
            await page.wait_for_function(
                "() => document.querySelector('#screen-control').dataset.state === 'live'"
            )
            for control in ("screen-saved", "screen-save", "screen-delete", "screen-connection"):
                assert await page.is_disabled("#" + control)
            await page.click("#screen-disconnect")
            await page.click("#screen-delete")
            await page.reload()
            assert await field.input_value() == "" and ENTITY not in await saved.inner_text()
            await saved.select_option("0")
            assert await field.input_value() == other
            await page.click("#screen-delete")
            assert await page.evaluate("() => localStorage.length") == 0
            assert not w.errors

    run(scenario())


def test_sas_token_matches_python_and_each_connection_signs_a_short_lived_one(site):
    async def scenario():
        async with workspace("chromium") as w:
            page = w.page
            await page.goto(site)
            expiry = 1_900_000_000
            signed = await page.evaluate(
                "([ns, path, name, key, expiry]) => PrivyScreenRelay.signSas(ns, path, name, key, expiry)",
                [NAMESPACE, ENTITY, "all", KEY, expiry],
            )
            with mock.patch.object(_relay.time, "time", return_value=expiry - 600):
                assert signed == _relay.create_sas_token(NAMESPACE, ENTITY, "all", KEY, 600)

            await connect(page, site)
            url = urllib.parse.urlsplit(w.relay.urls[0])
            query = urllib.parse.parse_qs(url.query)
            assert (url.netloc, url.path) == (NAMESPACE, f"/$hc/{ENTITY}")
            assert query["sb-hc-action"] == ["connect"] and "sb-hc-id" not in query
            claims = signed_with_key(query["sb-hc-token"][0])
            assert urllib.parse.unquote(claims["sr"]) == f"http://{NAMESPACE}/{ENTITY}"
            assert 0 < int(claims["se"]) - time.time() <= 600
            assert w.relay.channels[0].hello()["viewer"]["user"] == "web"
            assert not w.errors

    run(scenario())


def test_desktop_session_renders_switches_displays_types_and_keeps_view_only_and_full_screen(site):
    async def scenario():
        async with workspace("chromium") as w:
            page, desktop = w.page, w.desktop
            await page.add_init_script(
                "window.__csp = []; document.addEventListener('securitypolicyviolation', e => window.__csp.push(e.violatedDirective));"
            )
            await connect(page, site)
            assert (
                w.banners[0].texts[-1].startswith("web@")
                and "controlling this screen" in w.banners[0].texts[-1]
            )
            await page.wait_for_function(
                "() => Number(document.querySelector('#screen-control').dataset.rttMs) >= 0"
            )

            x, y = await canvas_point(page, WIDE, 800, 450)
            await page.mouse.click(x, y)
            button, point = presses(await events_until(desktop, lambda events: presses(events)))[-1]
            assert button == "left" and near(point, (800, 450), 2)

            await page.keyboard.type("hi")
            events = await events_until(desktop, lambda events: ("key", "KeyI", False) in events)
            assert [e for e in events if e[0] == "key"][-4:] == [
                ("key", "KeyH", True),
                ("key", "KeyH", False),
                ("key", "KeyI", True),
                ("key", "KeyI", False),
            ]

            before = (await dataset(page))["epoch"]
            await page.select_option("#screen-display", "2")
            await page.wait_for_function(
                "epoch => document.querySelector('#screen-control').dataset.epoch !== epoch", arg=before
            )
            await page.wait_for_function(
                "() => document.querySelector('#screen-control').dataset.display === '2'"
            )
            x, y = await canvas_point(page, TALL, -450, 860)
            count = len(presses(desktop.events))
            await page.mouse.click(x, y)
            events = await events_until(desktop, lambda events: len(presses(events)) > count)
            assert near(presses(events)[-1][1], (-450, 860), 2)

            await page.click("#screen-fullscreen")
            await page.wait_for_function("() => document.fullscreenElement?.id === 'screen-panel'")
            assert (await page.locator("#screen-bar").bounding_box())["y"] == 0
            await page.click("#screen-fullscreen")
            await page.wait_for_function("() => !document.fullscreenElement")

            await page.check("#screen-view-only")
            await page.wait_for_function(
                "() => document.querySelector('#screen-state').textContent === 'View only'"
            )
            await received(w.relay.channels[-1], {"type": "settings", "view_only": True})
            count = len(presses(desktop.events))
            await page.mouse.click(x, y)
            await page.keyboard.type("no")
            await page.wait_for_timeout(500)
            assert len(presses(desktop.events)) == count and ("key", "KeyN", True) not in desktop.events
            assert await page.evaluate("() => window.__csp") == [] and not w.errors

    run(scenario())


@pytest.mark.parametrize(("engine", "device"), [("chromium", "Pixel 7"), ("webkit", "iPhone 15")])
def test_phone_retries_missing_ready_and_missing_picture_without_sending_blind_input(site, engine, device):
    async def scenario():
        async with workspace(engine, device=device) as w:
            page, relay = w.page, w.relay
            await page.clock.install()
            relay.failures = ["no_ready", "no_picture"]
            await page.goto(site)
            await page.fill("#screen-connection", CONNECTION)
            await page.press("#screen-connection", "Enter")
            status = page.locator("#screen-state")
            await async_api.expect(status).to_contain_text("Waiting for listener")
            await page.clock.fast_forward(35_100)
            await async_api.expect(status).to_contain_text("Waiting for picture")
            await async_api.expect(page.locator("#screen-soft-keyboard")).to_be_disabled()
            await touches_on_screen(page, [[(180, 320)]])
            await page.clock.fast_forward(25_100)
            await wait_frames(page, 1)
            assert len(relay.channels) == 3
            assert len({channel.hello()["session"] for channel in relay.channels}) == 1
            assert relay.manager.active_sessions == 1
            assert not presses(w.desktop.events)
            await async_api.expect(page.locator("#screen-soft-keyboard")).to_be_enabled()
            assert not w.errors

    run(scenario())


def test_startup_retries_stop_on_disconnect_or_refusal(site):
    async def scenario():
        async with workspace("chromium") as w:
            page, relay = w.page, w.relay
            await page.goto(site)
            await page.fill("#screen-connection", CONNECTION)
            for reason in ("capacity", "unavailable", "stopped_locally", "unauthorized"):
                relay.failures = [reason]
                await page.click("#screen-connect")
                await async_api.expect(page.locator("#screen-message")).to_have_text(reason)
            assert len(relay.channels) == 4
            relay.failures = ["startup_timeout"] * 4
            await page.click("#screen-connect")
            await async_api.expect(page.locator("#screen-state")).to_have_text("Reconnecting…")
            await page.click("#screen-disconnect")
            count = len(relay.channels)
            await page.wait_for_timeout(1100)
            assert len(relay.channels) == count
            relay.failures = ["no_ready"]
            await page.click("#screen-connect")
            await async_api.expect(page.locator("#screen-state")).to_contain_text("Waiting for listener")
            await page.click("#screen-disconnect")
            await page.wait_for_timeout(800)
            assert len(relay.channels) == count + 1 and (await dataset(page))["state"] == "idle"
            assert not w.errors

    run(scenario())


def test_secure_desktop_waits_on_one_stream_until_a_fresh_frame(site):
    async def scenario():
        async with workspace("chromium") as w:
            page = w.page
            await page.clock.install()
            w.desktop.available = False
            await page.goto(site)
            await page.fill("#screen-connection", CONNECTION)
            await page.click("#screen-connect")
            await async_api.expect(page.locator("#screen-locked")).to_be_visible()
            for _ in range(4):
                await page.clock.fast_forward(15000)
                await asyncio.sleep(0.15)
            assert len(w.relay.channels) == 1 and not w.desktop.captures
            assert await page.is_disabled("#screen-soft-keyboard")
            w.desktop.available = True
            await wait_frames(page, 1)
            assert await page.is_hidden("#screen-locked") and len(w.relay.channels) == 1
            assert await page.is_enabled("#screen-soft-keyboard")
            assert not w.errors

    run(scenario())


def test_one_connect_survives_prolonged_picture_loss_and_restores_control(site):
    async def scenario():
        async with workspace("chromium") as w:
            page, relay = w.page, w.relay
            await page.clock.install()
            await page.goto(site)
            relay.failures = ["no_picture"] * 8
            await page.fill("#screen-connection", CONNECTION)
            await page.click("#screen-connect")
            status = page.locator("#screen-state")
            for _ in range(8):
                await async_api.expect(status).to_have_text("Waiting for picture…")
                assert await page.is_disabled("#screen-soft-keyboard")
                await page.clock.fast_forward(6100)
                await received(relay.channels[-1], {"type": "refresh"})
                await page.clock.fast_forward(19000)
                await async_api.expect(status).to_have_text("Reconnecting…")
                # The browser clock jumps, but the real listener thread still has to release the viewer ID.
                worker = relay.channels[-1].worker
                await asyncio.to_thread(worker.join, 5)
                assert not worker.is_alive()
                await page.clock.fast_forward(8100)
            await wait_frames(page, 1)
            assert len(relay.channels) == 9 and relay.manager.active_sessions == 1
            assert len({channel.hello()["session"] for channel in relay.channels}) == 1
            assert all(channel.closed for channel in relay.channels[:-1])
            assert not presses(w.desktop.events)
            await page.mouse.click(*await canvas_point(page, WIDE, 800, 300))
            await events_until(w.desktop, lambda events: ("left", (800, 300)) in presses(events))
            await page.click("#screen-disconnect")
            await page.clock.fast_forward(60000)
            assert len(relay.channels) == 9

    run(scenario())


@pytest.mark.parametrize("legacy", [False, True])
def test_display_interruption_keeps_one_stream_until_control_recovers(site, legacy, monkeypatch):
    monkeypatch.setattr("privy.screen.DESKTOP_POLL_S", 0.1)

    async def scenario():
        async with workspace("chromium") as w:
            page, desktop, relay = w.page, w.desktop, w.relay
            await page.clock.install()
            await connect(page, site)
            channel = relay.channels[0]
            capture = desktop.capture
            interrupted = threading.Event()

            def grab(rect):
                if interrupted.is_set():
                    raise DisplayInterrupted("display surface suspended")
                return capture(rect)

            monkeypatch.setattr(desktop, "capture", grab)
            interrupted.set()
            notice = page.locator("#screen-locked")
            await async_api.expect(notice).to_contain_text("Waiting for Windows")
            frames = int((await dataset(page))["frames"])
            for _ in range(8):
                if legacy:
                    for state in ("available", "unavailable"):
                        channel.send(json.dumps({"type": "state", "desktop": state}))
                await asyncio.sleep(0.1)
                await page.clock.fast_forward(10000)
            assert len(relay.channels) == 1 and not channel.closed
            assert int((await dataset(page))["frames"]) == frames
            assert await page.is_disabled("#screen-soft-keyboard")
            assert await page.locator("#screen-canvas").evaluate(
                "c => c.getContext('2d').getImageData(0,0,c.width,c.height).data.every((v,i) => i%4===3 || !v)"
            )
            assert not presses(desktop.events)
            interrupted.clear()
            await wait_frames(page, frames + 1)
            await async_api.expect(notice).to_be_hidden()
            await page.mouse.click(*await canvas_point(page, WIDE, 800, 300))
            await events_until(desktop, lambda events: ("left", (800, 300)) in presses(events))
            assert len(relay.channels) == 1 and not w.errors

    run(scenario())


def test_a_dropped_connection_reconnects_with_the_same_view_and_a_stop_at_the_machine_does_not(site):
    async def scenario():
        async with workspace("chromium") as w:
            page, desktop, relay = w.page, w.desktop, w.relay
            await connect(page, site)
            await page.click("#screen-zoom-level")
            await page.wait_for_function("() => document.querySelector('#screen-canvas').width === 1600")
            zoom = (await dataset(page))["zoom"]

            desktop.available = False
            notice = page.locator("#screen-locked")
            await async_api.expect(notice).to_be_visible()
            await async_api.expect(page.locator("#screen-soft-keyboard")).to_be_disabled()
            desktop.available = True
            await relay.drop()
            await page.wait_for_function(
                "() => document.querySelector('#screen-control').dataset.state === 'reconnecting'"
            )
            await page.wait_for_function(
                "() => document.querySelector('#screen-control').dataset.state === 'live'"
            )
            assert len(relay.urls) == 2
            hello = relay.channels[1].hello()
            assert hello["session"] == relay.channels[0].hello()["session"]
            assert (hello["display"], hello["max_width"], hello["max_height"]) == (1, 1600, 900)
            assert (await dataset(page))["zoom"] == zoom
            frames = int((await dataset(page))["frames"])
            await wait_frames(page, frames + 1)
            await async_api.expect(notice).to_be_hidden()
            await async_api.expect(page.locator("#screen-soft-keyboard")).to_be_enabled()
            x, y = await canvas_point(page, WIDE, 1200, 300)
            count = len(presses(desktop.events))
            await page.mouse.click(x, y)
            events = await events_until(desktop, lambda events: len(presses(events)) > count)
            assert presses(events)[-1] == ("left", (1200, 300))

            w.banners[0].on_stop()
            await async_api.expect(page.locator("#screen-message")).to_contain_text("stopped the session")
            await page.wait_for_timeout(1500)
            assert len(relay.urls) == 2 and (await dataset(page))["state"] == "ended"
            assert not w.errors

    run(scenario())


@pytest.mark.parametrize("engine", ["chromium", "webkit"])
def test_resolution_targets_one_live_display_and_tracks_windows_geometry(site, engine):
    async def scenario():
        monitor = Monitor(0, 0, 1024, 768, primary=True, name=r"\\.\DISPLAY12")
        async with workspace(engine, displays=[monitor, TALL]) as w:
            page = w.page
            sent = []

            async def relay_http(route):
                sent.append(ExecRequest.from_json(route.request.post_data))
                await route.fulfill(status=200, body="")

            await page.route(f"https://{NAMESPACE}/**", relay_http)
            await connect(page, site)
            button = page.locator("#screen-resolution")
            await async_api.expect(button).to_be_enabled()
            await page.check("#screen-view-only")
            await async_api.expect(button).to_be_disabled()
            await page.uncheck("#screen-view-only")
            for index in ("0", "2"):
                await page.select_option("#screen-display", index)
                await async_api.expect(page.locator("#screen-control")).to_have_attribute(
                    "data-display", index
                )
                await async_api.expect(button).to_be_disabled()
            assert not sent
            await page.select_option("#screen-display", "1")
            async with page.expect_request(f"https://{NAMESPACE}/**"):
                await button.click()
            await async_api.expect(button).to_be_enabled()
            (request,) = sent
            assert (request.kind, request.mode, request.action) == ("powershell", "subprocess", "exec")
            assert request.code.endswith("} 12 1024 768 1400 950")
            w.desktop.displays = [Monitor(0, 0, 1280, 720, True, monitor.name), TALL]
            await async_api.expect(page.locator("#screen-geometry")).to_contain_text("1280×720")
            w.desktop.available = False
            await async_api.expect(button).to_be_disabled()
            assert len(sent) == 1
            assert not w.errors

    run(scenario())


async def touch(cdp, kind: str, *points: tuple[float, float]) -> None:
    await cdp.send(
        "Input.dispatchTouchEvent",
        {"type": kind, "touchPoints": [{"x": x, "y": y, "id": index} for index, (x, y) in enumerate(points)]},
    )


async def stroke(cdp, start: tuple[float, float], delta: tuple[float, float], steps: int = 10) -> None:
    """A slow one-finger drag: no pointer acceleration applies."""
    await touch(cdp, "touchStart", start)
    for step in range(1, steps + 1):
        await asyncio.sleep(0.04)
        await touch(
            cdp, "touchMove", (start[0] + delta[0] * step / steps, start[1] + delta[1] * step / steps)
        )
    await touch(cdp, "touchEnd")


def test_phone_touchpad_direct_touch_pinch_and_keyboard_on_a_pixel(site):
    async def scenario():
        async with workspace("chromium", device="Pixel 7") as w:
            page, desktop = w.page, w.desktop
            await connect(page, site, via="tap")
            cdp = await w.context.new_cdp_session(page)
            box = await page.locator("#screen-canvas").bounding_box()
            middle = (box["x"] + box["width"] / 2, box["y"] + box["height"] / 2)
            await async_api.expect(page.locator("#screen-touch-mode")).to_have_text("Touchpad")
            await page.wait_for_function(
                "() => document.querySelector('#screen-cursor') && !document.querySelector('#screen-cursor').hidden"
            )

            await touch(cdp, "touchStart", middle)
            await touch(cdp, "touchEnd")
            events = await events_until(desktop, lambda events: presses(events))
            assert near(presses(events)[-1][1], (100, 100))

            # A stroke moves the pointer as far, on the picture, as the finger moved; a tap clicks there.
            await asyncio.sleep(0.45)
            await stroke(cdp, middle, (60, 30))
            await asyncio.sleep(0.45)
            await touch(cdp, "touchStart", middle)
            await touch(cdp, "touchEnd")
            events = await events_until(desktop, lambda events: len(presses(events)) >= 2)
            moved = (
                100 + round(60 * WIDE.width / box["width"]),
                100 + round(30 * WIDE.height / box["height"]),
            )
            assert near(presses(events)[-1][1], moved, 4)

            # Tap, then touch again and drag: the left button is held for the drag.
            await stroke(cdp, middle, (-30, 0))
            events = await events_until(
                desktop,
                lambda events: len(presses(events)) >= 3 and events[-1][:3] == ("button", "left", False),
            )
            dragged = (moved[0] - round(30 * WIDE.width / box["width"]), moved[1])
            assert near(presses(events)[-1][1], moved, 4) and near(events[-1][3], dragged, 4)

            await asyncio.sleep(0.45)
            await touch(cdp, "touchStart", middle, (middle[0] + 40, middle[1]))
            await touch(cdp, "touchMove", (middle[0], middle[1] + 12), (middle[0] + 40, middle[1] + 12))
            await touch(cdp, "touchEnd")
            events = await events_until(
                desktop, lambda events: any(e[:3] == ("button", "right", True) for e in events)
            )
            right = [e for e in events if e[:3] == ("button", "right", True)][-1]
            assert near(right[3], dragged, 4)

            before = await settled(desktop)
            await touch(cdp, "touchStart", middle)
            await asyncio.sleep(0.7)
            await touch(cdp, "touchEnd")
            await settled(desktop)
            buttons = [e for e in desktop.events[before:] if e[0] == "button"]
            assert [(e[1], e[2]) for e in buttons] == [("right", True), ("right", False)]
            assert near(buttons[0][3], dragged, 4)

            before = len(desktop.events)
            await touch(cdp, "touchStart", middle)
            await touch(cdp, "touchCancel")
            await touch(cdp, "touchStart", middle)
            await touch(cdp, "touchMove", (middle[0] + 30, middle[1]))
            await asyncio.sleep(0.7)
            await touch(cdp, "touchEnd")
            assert not any(e[0] == "button" for e in desktop.events[before:])

            fingers = [middle, (middle[0] + 40, middle[1])]
            await touch(cdp, "touchStart", *fingers)
            for step in range(1, 7):
                await touch(cdp, "touchMove", *[(fx, fy - 12 * step) for fx, fy in fingers])
            await touch(cdp, "touchEnd")
            events = await events_until(desktop, lambda events: any(e[0] == "wheel" for e in events))
            assert all(e[2] > 0 for e in events if e[0] == "wheel")

            before = await settled(desktop)
            await touch(cdp, "touchStart", (middle[0] - 30, middle[1]), (middle[0] + 30, middle[1]))
            for step in range(1, 9):
                await touch(
                    cdp,
                    "touchMove",
                    (middle[0] - 30 - 15 * step, middle[1]),
                    (middle[0] + 30 + 15 * step, middle[1]),
                )
            await touch(cdp, "touchEnd")
            await page.wait_for_function(
                "() => document.querySelector('#screen-control').dataset.zoom !== 'fit'"
            )
            assert [e for e in desktop.events[before:] if e[0] in ("button", "wheel", "key")] == []

            await page.tap("#screen-zoom-level")
            await page.wait_for_function(
                "() => document.querySelector('#screen-control').dataset.zoom === 'fit'"
            )
            await page.tap("#screen-touch-mode")
            await async_api.expect(page.locator("#screen-touch-mode")).to_have_text("Direct touch")
            x, y = await canvas_point(page, WIDE, 1300, 200)
            count = len(presses(desktop.events))
            await touch(cdp, "touchStart", (x, y))
            await touch(cdp, "touchEnd")
            events = await events_until(desktop, lambda events: len(presses(events)) > count)
            assert near(presses(events)[-1][1], (1300, 200), 3)
            await touch(cdp, "touchStart", (x, y))
            await asyncio.sleep(0.8)
            await touch(cdp, "touchEnd")
            await events_until(
                desktop, lambda events: sum(e[:3] == ("button", "right", True) for e in events) >= 3
            )

            # Leaving full screen puts the page back where it was, with the remote screen in view.
            await page.locator("#screen-fullscreen").scroll_into_view_if_needed()
            scrolled = await page.evaluate("() => scrollY")
            assert scrolled > 0
            await page.tap("#screen-fullscreen")
            await page.wait_for_function("() => !!document.fullscreenElement")
            await page.tap("#screen-fullscreen")
            await page.wait_for_function("() => !document.fullscreenElement")
            await page.wait_for_function("top => scrollY === top", arg=scrolled, timeout=5000)

            await page.tap("#screen-soft-keyboard")
            await async_api.expect(page.locator("#screen-soft-keys")).to_be_visible()
            assert await page.evaluate("() => document.activeElement.id") == "screen-keyboard"
            await page.keyboard.insert_text("hey")
            await events_until(desktop, lambda events: ("text", "hey") in events)
            await page.tap("[data-mod=ControlLeft]")
            await async_api.expect(page.locator("[data-mod=ControlLeft]")).to_have_attribute(
                "aria-pressed", "true"
            )
            await page.keyboard.insert_text("c")
            events = await events_until(desktop, lambda events: ("key", "KeyC", False) in events)
            tail = [e for e in events if e[0] == "key"][-4:]
            assert tail == [
                ("key", "ControlLeft", True),
                ("key", "KeyC", True),
                ("key", "KeyC", False),
                ("key", "ControlLeft", False),
            ]
            await async_api.expect(page.locator("[data-mod=ControlLeft]")).to_have_attribute(
                "aria-pressed", "false"
            )
            await page.tap("[data-key=Escape]")
            await events_until(desktop, lambda events: ("key", "Escape", False) in events)
            assert not desktop.pressed_keys and not desktop.pressed_buttons
            assert not w.errors

    run(scenario())


# iPhone Safari has no element full screen; Playwright's WebKit does, so the test takes it away.
NO_ELEMENT_FULLSCREEN = "Object.defineProperty(Document.prototype, 'fullscreenEnabled', {get: () => false});"


async def touches_on_screen(page, strokes: list[list[tuple[float, float]]]) -> None:
    """Touch pointers on the remote screen, as WebKit on iOS reports them: one stroke per finger,
    all fingers down at their first point, moving in step, and lifting at their last."""
    await page.evaluate(
        """strokes => {
          const viewport = document.querySelector("#screen-viewport");
          const fire = (type, index, [x, y]) => viewport.dispatchEvent(new PointerEvent(type, {
            pointerId: 11 + index, pointerType: "touch", isPrimary: index === 0, clientX: x, clientY: y,
            bubbles: true, cancelable: true}));
          strokes.forEach((points, index) => fire("pointerdown", index, points[0]));
          for (let step = 1; step < strokes[0].length; step += 1) {
            strokes.forEach((points, index) => fire("pointermove", index, points[step]));
          }
          strokes.forEach((points, index) => fire("pointerup", index, points.at(-1)));
        }""",
        strokes,
    )


async def pinch(page, center: tuple[float, float], spread: float) -> None:
    cx, cy = center
    steps = [step / 8 for step in range(9)]
    await touches_on_screen(
        page,
        [[(cx - 30 - spread * s, cy) for s in steps], [(cx + 30 + spread * s, cy) for s in steps]],
    )


@pytest.mark.parametrize(("engine", "device"), [("chromium", "Pixel 7"), ("webkit", "iPhone 15")])
def test_phone_pointer_buttons_stay_visible_and_click_without_stealing_focus(site, engine, device):
    async def scenario():
        async with workspace(engine, device=device, displays=[WIDE]) as w:
            page, desktop = w.page, w.desktop
            await page.set_viewport_size({"width": 320, "height": 720})
            await connect(page, site, via="enter")
            right = page.get_by_role("button", name="Right-click", exact=True)
            double = page.get_by_role("button", name="Double-click", exact=True)
            for button in (right, double):
                await async_api.expect(button).to_be_enabled()
                box = await button.bounding_box()
                assert 0 <= box["x"] < box["x"] + box["width"] <= 320 and box["height"] >= 40
            assert await page.evaluate("document.documentElement.scrollWidth <= innerWidth")
            await page.tap("#screen-soft-keyboard")
            for direct in (False, True):
                if direct:
                    await page.tap("#screen-touch-mode")
                before = await settled(desktop)
                target = desktop.position
                await right.tap()
                await double.tap()
                await settled(desktop)
                buttons = [e for e in desktop.events[before:] if e[0] == "button"]
                assert [(e[1], e[2]) for e in buttons] == [
                    (button, down) for button in ("right", "left", "left") for down in (True, False)
                ]
                assert all(near(e[3], target, 2) for e in buttons)
                assert await page.evaluate("document.activeElement.id") == "screen-keyboard"
            await page.tap("[data-mod=ShiftLeft]")
            await page.tap("[data-key=F10]")
            events = await events_until(desktop, lambda events: ("key", "ShiftLeft", False) in events)
            assert [e for e in events if e[0] == "key"][-4:] == [
                ("key", "ShiftLeft", True),
                ("key", "F10", True),
                ("key", "F10", False),
                ("key", "ShiftLeft", False),
            ]
            await page.locator("#screen-view-only").evaluate("e => e.click()")
            for button in (right, double):
                await async_api.expect(button).to_be_disabled()
            await page.locator("#screen-view-only").evaluate("e => e.click()")
            await page.locator("#screen-disconnect").evaluate("e => e.click()")
            for button in (right, double):
                await async_api.expect(button).to_be_disabled()
            assert not w.errors

    run(scenario())


def wheels(events) -> list[tuple[int, int, tuple[int, int]]]:
    """Wheel input that reached a SyntheticDesktop: (dx, dy, where its pointer was)."""
    return [(e[1], e[2], e[3]) for e in events if e[0] == "wheel"]


async def centre(page, selector: str) -> tuple[float, float]:
    box = await page.locator(selector).bounding_box()
    return box["x"] + box["width"] / 2, box["y"] + box["height"] / 2


STEPS = {"up": (0, -240), "down": (0, 240), "left": (-240, 0), "right": (240, 0)}


async def touch_tap(page, selector: str, at: tuple[float, float] | None = None) -> None:
    """A touch tap as the page sees it, independent of each browser's touch emulation."""
    x, y = at or await centre(page, selector)
    finger = {"pointerId": 7, "pointerType": "touch", "clientX": x, "clientY": y}
    await page.locator(selector).dispatch_event("pointerdown", finger)
    await page.locator(selector).dispatch_event("pointerup", finger)


async def next_wheel(desktop: SyntheticDesktop, count: int) -> tuple[int, int, tuple[int, int]]:
    """The wheel input after the first ``count``, once it has reached the desktop."""
    events = await events_until(desktop, lambda events: len(wheels(events)) > count)
    return wheels(events)[count]


@pytest.mark.parametrize("engine", ["chromium", "webkit"])
def test_scroll_pad_scrolls_the_aimed_remote_window_in_every_direction_and_never_the_page(site, engine):
    async def scenario():
        async with workspace(engine, displays=[WIDE]) as w:
            page, desktop = w.page, w.desktop
            await connect(page, site)
            await page.evaluate("document.body.style.paddingBottom = '3000px'")
            pad = page.locator("#screen-scroll")
            await async_api.expect(pad).to_be_visible()
            assert await pad.get_attribute("role") == "group"
            assert await pad.get_attribute("aria-label") == "Scroll the remote window"
            for direction in STEPS:
                assert await page.locator(f"[data-scroll={direction}]").get_attribute("aria-label") == (
                    f"Scroll {direction}"
                )

            async def step(direction: str, expected: tuple[int, int], at: tuple[int, int]) -> None:
                count = len(wheels(desktop.events))
                await page.click(f"[data-scroll={direction}]")
                await next_wheel(desktop, count)
                await settled(desktop)
                new = wheels(desktop.events)[count:]
                assert [(dx, dy) for dx, dy, _ in new] == [expected] and near(new[0][2], at, 3)

            # Click a window to focus it, then cross the screen to the pad: the wheel still goes there.
            x, y = await canvas_point(page, WIDE, 1200, 300)
            await page.mouse.click(x, y)
            await events_until(desktop, lambda events: presses(events))
            await page.mouse.move(*await canvas_point(page, WIDE, 200, 800))
            cx, cy = await centre(page, "[data-scroll=down]")
            await page.mouse.move(cx, cy, steps=8)
            await page.mouse.down()
            await page.mouse.up()
            events = await events_until(desktop, lambda events: wheels(events))
            assert wheels(events)[-1][:2] == STEPS["down"] and near(wheels(events)[-1][2], (1200, 300), 3)
            for direction in ("up", "left", "right"):
                await step(direction, STEPS[direction], (1200, 300))
            # Keyboard focus stays on the remote screen, so typing still goes to it.
            assert await page.evaluate("document.activeElement.id") == "screen-keyboard"
            await page.keyboard.type("a")
            await events_until(desktop, lambda events: ("key", "KeyA", False) in events)

            # Letting the pointer rest on a window aims there, and later moves across the screen do not.
            await page.mouse.move(*await canvas_point(page, WIDE, 400, 600))
            await page.wait_for_timeout(500)
            await page.mouse.move(*await canvas_point(page, WIDE, 1500, 850))
            await step("down", STEPS["down"], (400, 600))

            # Holding a direction keeps scrolling that way, and letting go stops it.
            count = len(wheels(desktop.events))
            cx, cy = await centre(page, "[data-scroll=right]")
            await page.mouse.move(cx, cy)
            await page.mouse.down()
            await page.wait_for_timeout(1100)
            await page.mouse.up()
            await settled(desktop)
            held = wheels(desktop.events)[count:]
            assert len(held) >= 5 and held[0][:2] == STEPS["right"]
            assert all(dy == 0 and dx > 0 and near(at, (400, 600), 3) for dx, dy, at in held)
            await page.wait_for_timeout(300)
            assert len(wheels(desktop.events)) == count + len(held)

            # The stick scrolls in any direction, faster the further it is dragged.
            cx, cy = await centre(page, "#screen-scroll-stick")
            await page.mouse.move(cx, cy)
            await page.mouse.down()
            for offset, sign in (
                ((30, 0), (1, 0)),
                ((0, -30), (0, -1)),
                ((0, 30), (0, 1)),
                ((-30, 0), (-1, 0)),
                ((26, 26), (1, 1)),
            ):
                count = len(wheels(desktop.events))
                await page.mouse.move(cx + offset[0], cy + offset[1], steps=4)
                await page.wait_for_timeout(450)
                await page.mouse.move(cx, cy)
                await page.wait_for_timeout(100)
                await settled(desktop)
                moved = wheels(desktop.events)[count:]
                assert moved, offset
                for axis, direction in enumerate(sign):
                    values = [event[axis] for event in moved]
                    assert (
                        all(v * direction > 0 for v in values) if direction else all(v == 0 for v in values)
                    )
            await page.mouse.move(cx + 3, cy + 3, steps=2)
            count = len(wheels(desktop.events))
            await page.wait_for_timeout(300)
            assert len(wheels(desktop.events)) == count
            await page.mouse.up()
            await settled(desktop)
            count = len(wheels(desktop.events))
            await page.wait_for_timeout(300)
            assert len(wheels(desktop.events)) == count

            # A wheel or trackpad over the pad, or over the screen, scrolls the remote window, not the page.
            x, y = await canvas_point(page, WIDE, 900, 500)
            await page.mouse.click(x, y)
            await events_until(desktop, lambda events: len(presses(events)) >= 2)
            top = await page.evaluate("scrollY")
            cx, cy = await centre(page, "[data-scroll=up]")
            await page.mouse.move(cx, cy)
            for delta, expected in (
                ((0, 120), (0, 144)),
                ((120, 0), (144, 0)),
                ((0, -120), (0, -144)),
                ((-120, 0), (-144, 0)),
            ):
                count = len(wheels(desktop.events))
                await page.mouse.wheel(*delta)
                dx, dy, at = await next_wheel(desktop, count)
                assert (dx, dy) == expected and near(at, (900, 500), 3)
            await page.mouse.move(x, y)
            count = len(wheels(desktop.events))
            await page.mouse.wheel(-120, 0)
            assert (await next_wheel(desktop, count))[:2] == (-144, 0)
            assert await page.evaluate("scrollY") == top

            # Enter, Space and the arrow keys reach the same control without a mouse.
            for key, direction in (("Enter", "up"), ("Space", "left")):
                count = len(wheels(desktop.events))
                await page.focus(f"[data-scroll={direction}]")
                await page.keyboard.press(key)
                assert (await next_wheel(desktop, count))[:2] == STEPS[direction]
            await page.focus("#screen-scroll-stick")
            for key, direction in (("ArrowRight", "right"), ("ArrowDown", "down")):
                count = len(wheels(desktop.events))
                await page.keyboard.press(key)
                assert (await next_wheel(desktop, count))[:2] == STEPS[direction]

            # View only never reaches the remote machine, and the pad hides on request.
            await page.check("#screen-view-only")
            await received(w.relay.channels[-1], {"type": "settings", "view_only": True})
            for selector in ("[data-scroll=up]", "[data-scroll=down]", "#screen-scroll-stick"):
                await async_api.expect(page.locator(selector)).to_be_disabled()
            count = len(wheels(desktop.events))
            cx, cy = await centre(page, "[data-scroll=down]")
            await page.mouse.move(cx, cy)
            await page.mouse.wheel(0, 120)
            await page.mouse.down()
            await page.wait_for_timeout(500)
            await page.mouse.up()
            assert len(wheels(desktop.events)) == count and await page.evaluate("scrollY") == top
            await page.uncheck("#screen-view-only")
            await async_api.expect(page.locator("[data-scroll=down]")).to_be_enabled()
            await page.click("#screen-scroll-toggle")
            await async_api.expect(pad).to_be_hidden()
            await async_api.expect(page.locator("#screen-scroll-toggle")).to_have_attribute(
                "aria-pressed", "false"
            )
            await page.click("#screen-scroll-toggle")
            await async_api.expect(pad).to_be_visible()
            await page.click("#screen-disconnect")
            await async_api.expect(pad).to_be_hidden()
            assert not w.errors

    run(scenario())


@pytest.mark.parametrize(("engine", "device"), [("chromium", "Pixel 7"), ("webkit", "iPhone 15")])
def test_phone_scroll_pad_taps_scroll_the_pointer_window_with_touch_sized_buttons(site, engine, device):
    async def scenario():
        async with workspace(engine, device=device, displays=[WIDE]) as w:
            page, desktop = w.page, w.desktop
            await connect(page, site, via="enter")
            await async_api.expect(page.locator("#screen-scroll")).to_be_visible()
            size = await page.evaluate("({width: innerWidth, height: innerHeight})")
            for selector in (
                "[data-scroll=up]",
                "[data-scroll=down]",
                "[data-scroll=left]",
                "[data-scroll=right]",
            ):
                box = await page.locator(selector).bounding_box()
                assert box["width"] >= 38 and box["height"] >= 38
                assert 0 <= box["x"] and box["x"] + box["width"] <= size["width"]
                assert 0 <= box["y"] and box["y"] + box["height"] <= size["height"]

            # Before anything is touched, the pad scrolls the window under the remote pointer.
            target = desktop.position
            for direction, expected in STEPS.items():
                count = len(wheels(desktop.events))
                await touch_tap(page, f"[data-scroll={direction}]")
                await next_wheel(desktop, count)
                await settled(desktop)
                new = wheels(desktop.events)[count:]
                assert [(dx, dy) for dx, dy, _ in new] == [expected] and near(new[0][2], target, 3)

            # Direct touch aims at the window that was tapped.
            await page.tap("#screen-touch-mode")
            await async_api.expect(page.locator("#screen-touch-mode")).to_have_text("Direct touch")
            x, y = await canvas_point(page, WIDE, 1300, 200)
            await touch_tap(page, "#screen-canvas", (x, y))
            await events_until(desktop, lambda events: presses(events))
            count = len(wheels(desktop.events))
            await touch_tap(page, "[data-scroll=down]")
            events = await events_until(desktop, lambda events: len(wheels(events)) > count)
            assert wheels(events)[count][:2] == STEPS["down"] and near(
                wheels(events)[count][2], (1300, 200), 3
            )

            await page.locator("#screen-view-only").evaluate("e => e.click()")
            await async_api.expect(page.locator("[data-scroll=down]")).to_be_disabled()
            assert not w.errors

    run(scenario())


@pytest.mark.parametrize(("engine", "device"), [("chromium", "Pixel 7"), ("webkit", "iPhone 15")])
def test_phone_hold_survives_finger_drift_and_native_menu_before_pointer_cancel(site, engine, device):
    async def scenario():
        async with workspace(engine, device=device, displays=[WIDE]) as w:
            page, desktop = w.page, w.desktop
            await connect(page, site, via="enter")
            await async_api.expect(page.locator("#screen-cursor")).to_be_visible()
            canvas = page.locator("#screen-canvas")
            for direct in (False, True):
                if direct:
                    await page.tap("#screen-touch-mode")
                x, y = await canvas_point(page, WIDE, 700, 450)
                finger = {"pointerId": 7, "pointerType": "touch", "clientX": x, "clientY": y}
                for native in (False, True):
                    before = len(desktop.events)
                    await canvas.dispatch_event("pointerdown", finger)
                    if native:
                        await asyncio.sleep(0.32)
                        await canvas.dispatch_event("contextmenu", finger)
                        await canvas.dispatch_event("pointercancel", finger)
                    else:
                        await canvas.dispatch_event("pointermove", {**finger, "clientX": x + 12})
                        await asyncio.sleep(0.65)
                        await canvas.dispatch_event("pointerup", finger)
                    await settled(desktop)
                    buttons = [e for e in desktop.events[before:] if e[0] == "button"]
                    assert [(e[1], e[2]) for e in buttons] == [("right", True), ("right", False)]
                    assert near(buttons[0][3], (700, 450) if direct else (100, 100), 5)
            assert not w.errors

    run(scenario())


@pytest.mark.parametrize(("engine", "device"), [("chromium", "Pixel 7"), ("webkit", "iPhone 15")])
def test_phone_keyboard_keeps_remote_click_above_keys_and_respects_manual_zoom(site, engine, device):
    async def resize(page, height, offset):
        await page.evaluate(
            """([height, offset]) => {
              Object.defineProperties(visualViewport, {
                height: {configurable: true, value: height || innerHeight},
                offsetTop: {configurable: true, value: offset}
              });
              visualViewport.dispatchEvent(new Event("resize"));
            }""",
            [height, offset],
        )

    async def scenario():
        async with workspace(engine, device=device, init_script=NO_ELEMENT_FULLSCREEN) as w:
            page = w.page
            await connect(page, site, via="enter")
            await async_api.expect(page.locator("#screen-cursor")).to_be_visible()
            await page.tap("#screen-soft-keyboard")
            await resize(page, 410, 25)
            px, py = await canvas_point(page, WIDE, 100, 100)
            port = await page.locator("#screen-viewport").bounding_box()
            assert port["x"] < px < port["x"] + port["width"]
            assert port["y"] < py < port["y"] + port["height"]
            await resize(page, 0, 0)
            await page.tap("#screen-touch-mode")
            target = (1350, 820)
            await touches_on_screen(page, [[await canvas_point(page, WIDE, *target)]])
            await events_until(w.desktop, lambda events: presses(events))
            root = page.locator("#screen-control")
            for maximized in (False, True):
                if maximized:
                    await page.tap("#screen-fullscreen")
                await page.tap("#screen-soft-keyboard")
                for height, offset in [(410, 35), (330, 55)]:
                    await resize(page, height, offset)
                    x, y = await canvas_point(page, WIDE, *target)
                    row = await page.locator("#screen-soft-keys").bounding_box()
                    port = await page.locator("#screen-viewport").bounding_box()
                    assert port["x"] < x < port["x"] + port["width"]
                    assert offset <= port["y"] < y < row["y"]
                    assert row["y"] + row["height"] <= height + offset + 1
                    assert (await page.locator("#screen-canvas").bounding_box())["width"] >= WIDE.width - 1
                if not maximized:
                    portrait = page.viewport_size
                    await page.set_viewport_size({"width": 840, "height": 480})
                    await resize(page, 280, 10)
                    x, y = await canvas_point(page, WIDE, *target)
                    port = await page.locator("#screen-viewport").bounding_box()
                    assert port["x"] < x < port["x"] + port["width"]
                    assert port["y"] < y < port["y"] + port["height"]
                    await page.set_viewport_size(portrait)
                    await resize(page, 0, 0)
                    await async_api.expect(root).to_have_attribute("data-zoom", "fit")
                else:
                    await pinch(page, (180, 200), -12)
                    manual = await root.get_attribute("data-zoom")
                    await resize(page, 350, 20)
                    await resize(page, 0, 0)
                    assert await root.get_attribute("data-zoom") == manual != "fit"
                await async_api.expect(page.locator("#screen-soft-keys")).to_be_hidden()
            await page.tap("#screen-soft-keyboard")
            await page.locator("#screen-disconnect").evaluate("button => button.click()")
            await async_api.expect(page.locator("#screen-panel.typing")).to_have_count(0)
            assert not w.errors

    run(scenario())


def test_iphone_taps_pinch_full_screen_fallback_and_keyboard_in_webkit(site):
    async def scenario():
        async with workspace("webkit", device="iPhone 15", init_script=NO_ELEMENT_FULLSCREEN) as w:
            page, desktop = w.page, w.desktop
            # The keyboard's Go key: desktop WebKit leaves a hovering mouse wherever it emulates a tap,
            # which a phone never has, and the picture appears under that mouse.
            await connect(page, site, via="enter")
            assert w.relay.channels[0].hello()["viewer"] == {"user": "web", "host": "iPhone"}
            await async_api.expect(page.locator("#screen-touch-mode")).to_have_text("Touchpad")
            await async_api.expect(page.locator("#screen-cursor")).to_be_visible()
            box = await page.locator("#screen-canvas").bounding_box()
            middle = (box["x"] + box["width"] / 2, box["y"] + box["height"] / 2)
            await touches_on_screen(page, [[middle]])
            events = await events_until(desktop, lambda events: presses(events))
            assert near(presses(events)[-1][1], (100, 100))

            before = await settled(desktop)
            await pinch(page, middle, 90)
            await page.wait_for_function(
                "() => document.querySelector('#screen-control').dataset.zoom !== 'fit'"
            )
            assert [e for e in desktop.events[before:] if e[0] in ("button", "wheel", "key")] == []
            await async_api.expect(page.locator("#screen-minimap")).to_be_visible()

            await page.tap("#screen-fullscreen")
            await page.wait_for_function(
                "() => document.querySelector('#screen-panel').classList.contains('maximized')"
            )
            panel = await page.locator("#screen-panel").bounding_box()
            viewport = page.viewport_size
            assert (panel["x"], panel["y"], panel["width"]) == (0, 0, viewport["width"])
            assert (await page.locator("#screen-bar").bounding_box())["y"] <= 60
            await async_api.expect(page.locator("#screen-fullscreen")).to_have_text("Exit full screen")
            await page.tap("#screen-fullscreen")
            await page.wait_for_function(
                "() => !document.querySelector('#screen-panel').classList.contains('maximized')"
            )

            await page.tap("#screen-soft-keyboard")
            await async_api.expect(page.locator("#screen-soft-keys")).to_be_visible()
            await page.keyboard.insert_text("ok")
            await events_until(desktop, lambda events: ("text", "ok") in events)
            assert not w.errors

    run(scenario())
