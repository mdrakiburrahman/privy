(() => {
  "use strict";
  const root = document.querySelector("#screen-control");
  if (!root) return;
  const $ = id => document.getElementById(id);
  const canvas = $("screen-canvas"), stage = $("screen-stage"), keyboard = $("screen-keyboard");
  const panel = $("screen-panel"), bar = $("screen-bar"), viewport = $("screen-viewport"), content = $("screen-content");
  const pointer = $("screen-cursor"), minimap = $("screen-minimap"), minimapCanvas = $("screen-minimap-canvas");
  const minimapView = $("screen-minimap-view"), minimapCursor = $("screen-minimap-cursor"), hud = $("screen-zoom-hud");
  const scrollPad = $("screen-scroll"), scrollStick = $("screen-scroll-stick");
  const context = canvas.getContext("2d", {alpha: false, desynchronized: true});
  const minimapContext = minimapCanvas.getContext("2d", {alpha: false});
  const decoder = new TextDecoder();
  // The hub page reaches listeners through the hub's /v1/screens routes; the static site connects
  // straight to Azure Relay with screen_relay.js.
  const relay = root.dataset.transport === "relay";
  // Touch controls appear wherever a touch screen exists; hints favour touch only when it is the
  // primary pointer (a phone, not a touch laptop).
  const coarse = () => !!window.matchMedia?.("(pointer: coarse)").matches;
  const touchCapable = navigator.maxTouchPoints > 0 || coarse();
  const BUTTONS = ["left", "middle", "right", "x1", "x2"];
  const KEY_SEQUENCES = {
    "win": [["MetaLeft", true], ["MetaLeft", false]],
    "alt-tab": [["AltLeft", true], ["Tab", true], ["Tab", false], ["AltLeft", false]],
    "ctrl-esc": [["ControlLeft", true], ["Escape", true], ["Escape", false], ["ControlLeft", false]],
    "task-manager": [["ControlLeft", true], ["ShiftLeft", true], ["Escape", true], ["Escape", false],
      ["ShiftLeft", false], ["ControlLeft", false]],
    "print-screen": [["PrintScreen", true], ["PrintScreen", false]]
  };
  // Software keyboards often report an empty KeyboardEvent.code; these keys are still sent by position.
  const NAMED_KEYS = new Set(["Backspace", "Tab", "Enter", "Escape", "Delete", "Insert", "Home", "End", "PageUp",
    "PageDown", "ArrowLeft", "ArrowRight", "ArrowUp", "ArrowDown",
    ...Array.from({length: 12}, (_, index) => `F${index + 1}`)]);
  const CHAR_CODES = {" ": "Space", "-": "Minus", "=": "Equal", "[": "BracketLeft", "]": "BracketRight",
    "\\": "Backslash", ";": "Semicolon", "'": "Quote", ",": "Comma", ".": "Period", "/": "Slash", "`": "Backquote"};
  const ENDINGS = {
    stopped_locally: "The person at the remote machine stopped the session.",
    idle: "The session ended after 60 minutes without a visible viewer.",
    viewer_gone: "The session ended because this page stopped receiving it.",
    viewer_lost: relay ? "The listener stopped hearing from this page." : "The listener stopped hearing from this hub.",
    listener_shutdown: "The listener shut down.",
    hub_shutdown: "The hub shut down.",
    capture_failed: "Screen capture failed on the remote machine.",
    capacity: "The listener has no free screen capture workers.",
    first_frame_timeout: "The listener could not capture the first picture in time.",
    viewer_closed: ""
  };
  // Zoom is in device pixels per remote pixel: 100% shows the remote screen's own pixels.
  const ZOOM_STEPS = [0.25, 1 / 3, 0.5, 2 / 3, 0.75, 1, 1.5, 2, 3, 4];
  const MAX_ZOOM = 4;
  const PAN = {left: [-1, 0], right: [1, 0], up: [0, -1], down: [0, 1]};
  const owner = randomToken();
  const prefs = {
    display: null, minimap: stored("minimap", true), autohide: stored("autohide", false), direct: stored("direct", false),
    scroll: stored("scroll", true)
  };
  const view = {zoom: null};
  let targets = relay ? [] : JSON.parse($("screen-data").dataset.targets);
  let transport = null;
  let session = null, leaving = false, refreshing = false, toastTimer = null, resizeTimer = null, streamTimer = null;
  let uploads = [], uploading = false, totalFrames = 0;
  let glide = null, hold = null, mapDrag = null, panDrag = null, viewFrame = 0, hudTimer = null, wheelZoom = 0;
  let minimapAt = 0, minimapTimer = null, revealed = false, revealTimer = null, hideTimer = null, hideDue = 0;
  let pageScroll = null;
  let scrolling = null, stick = null, aimTimer = null;  let gesture = null, lastTap = null, softKeys = false, lastPointer = "mouse";
  let typingView = null;
  const touches = new Map(), sticky = new Set();

  function randomToken() {
    const bytes = new Uint8Array(24);
    crypto.getRandomValues(bytes);
    return btoa(String.fromCharCode(...bytes)).replace(/\+/g, "-").replace(/\//g, "_").replace(/=+$/, "");
  }
  function stored(name, fallback) {
    try {
      const value = localStorage.getItem(`privy.screen.${name}`);
      return value === null ? fallback : value === "1";
    } catch {
      return fallback;
    }
  }
  function store(name, value) {
    try { localStorage.setItem(`privy.screen.${name}`, value ? "1" : "0"); } catch {}
  }
  const delay = ms => new Promise(resolve => setTimeout(resolve, ms));
  const clampWheel = value => Math.max(-6000, Math.min(6000, value));
  const clamp = (value, low, high) => Math.min(high, Math.max(low, value));
  const ratio = () => window.devicePixelRatio || 1;
  const fullscreenElement = () => document.fullscreenElement || document.webkitFullscreenElement || null;
  // iPhone Safari has no element full screen, so the panel fills the window instead.
  const fullscreen = () => fullscreenElement() === panel || panel.classList.contains("maximized");
  const reducedMotion = () => !!window.matchMedia?.("(prefers-reduced-motion: reduce)").matches;

  function message(text = "") {
    $("screen-message").textContent = text;
    $("screen-message").hidden = !text;
    if (text && fullscreen()) toast(text);
  }
  function toast(text, action) {
    const node = $("screen-toast");
    node.replaceChildren(document.createTextNode(text));
    if (action) {
      const button = document.createElement("button");
      button.type = "button";
      button.className = "exec-button";
      button.textContent = action.label;
      button.addEventListener("click", () => { node.hidden = true; action.run(); });
      node.append(button);
    }
    node.hidden = false;
    clearTimeout(toastTimer);
    toastTimer = setTimeout(() => { node.hidden = true; }, action ? 15000 : 3500);
  }
  const active = s => s && (s.phase === "live" || s.phase === "reconnecting");
  const viewOnly = () => $("screen-view-only").checked;
  const controlling = () => active(session) && !viewOnly() && (!relay || (session.phase === "live" && session.painted));

  function enable(id, on) {
    const node = $(id);
    if (node) node.disabled = !on;
  }
  function canClickPointer() {
    return controlling() && session.phase === "live" &&
      (!!session.pad || (session.cursor?.visible && session.cursor.epoch === session.epoch));
  }
  function pointerButtons() {
    if (!relay) return;
    enable("screen-right-click", canClickPointer());
    enable("screen-double-click", canClickPointer());
  }
  function controls() {
    const s = session, live = active(s);
    enable("screen-connect", !s && transport.ready());
    enable("screen-disconnect", !!s);
    for (const id of transport.locked) enable(id, !s);
    transport.updateSaved?.(!!s);
    enable("screen-display", live);
    transport.updateResolution?.();
    for (const id of ["screen-redraw", "screen-upload", "screen-minimap-toggle"]) enable(id, live);
    enable("screen-clipboard-get", live && (!relay || s.painted));
    enable("screen-fullscreen", live || fullscreen());
    enable("screen-clipboard-send", controlling());
    enable("screen-soft-keyboard", controlling());
    enable("screen-scroll-toggle", live);
    refreshScroll();
    pointerButtons();
    for (const button of root.querySelectorAll("[data-keys], [data-key], [data-mod]")) button.disabled = !controlling();
    const touchMode = $("screen-touch-mode");
    if (touchMode) {
      touchMode.hidden = !touchCapable;
      touchMode.setAttribute("aria-pressed", String(prefs.direct));
      touchMode.querySelector("span").textContent = prefs.direct ? "Direct touch" : "Touchpad";
      touchMode.title = prefs.direct
        ? "Touches click where your finger is. Select to use the screen like a touchpad."
        : "Drag to move the pointer and tap to click, like a touchpad. Select to click where you touch.";
    }
    if ($("screen-soft-keyboard")) {
      $("screen-soft-keyboard").hidden = !touchCapable;
      $("screen-soft-keyboard").setAttribute("aria-pressed", String(softKeys));
    }
    if (!controlling() && softKeys) showSoftKeys(false);
    $("screen-focus").textContent = viewOnly()
      ? coarse()
        ? "View only: nothing reaches the remote machine. Pinch to zoom; drag to pan."
        : "View only: nothing reaches the remote machine. Ctrl+scroll zooms; drag the picture to pan."
      : coarse()
        ? (prefs.direct
          ? "Tap to click where you touch, hold to right-click, drag with two fingers or use the scroll pad to scroll, pinch to zoom."
          : relay ? "Drag to move the pointer, tap to click, hold or tap with two fingers to right-click, drag with two or use the scroll pad to scroll."
            : "Drag to move the pointer, tap to click, tap with two fingers to right-click, drag with two or use the scroll pad to scroll.")
        : "Click the screen to send mouse and keyboard input. Scroll with the wheel or the scroll pad. Zoom with − and +; drag the minimap or use the arrows to pan.";
    refreshZoomControls();
  }
  function setState(state, text) {
    root.dataset.state = state;
    $("screen-state").textContent = text;
    controls();
  }
  function liveState() {
    setState("live", viewOnly() ? "View only" : "Live");
  }

  // ---- machines ------------------------------------------------------------------------------
  function note() {
    const target = targets.find(item => item.id === $("screen-target").value);
    if (!target) {
      $("screen-machine-note").textContent = "No online Screen Control listeners. Run a privy release with Screen " +
        "Control on Windows, in an interactive desktop session (not as a service), without --no-screen.";
      return;
    }
    const count = target.displays || 0;
    const sessions = target.sessions ? ` · ${target.sessions} viewer${target.sessions === 1 ? "" : "s"} connected` : "";
    $("screen-machine-note").textContent =
      `${target.host || target.label} · ${target.os || "Windows"} · ${count} display${count === 1 ? "" : "s"}${sessions}`;
  }
  function renderTargets(preferred = "") {
    const search = $("screen-search").value.toLowerCase();
    const available = targets.filter(item => `${item.id} ${item.label} ${item.host} ${item.os}`.toLowerCase().includes(search));
    $("screen-target").replaceChildren(...available.map(item => new Option(`${item.label} · ${item.host || item.id}`, item.id)));
    if (available.some(item => item.id === preferred)) $("screen-target").value = preferred;
    note();
    controls();
  }
  async function refresh() {
    if (refreshing || leaving) return;
    refreshing = true;
    $("screen-refresh-targets").disabled = true;
    try {
      const response = await fetch(location.href, {headers: {"Accept": "text/html", "X-Privy-UI": "1"}, cache: "no-store"});
      if (!response.ok) throw new Error(`Target refresh failed (${response.status}).`);
      const markup = (await response.text()).replace(/<(style|script)\b[\s\S]*?<\/\1>/gi, "");
      const data = new DOMParser().parseFromString(markup, "text/html").getElementById("screen-data");
      if (!data) throw new Error("Target refresh returned an invalid page.");
      targets = JSON.parse(data.dataset.targets);
      if (!session) renderTargets($("screen-target").value);
    } catch (error) {
      if (!leaving) message(error.message);
    } finally {
      refreshing = false;
      $("screen-refresh-targets").disabled = false;
    }
  }

  // ---- hub transport -------------------------------------------------------------------------
  // The hub keeps the Relay connection; the page uses same-origin /v1/screens routes.
  async function post(path, body) {
    const response = await fetch(path, {
      method: "POST", headers: {"Content-Type": "application/json", "X-Privy-UI": "1"},
      body: JSON.stringify({owner, ...body}), cache: "no-store"
    });
    let result = {};
    try { result = await response.json(); } catch {}
    if (!response.ok || result.ok === false) {
      const error = new Error(result.error?.message || `Screen request failed (${response.status}).`);
      error.status = response.status;
      error.code = result.error?.code;
      throw error;
    }
    return result;
  }
  const fatal = error => error.fatal === true || [403, 404, 410].includes(error.status);
  const hubTransport = {
    locked: ["screen-target"],
    ready: () => !!$("screen-target").value,
    target() {
      const target = targets.find(item => item.id === $("screen-target").value);
      return target ? {id: target.id, label: target.label, host: target.host} : null;
    },
    open: (s, settings) => post("/v1/screens", {request_id: s.id, target: s.target, ...settings}),
    start: s => void stream(s),
    input: (s, body) => post(`/v1/screens/${s.id}/input`, body),
    control: (s, body) => post(`/v1/screens/${s.id}/control`, body),
    close: s => post(`/v1/screens/${s.id}/close`, {}),
    ended() {},
    beacon(s) {
      const url = `/v1/screens/${s.id}/close`;
      const body = JSON.stringify({owner});
      if (!navigator.sendBeacon(url, new Blob([body], {type: "application/json"}))) {
        void fetch(url, {method: "POST", headers: {"Content-Type": "application/json"}, body, keepalive: true});
      }
    }
  };

  // Input and control requests share one ordered outbox, so a clipboard update always reaches
  // the remote machine before the Ctrl+V that pastes it.
  function send(event) {
    const s = session;
    if (!active(s) || (relay && (s.phase !== "live" || !s.painted))) return;
    const last = s.outbox[s.outbox.length - 1];
    if (event.t === "move" && last && last.event && last.event.t === "move") last.event = event;
    else s.outbox.push({event});
    void pump(s);
  }
  function control(action, extra = {}) {
    const s = session;
    if (!active(s)) return Promise.reject(new Error("Connect to a machine first."));
    return new Promise((resolve, reject) => {
      s.outbox.push({control: {action, ...extra}, resolve, reject});
      void pump(s);
    });
  }
  function acknowledge(s, seq) {
    s.ack = Math.max(s.ack ?? -1, seq);
    void pump(s);
  }
  async function pump(s) {
    if (s.pumping) return;
    s.pumping = true;
    try {
      while (session === s && active(s) && (s.outbox.length || s.ack !== null)) {
        if (s.outbox.length && s.outbox[0].control) {
          const item = s.outbox.shift();
          try { item.resolve(await transport.control(s, item.control)); }
          catch (error) {
            item.reject(error);
            if (fatal(error)) { ended(s, error.message); return; }
          }
          continue;
        }
        const events = [];
        while (s.outbox.length && !s.outbox[0].control && events.length < 256) events.push(s.outbox.shift().event);
        const body = {seq: ++s.seq, epoch: s.epoch, events};
        if (s.ack !== null) { body.ack = s.ack; s.ack = null; }
        if (events.some(event => event.t !== "move")) s.inputTimes.set(body.seq, performance.now());
        try { await transport.input(s, body); }
        catch (error) {
          if (fatal(error)) { ended(s, error.message); return; }
          message(error.message);
        }
      }
    } finally {
      s.pumping = false;
    }
  }

  // ---- session -------------------------------------------------------------------------------
  function rectOf(s, index) {
    const displays = s?.displays || [];
    if (!displays.length) return null;
    if (index === 0) {
      const left = Math.min(...displays.map(d => d.left)), top = Math.min(...displays.map(d => d.top));
      const right = Math.max(...displays.map(d => d.left + d.width));
      const bottom = Math.max(...displays.map(d => d.top + d.height));
      return {left, top, width: right - left, height: bottom - top};
    }
    return displays.find(d => d.index === index) || displays.find(d => d.primary) || displays[0];
  }
  const remoteRect = (s = session) => (s ? rectOf(s, s.display) : null);
  function fitZoom(rect = remoteRect()) {
    if (!rect || !viewport.clientWidth || !viewport.clientHeight) return 1;
    return Math.min(viewport.clientWidth / rect.width, viewport.clientHeight / rect.height) * ratio();
  }
  const zoomLevel = (rect = remoteRect()) => view.zoom ?? fitZoom(rect);
  function initialSize() {
    return {
      max_width: clamp(Math.round(viewport.clientWidth * ratio()), 64, 16384),
      max_height: clamp(Math.round(viewport.clientHeight * ratio()), 64, 16384)
    };
  }
  // The stream only needs as many pixels as are drawn on this screen, and never more than the
  // remote display has, so zooming in sharpens the picture up to the remote's own resolution.
  function streamTarget(rect, level) {
    return {
      max_width: clamp(Math.ceil(rect.width * level), 64, Math.max(64, rect.width)),
      max_height: clamp(Math.ceil(rect.height * level), 64, Math.max(64, rect.height))
    };
  }
  function streamSize(rect, target) {
    const scale = Math.min(target.max_width / rect.width, target.max_height / rect.height, 1);
    return {width: Math.max(1, Math.round(rect.width * scale)), height: Math.max(1, Math.round(rect.height * scale))};
  }
  function syncStream(soon) {
    clearTimeout(streamTimer);
    streamTimer = setTimeout(() => {
      const s = session, rect = remoteRect(s);
      if (!active(s) || !rect) return;
      const target = streamTarget(rect, zoomLevel(rect)), size = streamSize(rect, target);
      const current = s.requested || {width: canvas.width, height: canvas.height};
      // Small window resizes in Fit keep the stream; zoom changes always get the pixels they need.
      const slack = view.zoom === null ? 0.05 : 0;
      const near = (a, b) => Math.abs(a - b) <= Math.max(1, b * slack);
      if (near(size.width, current.width) && near(size.height, current.height)) return;
      s.requested = size;
      void control("settings", target).catch(error => message(error.message));
    }, soon ? 120 : 250);
  }
  function renderDisplays(s) {
    const options = (s.displays || []).map(display => new Option(
      `Display ${display.index} · ${display.width}×${display.height}${display.primary ? " · primary" : ""}`, String(display.index)));
    if ((s.displays || []).length > 1) options.push(new Option("All displays", "0"));
    $("screen-display").replaceChildren(...options);
    $("screen-display").value = String(s.display);
    transport.updateResolution?.();
  }
  function resizeCanvas(width, height, keep) {
    if (canvas.width === width && canvas.height === height) return;
    let snapshot = null;
    if (keep && canvas.width > 1 && canvas.height > 1) {
      snapshot = document.createElement("canvas");
      snapshot.width = canvas.width;
      snapshot.height = canvas.height;
      snapshot.getContext("2d").drawImage(canvas, 0, 0);
    }
    canvas.width = width;
    canvas.height = height;
    if (snapshot) context.drawImage(snapshot, 0, 0, width, height);
  }
  function applyGeometry(s, geometry) {
    const before = remoteRect(s);
    const previousDisplay = s.display;
    s.epoch = geometry.epoch;
    s.display = geometry.display;
    if (geometry.displays) s.displays = geometry.displays;
    const after = remoteRect(s);
    const same = !!before && !!after && ["left", "top", "width", "height"].every(key => before[key] === after[key]);
    if (before && (!same || previousDisplay !== s.display)) s.aim = null;
    if (relay && before && (!same || previousDisplay !== s.display)) {
      s.lastClick = s.pad = null;
      endGesture();
      if (softKeys) showSoftKeys(false);
    }
    // Until the sharper frame arrives, the previous picture is stretched rather than blanked.
    resizeCanvas(geometry.width, geometry.height, same);
    s.requested = {width: geometry.width, height: geometry.height};
    root.dataset.epoch = String(s.epoch);
    root.dataset.display = String(s.display);
    renderDisplays(s);
    const display = (s.displays || []).find(item => item.index === s.display);
    $("screen-geometry").textContent = display
      ? `Display ${display.index} · ${display.width}×${display.height} at ${display.left},${display.top} · stream ${geometry.width}×${geometry.height}`
      : `All displays · stream ${geometry.width}×${geometry.height}`;
    layout();
    if (!same) centerOn(0.5, 0.5, false);
    drawMinimap(true);
    syncStream(true);
  }
  async function connect() {
    if (session) return;
    const target = transport.target();
    if (!target) return;
    message();
    const s = {
      id: randomToken(), target: target.id, endpoint: target, label: target.label, phase: "connecting", outbox: [],
      seq: 0, ack: null, pumping: false, epoch: 0, inbox: [], draining: false, pressed: new Set(), buttons: new Set(),
      locks: {caps: null, num: null}, frames: 0, bytes: 0, statsAt: performance.now(), inputTimes: new Map(),
      latencies: [], startedAt: performance.now(), paste: null, wheel: {x: 0, y: 0}, cursor: null,
      pointerInside: false, displays: [], display: null, pad: null
    };
    session = s;
    view.zoom = null;
    setState("connecting", "Connecting…");
    $("screen-session-label").textContent = `${target.label} · connecting`;
    try {
      const result = await transport.open(s, {
        display: prefs.display, view_only: viewOnly(), quality: $("screen-quality").value, clipboard: true,
        ...initialSize()
      });
      if (session !== s) {
        void Promise.resolve(transport.close(s)).catch(() => {});
        return;
      }
      s.phase = "live";
      s.downloads = result.downloads_dir || "";
      s.clipboardLimit = result.limits?.clipboard_bytes || 512 * 1024;
      $("screen-placeholder").hidden = true;
      canvas.hidden = false;
      applyGeometry(s, result);
      $("screen-session-label").textContent = `${target.label} · ${result.user || "user"}@${result.host || target.host}`;
      if (result.lease_warning) message(result.lease_warning.message || "This machine is leased by someone else.");
      panel.scrollIntoView({block: "start"});
      liveState();
      transport.start(s);
    } catch (error) {
      if (session === s) {
        transport.ended(s);
        session = null;
        setState("idle", "Ready");
        $("screen-session-label").textContent = "Your next session starts here";
        if (!error.aborted) message(error.message);
      }
    }
  }
  // What a transport that reconnects by itself (the Relay one) asks for when it opens a new
  // listener session under the same page session.
  function resumeSettings(s) {
    const rect = remoteRect(s);
    return {
      display: s.display ?? prefs.display, view_only: viewOnly(), quality: $("screen-quality").value, clipboard: true,
      ...(rect ? streamTarget(rect, Math.max(zoomLevel(rect), fitZoom(rect))) : initialSize())
    };
  }
  function reconnecting(s) {
    if (session !== s || s.phase === "closed") return;
    if (relay) endGesture();
    s.phase = "reconnecting";
    s.painted = false;
    s.generation = (s.generation ?? 0) + 1;
    for (const item of s.outbox) item.reject?.(new Error("The connection was interrupted."));
    s.outbox = [];
    s.inbox = [];
    s.ack = null;
    s.pad = s.aim = null;
    if (s.paste) { clearTimeout(s.paste.timer); s.paste = null; }
    s.pressed.clear();
    s.buttons.clear();
    setState("reconnecting", "Reconnecting…");
  }
  function resumed(s, ready) {
    if (session !== s || s.phase === "closed") return;
    s.ack = null;
    s.failedFrame = null;
    s.inbox = [];
    s.inputTimes.clear();
    s.cursor = null;
    s.phase = "live";
    applyGeometry(s, ready);
    liveState();
  }
  function receive(s, kind, payload) {
    if (session !== s || s.phase === "closed") return;
    s.inbox.push([kind, payload]);
    if (!s.draining) void drain(s);
  }
  function ended(s, text) {
    if (s.phase === "closed") return;
    s.phase = "closed";
    s.abort?.abort();
    transport.ended(s);
    for (const item of s.outbox) item.reject?.(new Error("The session has ended."));
    s.outbox = [];
    if (session !== s) return;
    session = null;
    stopMotion();
    endGesture();
    showSoftKeys(false);
    panDrag = mapDrag = null;
    pointer.hidden = true;
    canvas.classList.remove("focused", "grab", "grabbing");
    $("screen-locked").hidden = true;
    setState("ended", "Disconnected");
    $("screen-session-label").textContent = `${s.label} · ended`;
    refreshView();
    if (fullscreen()) exitFullscreen();
    if (text) message(text);
  }
  async function disconnect() {
    const s = session;
    if (!s) return;
    ended(s, "");
    try { await transport.close(s); } catch {}
    setState("idle", "Ready");
    $("screen-session-label").textContent = "Your next session starts here";
  }

  // ---- hub stream ----------------------------------------------------------------------------
  async function stream(s) {
    let failures = 0;
    while (session === s && s.phase !== "closed") {
      const controller = new AbortController();
      s.abort = controller;
      try {
        const response = await fetch(`/v1/screens/${s.id}/stream`, {
          method: "POST", headers: {"Content-Type": "application/json", "X-Privy-UI": "1"},
          body: JSON.stringify({owner}), signal: controller.signal, cache: "no-store"
        });
        if (!response.ok) {
          let result = {};
          try { result = await response.json(); } catch {}
          const error = new Error(result.error?.message || `The screen stream failed (${response.status}).`);
          error.status = response.status;
          throw error;
        }
        failures = 0;
        await read(s, response.body.getReader());
      } catch (error) {
        if (session !== s || s.phase === "closed" || controller.signal.aborted) return;
        if (fatal(error)) { ended(s, error.message); return; }
      }
      if (session !== s || s.phase === "closed") return;
      failures += 1;
      if (failures > 6) { ended(s, "Lost the connection to the hub."); return; }
      s.phase = "reconnecting";
      setState("reconnecting", "Reconnecting…");
      await delay(Math.min(4000, 400 * failures));
    }
  }
  async function read(s, reader) {
    let buffer = new Uint8Array(0);
    for (;;) {
      const {value, done} = await reader.read();
      if (done) return;
      if (buffer.length) {
        const joined = new Uint8Array(buffer.length + value.length);
        joined.set(buffer);
        joined.set(value, buffer.length);
        buffer = joined;
      } else {
        buffer = value;
      }
      let offset = 0;
      while (buffer.length - offset >= 5) {
        const length = new DataView(buffer.buffer, buffer.byteOffset + offset + 1, 4).getUint32(0);
        if (buffer.length - offset - 5 < length) break;
        s.inbox.push([buffer[offset], buffer.slice(offset + 5, offset + 5 + length)]);
        offset += 5 + length;
      }
      buffer = buffer.slice(offset);
      if (!s.draining) void drain(s);
    }
  }
  async function drain(s) {
    s.draining = true;
    try {
      while (s.inbox.length && s.phase !== "closed") {
        const [kind, payload] = s.inbox.shift();
        try {
          if (kind === 2) await render(s, payload);
          else onMessage(s, JSON.parse(typeof payload === "string" ? payload : decoder.decode(payload)));
        } catch (error) {
          console.warn("Screen Control message failed", error);
        }
      }
    } finally {
      s.draining = false;
    }
  }
  async function render(s, bytes) {
    const generation = s.generation;
    const current = () => session === s && s.phase !== "closed" && s.generation === generation;
    const view = new DataView(bytes.buffer, bytes.byteOffset, bytes.byteLength);
    const headerLength = view.getUint32(0);
    const header = JSON.parse(decoder.decode(bytes.subarray(4, 4 + headerLength)));
    s.bytes += bytes.length;
    if (header.epoch !== s.epoch) {
      if (header.final) acknowledge(s, header.seq);
      return;
    }
    if (relay && (s.failedFrame === header.seq || (!s.painted && !header.key))) return;
    if (canvas.width !== header.width || canvas.height !== header.height) {
      resizeCanvas(header.width, header.height, true);
      layout();
    }
    let offset = 4 + headerLength;
    try {
      const tiles = header.tiles.map(([x, y, , , size]) => {
        const blob = new Blob([bytes.subarray(offset, offset + size)], {type: "image/jpeg"});
        offset += size;
        return createImageBitmap(blob).then(bitmap => [x, y, bitmap]);
      });
      for (const [x, y, bitmap] of await Promise.all(tiles)) {
        if (current()) context.drawImage(bitmap, x, y);
        bitmap.close();
      }
    } catch (error) {
      if (current() && relay && !s.painted) {
        s.failedFrame = header.seq;
      } else if (current() && header.final) {
        acknowledge(s, header.seq);
      }
      throw error;
    }
    if (!header.final || !current()) return;
    acknowledge(s, header.seq);
    if (relay && !s.painted) {
      // A replacement listener connection starts healthy without sending an "available" event.
      if (!$("screen-locked").hidden) $("screen-locked").hidden = true;
      s.painted = true;
      transport.painted(s);
    }
    s.frames += 1;
    totalFrames += 1;
    root.dataset.frames = String(totalFrames);
    drawMinimap(false);
    if (s.firstFrame === undefined) {
      s.firstFrame = performance.now() - s.startedAt;
      root.dataset.firstFrameMs = String(Math.round(s.firstFrame));
    }
    if (header.input != null && s.inputTimes.has(header.input)) {
      s.latencies.push(performance.now() - s.inputTimes.get(header.input));
      if (s.latencies.length > 20) s.latencies.shift();
      for (const seq of [...s.inputTimes.keys()]) if (seq <= header.input) s.inputTimes.delete(seq);
    }
  }
  function onMessage(s, data) {
    switch (data.type) {
      case "attached":
        if (s.phase !== "closed") { s.phase = "live"; liveState(); }
        break;
      case "heartbeat":
        if (typeof data.rtt_ms === "number") s.rtt = data.rtt_ms;
        break;
      case "geometry":
        applyGeometry(s, data);
        break;
      case "displays":
        s.displays = data.displays;
        renderDisplays(s);
        break;
      case "cursor":
        if (data.epoch !== s.epoch) break;
        // While a finger drives the pointer, the page shows where it sent the pointer, not where
        // the remote reported it a round trip ago.
        if (gesture?.kind === "pad" && s.cursor) s.cursor = {...data, x: s.cursor.x, y: s.cursor.y};
        else {
          s.cursor = data;
          if (!gesture) s.pad = null;
        }
        placeCursor();
        break;
      case "clipboard":
        void remoteClipboard(data.text);
        break;
      case "state":
        if (relay) {
          if (data.desktop === "unavailable") {
            if (s.painted) {
              stopMotion();
              s.outbox = s.outbox.filter(item => {
                if (item.control?.action === "clipboard" || item.control?.action === "clipboard_get") {
                  item.reject(new Error("Clipboard paused until the picture returns."));
                  return false;
                }
                return !item.event;
              });
              if (!viewOnly()) releaseRemote();
              s.pad = s.lastClick = s.aim = null;
              context.clearRect(0, 0, canvas.width, canvas.height);
              minimapContext.clearRect(0, 0, minimapCanvas.width, minimapCanvas.height);
            }
            s.painted = false;
            $("screen-desktop-status").textContent = data.reason === "desktop"
              ? "Waiting for the desktop. Control resumes automatically when it is available."
              : "Connected. Waiting for Windows to resume the picture…";
            $("screen-locked").hidden = false;
            controls();
          }
          transport.desktop(s, data);
        } else {
          $("screen-locked").hidden = data.desktop !== "unavailable";
        }
        break;
      case "notice":
        toast(data.code === "clipboard_set" ? "Remote clipboard updated." : data.message || data.code);
        break;
      case "error":
        message(data.message || data.code);
        break;
      case "closed":
        ended(s, ENDINGS[data.reason] ?? `The session ended (${data.reason || "closed"}).`);
        break;
    }
  }

  // ---- view ----------------------------------------------------------------------------------
  function layout() {
    const rect = remoteRect(), vw = viewport.clientWidth, vh = viewport.clientHeight;
    if (!rect || canvas.hidden) { refreshView(); return; }
    const fit = fitZoom(rect);
    if (view.zoom !== null && view.zoom <= fit * 1.001) view.zoom = null;
    const scale = (view.zoom ?? fit) / ratio(), round = view.zoom === null ? Math.floor : Math.round;
    const width = Math.max(1, round(rect.width * scale)), height = Math.max(1, round(rect.height * scale));
    canvas.style.width = `${width}px`;
    canvas.style.height = `${height}px`;
    canvas.style.left = `${Math.max(0, Math.floor((vw - width) / 2))}px`;
    canvas.style.top = `${Math.max(0, Math.floor((vh - height) / 2))}px`;
    content.style.width = `${Math.max(vw, width)}px`;
    content.style.height = `${Math.max(vh, height)}px`;
    root.dataset.zoom = view.zoom === null ? "fit" : String(Math.round(view.zoom * 1000) / 1000);
    refreshView();
  }
  const canvasBox = () => ({
    left: parseFloat(canvas.style.left) || 0, top: parseFloat(canvas.style.top) || 0,
    width: parseFloat(canvas.style.width) || 1, height: parseFloat(canvas.style.height) || 1
  });
  function centerOn(fx, fy, smooth) {
    const box = canvasBox();
    const left = box.left + fx * box.width - viewport.clientWidth / 2;
    const top = box.top + fy * box.height - viewport.clientHeight / 2;
    if (smooth) { glideTo(left, top); return; }
    stopMotion();
    viewport.scrollLeft = left;
    viewport.scrollTop = top;
  }
  const percent = level => `${Math.round(level * 100)}%`;
  function setZoom(level, anchor) {
    if (typingView) typingView.manual = true;
    const rect = remoteRect();
    if (!active(session) || !rect || canvas.hidden) return;
    let next = level === null ? null : Math.min(MAX_ZOOM, level);
    if (next !== null && next <= fitZoom(rect) * 1.001) next = null;
    if (next !== view.zoom) {
      // Keep the remote point under the anchor (the pointer, or the middle of the view) in place.
      const port = viewport.getBoundingClientRect(), box = canvas.getBoundingClientRect();
      const x = anchor ? anchor.x : port.left + port.width / 2, y = anchor ? anchor.y : port.top + port.height / 2;
      const fx = clamp((x - box.left) / box.width, 0, 1), fy = clamp((y - box.top) / box.height, 0, 1);
      stopMotion();
      view.zoom = next;
      layout();
      const after = canvasBox();
      viewport.scrollLeft = after.left + fx * after.width - (x - port.left);
      viewport.scrollTop = after.top + fy * after.height - (y - port.top);
      syncStream(true);
    }
    showHud();
    refreshView();
  }
  function showHud() {
    hud.textContent = view.zoom === null ? `Fit · ${percent(zoomLevel())}` : percent(view.zoom);
    hud.classList.add("show");
    clearTimeout(hudTimer);
    hudTimer = setTimeout(() => hud.classList.remove("show"), 900);
  }
  // A pinch keeps the remote point that was under the fingers when they landed under their
  // midpoint as it moves, so zooming and panning happen together.
  function pinchZoom(level, fx, fy, x, y) {
    if (typingView) typingView.manual = true;
    const rect = remoteRect();
    if (!active(session) || !rect || canvas.hidden) return;
    let next = Math.min(MAX_ZOOM, level);
    if (next <= fitZoom(rect) * 1.001) next = null;
    if (next !== view.zoom) {
      view.zoom = next;
      layout();
      syncStream(false);
    }
    const port = viewport.getBoundingClientRect(), box = canvasBox();
    viewport.scrollLeft = box.left + fx * box.width - (x - port.left);
    viewport.scrollTop = box.top + fy * box.height - (y - port.top);
    showHud();
    refreshView();
  }
  function stepZoom(direction, anchor) {
    const current = zoomLevel(), fit = fitZoom();
    if (direction > 0) {
      setZoom(ZOOM_STEPS.find(step => step > current * 1.001) ?? MAX_ZOOM, anchor);
      return;
    }
    const lower = [...ZOOM_STEPS].reverse().find(step => step < current / 1.001);
    setZoom(lower === undefined || lower <= fit * 1.001 ? null : lower, anchor);
  }
  function refreshZoomControls() {
    const live = active(session) && !canvas.hidden && !!remoteRect();
    const level = live ? zoomLevel() : 1, zoomLabel = $("screen-zoom-level");
    $("screen-zoom-out").disabled = !live || view.zoom === null;
    $("screen-zoom-in").disabled = !live || level >= MAX_ZOOM * 0.999;
    zoomLabel.disabled = !live;
    zoomLabel.textContent = !live || view.zoom === null ? "Fit" : percent(level);
    zoomLabel.title = !live ? "Zoom" : view.zoom === null
      ? `Fits the window at ${percent(level)} of actual size. Click for actual size.`
      : "Click to fit the window.";
    $("screen-minimap-toggle").setAttribute("aria-pressed", String(prefs.minimap));
  }
  function refreshView() {
    if (viewFrame) return;
    viewFrame = requestAnimationFrame(() => {
      viewFrame = 0;
      refreshZoomControls();
      refreshPans();
      refreshMinimap();
      placeCursor();
    });
  }
  function scrollRoom() {
    return {
      left: viewport.scrollLeft > 0.5,
      right: viewport.scrollLeft < viewport.scrollWidth - viewport.clientWidth - 0.5,
      up: viewport.scrollTop > 0.5,
      down: viewport.scrollTop < viewport.scrollHeight - viewport.clientHeight - 0.5
    };
  }
  function refreshPans() {
    const room = scrollRoom(), live = active(session) && !canvas.hidden;
    for (const button of stage.querySelectorAll(".screen-pan")) button.hidden = !live || !room[button.dataset.pan];
  }
  function stopMotion() {
    if (glide) cancelAnimationFrame(glide);
    glide = null;
    if (hold) {
      clearTimeout(hold.timer);
      cancelAnimationFrame(hold.frame);
      hold = null;
    }
  }
  function glideTo(left, top) {
    stopMotion();
    const to = {
      left: clamp(left, 0, viewport.scrollWidth - viewport.clientWidth),
      top: clamp(top, 0, viewport.scrollHeight - viewport.clientHeight)
    };
    const from = {left: viewport.scrollLeft, top: viewport.scrollTop}, started = performance.now();
    if (reducedMotion()) { viewport.scrollLeft = to.left; viewport.scrollTop = to.top; return; }
    const step = now => {
      const t = Math.min(1, (now - started) / 280), eased = 1 - (1 - t) ** 3;
      viewport.scrollLeft = from.left + (to.left - from.left) * eased;
      viewport.scrollTop = from.top + (to.top - from.top) * eased;
      glide = t < 1 ? requestAnimationFrame(step) : null;
    };
    glide = requestAnimationFrame(step);
  }
  function panStep(direction) {
    if (typingView) typingView.manual = true;
    const [dx, dy] = PAN[direction];
    glideTo(viewport.scrollLeft + dx * viewport.clientWidth * 0.45, viewport.scrollTop + dy * viewport.clientHeight * 0.45);
  }
  function holdPan(h) {
    let last = performance.now();
    const tick = now => {
      if (hold !== h) return;
      // Starts gently and speeds up the longer the arrow is held.
      const speed = Math.min(2600, 700 + 1500 * (now - h.started) / 1000), dt = Math.min(0.05, (now - last) / 1000);
      last = now;
      viewport.scrollLeft += h.dx * speed * dt;
      viewport.scrollTop += h.dy * speed * dt;
      if (!scrollRoom()[h.direction]) { hold = null; return; }
      h.frame = requestAnimationFrame(tick);
    };
    h.moving = true;
    h.frame = requestAnimationFrame(tick);
  }
  function endHold(completed) {
    const h = hold;
    if (!h) return;
    hold = null;
    clearTimeout(h.timer);
    cancelAnimationFrame(h.frame);
    if (completed && !h.moving) panStep(h.direction);
  }
  function minimapSize(rect) {
    // On a phone the map takes at most a third of the view.
    const wide = Math.min(fullscreen() ? 260 : 210, viewport.clientWidth * 0.34);
    const tall = Math.min(fullscreen() ? 190 : 150, viewport.clientHeight * 0.3);
    const scale = Math.min(wide / rect.width, tall / rect.height);
    return {width: Math.max(48, Math.round(rect.width * scale)), height: Math.max(36, Math.round(rect.height * scale))};
  }
  function refreshMinimap() {
    const rect = remoteRect();
    const show = !!rect && prefs.minimap && view.zoom !== null && active(session) && !canvas.hidden;
    const appeared = show && minimap.hidden;
    minimap.hidden = !show;
    if (!show) return;
    const size = minimapSize(rect), key = `${size.width}x${size.height}@${ratio()}`;
    if (minimap.dataset.size !== key || appeared) {
      minimap.dataset.size = key;
      minimapCanvas.width = Math.round(size.width * ratio());
      minimapCanvas.height = Math.round(size.height * ratio());
      minimapCanvas.style.width = `${size.width}px`;
      minimapCanvas.style.height = `${size.height}px`;
      drawMinimap(true);
    }
    const box = canvas.getBoundingClientRect(), port = viewport.getBoundingClientRect();
    const x0 = clamp((port.left - box.left) / box.width, 0, 1), x1 = clamp((port.right - box.left) / box.width, 0, 1);
    const y0 = clamp((port.top - box.top) / box.height, 0, 1), y1 = clamp((port.bottom - box.top) / box.height, 0, 1);
    minimapView.style.left = `${x0 * size.width}px`;
    minimapView.style.top = `${y0 * size.height}px`;
    minimapView.style.width = `${Math.max(4, (x1 - x0) * size.width)}px`;
    minimapView.style.height = `${Math.max(4, (y1 - y0) * size.height)}px`;
  }
  // The thumbnail is copied from the picture already on this page, a few times a second at most.
  function drawMinimap(now) {
    if (minimap.hidden || canvas.hidden) return;
    const wait = 250 - (performance.now() - minimapAt);
    if (!now && wait > 0) {
      if (!minimapTimer) minimapTimer = setTimeout(() => { minimapTimer = null; drawMinimap(true); }, wait);
      return;
    }
    minimapAt = performance.now();
    const width = minimapCanvas.width, height = minimapCanvas.height;
    minimapContext.imageSmoothingQuality = "medium";
    minimapContext.drawImage(canvas, 0, 0, width, height);
    const s = session, rect = remoteRect(s);
    if (s?.display !== 0 || !rect) return;
    minimapContext.strokeStyle = "#8ef0c880";
    minimapContext.lineWidth = Math.max(1, ratio());
    for (const display of s.displays) {
      minimapContext.strokeRect(
        (display.left - rect.left) / rect.width * width + 0.5, (display.top - rect.top) / rect.height * height + 0.5,
        display.width / rect.width * width - 1, display.height / rect.height * height - 1);
    }
  }
  function setMinimap(on) {
    prefs.minimap = on;
    store("minimap", on);
    if (on && view.zoom === null && active(session)) toast("The minimap appears while you're zoomed in.");
    refreshZoomControls();
    refreshView();
  }
  function placeCursor() {
    pointerButtons();
    const s = session, data = s?.cursor;
    const local = controlling() && s.pointerInside;
    canvas.style.cursor = local && data?.visible ? data.shape || "default" : "";
    canvas.classList.toggle("grab", active(s) && !controlling() && view.zoom !== null && !panDrag);
    canvas.classList.toggle("grabbing", !!panDrag);
    minimapCursor.hidden = minimap.hidden || !data?.visible;
    if (!minimapCursor.hidden) {
      minimapCursor.style.left = `${(data.x + 0.5) / canvas.width * 100}%`;
      minimapCursor.style.top = `${(data.y + 0.5) / canvas.height * 100}%`;
    }
    if (!s || !data || !data.visible || canvas.hidden || local) { pointer.hidden = true; return; }
    const box = canvas.getBoundingClientRect(), area = stage.getBoundingClientRect(), port = viewport.getBoundingClientRect();
    const x = box.left + (data.x + 0.5) * box.width / canvas.width, y = box.top + (data.y + 0.5) * box.height / canvas.height;
    if (x < port.left || x >= port.right || y < port.top || y >= port.bottom) { pointer.hidden = true; return; }
    pointer.style.transform = `translate(${Math.round(x - area.left)}px, ${Math.round(y - area.top)}px)`;
    pointer.hidden = false;
  }
  function requestResize() {
    layout();
    clearTimeout(resizeTimer);
    resizeTimer = setTimeout(() => { layout(); syncStream(false); }, 200);
  }

  // ---- full screen ---------------------------------------------------------------------------
  function reveal(show) {
    clearTimeout(revealTimer);
    clearTimeout(hideTimer);
    revealTimer = hideTimer = null;
    revealed = show;
    panel.classList.toggle("revealed", show);
    $("screen-bar-handle").hidden = !panel.classList.contains("autohide") || show;
  }
  function scheduleHide(ms) {
    clearTimeout(hideTimer);
    hideDue = performance.now() + ms;
    hideTimer = setTimeout(() => {
      hideTimer = null;
      if (panel.classList.contains("autohide") && !bar.matches(":hover") && !bar.querySelector("details[open]")) reveal(false);
    }, ms);
  }
  function applyChrome() {
    const full = fullscreen(), auto = full && prefs.autohide;
    panel.classList.toggle("autohide", auto);
    if (!auto) reveal(false);
    $("screen-bar-handle").hidden = !auto || revealed;
    const autohide = $("screen-autohide");
    autohide.hidden = !full;
    autohide.setAttribute("aria-pressed", String(prefs.autohide));
    autohide.querySelector("span").textContent = prefs.autohide ? "Pin toolbar" : "Hover to hide";
    autohide.title = prefs.autohide
      ? "Keep the toolbar on screen"
      : "Hide the toolbar until the pointer touches the top edge of the screen";
    $("screen-fullscreen").querySelector("span").textContent = full ? "Exit full screen" : "Full screen";
    controls();
  }
  async function enterFullscreen() {
    pageScroll = window.scrollY;
    const request = panel.requestFullscreen || panel.webkitRequestFullscreen;
    let entered = false;
    if (request && (document.fullscreenEnabled || document.webkitFullscreenEnabled)) {
      try {
        await request.call(panel, {navigationUI: "hide"});
        entered = true;
      } catch {}
    }
    if (!entered) {
      maximize(true);
      return;
    }
    try { await navigator.keyboard?.lock?.(); } catch {}
    if (controlling() && lastPointer !== "touch") focusKeyboard();
  }
  function exitFullscreen() {
    if (panel.classList.contains("maximized")) {
      maximize(false);
      return;
    }
    const exit = document.exitFullscreen || document.webkitExitFullscreen;
    if (fullscreenElement() && exit) void Promise.resolve(exit.call(document)).catch(error => toast(error.message));
  }
  function maximize(on) {
    panel.classList.toggle("maximized", on);
    document.documentElement.classList.toggle("screen-maximized", on);
    fitVisualViewport();
    chromeChanged();
  }
  // Keep the last click in remote fractions: the stream resolution changes when we zoom.
  function rememberClick(p) {
    if (relay) session.lastClick = {fx: (p.x + 0.5) / canvas.width, fy: (p.y + 0.5) / canvas.height};
  }
  function startTypingView() {
    const box = canvasBox();
    const p = session.cursor;
    const target = session.lastClick ?? session.pad ?? (p?.visible && p.epoch === session.epoch
      ? {fx: (p.x + 0.5) / canvas.width, fy: (p.y + 0.5) / canvas.height}
      : {fx: 0.5, fy: 0.5});
    typingView = {
      zoom: view.zoom, scroll: window.scrollY,
      fx: (viewport.scrollLeft + viewport.clientWidth / 2 - box.left) / box.width,
      fy: (viewport.scrollTop + viewport.clientHeight / 2 - box.top) / box.height,
      target
    };
    panel.classList.add("typing");
  }
  function endTypingView() {
    const saved = typingView;
    typingView = null;
    panel.classList.remove("typing");
    fitVisualViewport();
    if (!fullscreen()) window.scrollTo(0, saved.scroll);
    if (!saved.manual) {
      view.zoom = saved.zoom;
      layout();
      centerOn(saved.fx, saved.fy, false);
      syncStream(true);
    }
  }
  function fitVisualViewport() {
    const visual = window.visualViewport;
    if (typingView && visual) {
      // Android Back can dismiss the keyboard without blurring the textarea.
      if (window.innerHeight - visual.height > 100) typingView.occluded = true;
      else if (typingView.occluded) { showSoftKeys(false); return; }
    }
    // Native fullscreen forces the panel to fill the layout viewport, even over inline styles.
    const native = typingView && fullscreenElement() === panel && visual;
    panel.style.paddingTop = native ? `${visual.offsetTop}px` : "";
    panel.style.paddingBottom = native ? `${Math.max(0, innerHeight - visual.height - visual.offsetTop)}px` : "";
    if (native || (!panel.classList.contains("maximized") && !typingView) || !visual) {
      panel.style.removeProperty("top");
      panel.style.removeProperty("height");
    } else {
      panel.style.top = `${Math.round(visual.offsetTop)}px`;
      panel.style.height = `${Math.round(visual.height)}px`;
    }
    if (typingView && !typingView.manual) {
      const size = `${viewport.clientWidth}x${viewport.clientHeight}`;
      if (typingView.size === size) return;
      typingView.size = size;
      view.zoom = Math.max(typingView.zoom ?? 0, Math.min(MAX_ZOOM, ratio()));
      layout();
      centerOn(typingView.target.fx, typingView.target.fy, false);
      syncStream(true);
    }
  }
  function chromeChanged() {
    const full = fullscreen();
    if (typingView) fitVisualViewport();
    if (!full) navigator.keyboard?.unlock?.();
    // Phones scroll the page to the top while the panel is full screen; put it back as it was.
    if (!full && pageScroll !== null) {
      const top = pageScroll;
      pageScroll = null;
      requestAnimationFrame(() => window.scrollTo(0, top));
    }
    applyChrome();
    if (full && prefs.autohide) {
      reveal(true);
      scheduleHide(1500);
    }
    requestResize();
  }
  function setAutohide(on) {
    prefs.autohide = on;
    store("autohide", on);
    applyChrome();
    if (on && fullscreen()) {
      reveal(true);
      scheduleHide(1500);
    }
  }

  // ---- mouse ---------------------------------------------------------------------------------
  function pointAt(clientX, clientY) {
    const box = canvas.getBoundingClientRect();
    const x = Math.floor((clientX - box.left) * canvas.width / box.width);
    const y = Math.floor((clientY - box.top) * canvas.height / box.height);
    return {x: Math.max(0, Math.min(canvas.width - 1, x)), y: Math.max(0, Math.min(canvas.height - 1, y))};
  }
  const point = event => pointAt(event.clientX, event.clientY);
  function focusKeyboard() {
    keyboard.focus({preventScroll: true});
    canvas.classList.add("focused");
  }
  // Buttons and moves both come from pointer events, whose fractional coordinates map to the same
  // stream pixel; a second button pressed while one is held arrives as a pointermove.
  const BUTTON_MASKS = [1, 4, 2, 8, 16];
  function pressButton(event, down) {
    const s = session, button = BUTTONS[event.button];
    if (!button || s.buttons.has(button) === down) return;
    if (down && button === "left") rememberClick(point(event));
    if (down) setAim(point(event));
    (down ? s.buttons.add : s.buttons.delete).call(s.buttons, button);
    send({t: down ? "down" : "up", b: button, ...point(event)});
  }
  canvas.addEventListener("pointerdown", event => {
    if (!active(session) || event.pointerType === "touch") return;
    event.preventDefault();
    if (!controlling()) {
      // View only: dragging the picture pans it.
      if (view.zoom === null || event.button !== 0) return;
      try { canvas.setPointerCapture(event.pointerId); } catch {}
      stopMotion();
      panDrag = {x: event.clientX, y: event.clientY, left: viewport.scrollLeft, top: viewport.scrollTop};
      placeCursor();
      return;
    }
    focusKeyboard();
    try { canvas.setPointerCapture(event.pointerId); } catch {}
    pressButton(event, true);
  });
  canvas.addEventListener("pointerup", event => {
    if (!active(session) || event.pointerType === "touch") return;
    event.preventDefault();
    if (panDrag) { panDrag = null; placeCursor(); return; }
    if (controlling()) pressButton(event, false);
  });
  canvas.addEventListener("pointermove", event => {
    if (event.pointerType === "touch") return;
    if (panDrag) {
      viewport.scrollLeft = panDrag.left - (event.clientX - panDrag.x);
      viewport.scrollTop = panDrag.top - (event.clientY - panDrag.y);
      return;
    }
    if (!controlling()) return;
    send({t: "move", ...point(event)});
    restAim(event);
    if (event.button > -1 && BUTTONS[event.button]) pressButton(event, (event.buttons & BUTTON_MASKS[event.button]) !== 0);
  });
  canvas.addEventListener("lostpointercapture", () => { if (panDrag) { panDrag = null; placeCursor(); } });
  canvas.addEventListener("pointercancel", event => {
    if (event.pointerType !== "touch" && active(session) && session.buttons.size) releaseRemote();
  });
  canvas.addEventListener("pointerenter", event => {
    if (session && event.pointerType !== "touch") { session.pointerInside = true; placeCursor(); }
  });
  canvas.addEventListener("pointerleave", event => {
    if (event.pointerType !== "touch") clearTimeout(aimTimer);
    if (session && event.pointerType !== "touch") { session.pointerInside = false; placeCursor(); }
  });
  for (const name of ["mousedown", "mouseup", "contextmenu", "auxclick", "dblclick", "dragstart", "selectstart"]) {
    canvas.addEventListener(name, event => { if (active(session)) event.preventDefault(); });
  }
  canvas.addEventListener("wheel", event => {
    if (active(session) && !controlling() && event.ctrlKey) {
      // View only: Ctrl+wheel (or a pinch) zooms at the pointer; a plain wheel scrolls the view.
      event.preventDefault();
      wheelZoom += event.deltaY * (event.deltaMode === 1 ? 33 : event.deltaMode === 2 ? 300 : 1);
      if (Math.abs(wheelZoom) >= 60) {
        stepZoom(wheelZoom < 0 ? 1 : -1, {x: event.clientX, y: event.clientY});
        wheelZoom = 0;
      }
      return;
    }
    if (!controlling()) return;
    event.preventDefault();
    const at = point(event);
    setAim(at);
    forwardWheel(event, at);
  }, {passive: false});
  function forwardWheel(event, at) {
    const scale = event.deltaMode === 1 ? 40 : event.deltaMode === 2 ? 360 : 1.2;
    const wheel = session.wheel;
    wheel.x += event.deltaX * scale;
    wheel.y += event.deltaY * scale;
    const dx = Math.trunc(wheel.x), dy = Math.trunc(wheel.y);
    if (!dx && !dy) return;
    wheel.x -= dx;
    wheel.y -= dy;
    send({t: "wheel", dx: clampWheel(dx), dy: clampWheel(dy), ...at});
  }

  // ---- scroll pad ----------------------------------------------------------------------------
  // Real wheel input for the remote window under the pointer, without aiming at a scrollbar.
  // Windows gives a wheel event to the window under the pointer, so each event carries the
  // remote point to aim at; it never scrolls this page. The aim is where the user last clicked,
  // touched, scrolled, or let the pointer rest, because a mouse must cross the screen to reach the
  // pad and would otherwise leave the remote pointer over whatever it passed last.
  const SCROLL_STEP = 240, SCROLL_HOLD_MS = 350, SCROLL_TICK_MS = 40, AIM_REST_MS = 200;
  const SCROLL_KEY_SPEED = [1000, 4800], SCROLL_STICK_SPEED = 4800, STICK_REACH = 36, STICK_DEAD = 5, STICK_SHOWN = 10;
  const SCROLL_DIRECTIONS = {up: [0, -1], down: [0, 1], left: [-1, 0], right: [1, 0]};
  const canScroll = () => controlling() && session.phase === "live";
  function setAim(p) {
    if (session) session.aim = {fx: (p.x + 0.5) / canvas.width, fy: (p.y + 0.5) / canvas.height};
  }
  function restAim(event) {
    clearTimeout(aimTimer);
    const {clientX, clientY} = event;
    aimTimer = setTimeout(() => { if (controlling()) setAim(pointAt(clientX, clientY)); }, AIM_REST_MS);
  }
  // Without a click or a resting pointer yet, the aim is the remote pointer, pinned so that repeated
  // scrolling does not creep when the remote reports its position back in slightly coarser pixels.
  function remoteAim(s) {
    if (!s.aim) {
      const data = s.cursor;
      if (data?.visible && data.epoch === s.epoch) {
        setAim({x: clamp(data.x, 0, canvas.width - 1), y: clamp(data.y, 0, canvas.height - 1)});
      } else {
        const port = viewport.getBoundingClientRect();
        setAim(pointAt(port.left + port.width / 2, port.top + port.height / 2));
      }
    }
    return {
      x: clamp(Math.floor(s.aim.fx * canvas.width), 0, canvas.width - 1),
      y: clamp(Math.floor(s.aim.fy * canvas.height), 0, canvas.height - 1)
    };
  }
  function wheelAt(dx, dy) {
    if (!canScroll() || (!dx && !dy)) return;
    send({t: "wheel", dx: clampWheel(dx), dy: clampWheel(dy), ...remoteAim(session)});
  }
  function stopScroll(pointerId) {
    if (!scrolling || (pointerId !== undefined && scrolling.pointerId !== pointerId)) return;
    clearInterval(scrolling.timer);
    scrolling = null;
    if (stick) {
      stick = null;
      scrollStick.classList.remove("dragging");
      scrollStick.firstElementChild.style.transform = "";
    }
  }
  // Keeps scrolling at the speed `velocity` reports (wheel units per second) until stopScroll.
  function runScroll(velocity, pointerId) {
    stopScroll();
    const motion = {x: 0, y: 0, last: performance.now(), timer: 0, pointerId};
    motion.timer = setInterval(() => {
      if (!canScroll()) { stopScroll(); return; }
      const now = performance.now(), dt = Math.min(0.2, (now - motion.last) / 1000), [vx, vy] = velocity(now);
      motion.last = now;
      motion.x += vx * dt;
      motion.y += vy * dt;
      const dx = Math.trunc(motion.x), dy = Math.trunc(motion.y);
      motion.x -= dx;
      motion.y -= dy;
      wheelAt(dx, dy);
    }, SCROLL_TICK_MS);
    scrolling = motion;
  }
  function refreshScroll() {
    const live = active(session) && !canvas.hidden, on = canScroll();
    scrollPad.hidden = !live || !prefs.scroll;
    scrollPad.title = live && !on
      ? viewOnly() ? "View only: turn it off to scroll the remote window." : "Waiting for the remote screen."
      : "";
    for (const button of scrollPad.querySelectorAll("button")) button.disabled = !on;
    $("screen-scroll-toggle").setAttribute("aria-pressed", String(prefs.scroll));
    if (!on) stopScroll();
  }
  for (const button of scrollPad.querySelectorAll("[data-scroll]")) {
    const [ux, uy] = SCROLL_DIRECTIONS[button.dataset.scroll];
    button.addEventListener("pointerdown", event => {
      if (event.button !== 0 || !canScroll()) return;
      event.preventDefault();
      try { button.setPointerCapture(event.pointerId); } catch {}
      wheelAt(ux * SCROLL_STEP, uy * SCROLL_STEP);
      // A click is one step; holding keeps going, starting gently and speeding up.
      const begun = performance.now() + SCROLL_HOLD_MS, [slow, fast] = SCROLL_KEY_SPEED;
      runScroll(now => {
        const speed = now < begun ? 0 : Math.min(fast, slow + (now - begun) * 2.2);
        return [ux * speed, uy * speed];
      }, event.pointerId);
    });
    for (const name of ["pointerup", "pointercancel", "lostpointercapture"]) {
      button.addEventListener(name, event => stopScroll(event.pointerId));
    }
    button.addEventListener("click", event => { if (event.detail === 0) wheelAt(ux * SCROLL_STEP, uy * SCROLL_STEP); });
  }
  // The stick scrolls faster the further it is dragged from where it was grabbed, in any direction.
  function stickVelocity() {
    let {x, y} = stick;
    const reach = Math.hypot(x, y);
    if (reach <= STICK_DEAD) return [0, 0];
    // A nearly straight drag stays on its axis instead of drifting sideways.
    if (Math.abs(y) < Math.abs(x) * 0.35) y = 0;
    else if (Math.abs(x) < Math.abs(y) * 0.35) x = 0;
    const along = Math.hypot(x, y), force = clamp((reach - STICK_DEAD) / (STICK_REACH - STICK_DEAD), 0, 1) ** 1.7;
    return [x / along * force * SCROLL_STICK_SPEED, y / along * force * SCROLL_STICK_SPEED];
  }
  scrollStick.addEventListener("pointerdown", event => {
    if (event.button !== 0 || !canScroll()) return;
    event.preventDefault();
    try { scrollStick.setPointerCapture(event.pointerId); } catch {}
    runScroll(() => (stick ? stickVelocity() : [0, 0]), event.pointerId);
    stick = {x0: event.clientX, y0: event.clientY, x: 0, y: 0};
    scrollStick.classList.add("dragging");
  });
  scrollStick.addEventListener("pointermove", event => {
    if (!stick || scrolling?.pointerId !== event.pointerId) return;
    stick.x = event.clientX - stick.x0;
    stick.y = event.clientY - stick.y0;
    const reach = Math.hypot(stick.x, stick.y), shown = Math.min(STICK_SHOWN, reach * STICK_SHOWN / STICK_REACH);
    scrollStick.firstElementChild.style.transform = reach
      ? `translate(${stick.x / reach * shown}px, ${stick.y / reach * shown}px)` : "";
  });
  for (const name of ["pointerup", "pointercancel", "lostpointercapture"]) {
    scrollStick.addEventListener(name, event => stopScroll(event.pointerId));
  }
  scrollStick.addEventListener("keydown", event => {
    const direction = {ArrowUp: "up", ArrowDown: "down", ArrowLeft: "left", ArrowRight: "right"}[event.key];
    if (!direction || event.altKey || event.ctrlKey || event.metaKey) return;
    event.preventDefault();
    const [ux, uy] = SCROLL_DIRECTIONS[direction];
    wheelAt(ux * SCROLL_STEP, uy * SCROLL_STEP);
  });
  // The wheel or a trackpad over the pad scrolls the remote window, not this page.
  scrollPad.addEventListener("wheel", event => {
    if (!active(session)) return;
    event.preventDefault();
    if (canScroll()) forwardWheel(event, remoteAim(session));
  }, {passive: false});
  $("screen-scroll-toggle").addEventListener("click", () => {
    prefs.scroll = !prefs.scroll;
    store("scroll", prefs.scroll);
    refreshScroll();
  });
  for (const name of ["pointerup", "pointercancel"]) window.addEventListener(name, event => stopScroll(event.pointerId));

  // ---- touch ---------------------------------------------------------------------------------
  // Touchpad mode (the default) drives the remote pointer like a laptop touchpad: drag to move
  // it, tap to click, tap and then touch again and drag to drag, tap with two fingers to
  // right-click, and drag with two to scroll. Direct touch clicks where the finger is.
  // Hold to right-click in Direct touch or on the site's touchpad. Pinch zooms in both.
  const TAP_MS = 260, TAP_SLOP = 9, DOUBLE_TAP_MS = 330, LONG_PRESS_MS = relay ? 430 : 550, PINCH_SLOP = 14;
  const CONTACT_SLOP = relay ? 15 : TAP_SLOP;
  const WHEEL_PER_PX = 2.4, FOLLOW_MARGIN = 0.12;
  const fingers = () => [...touches.values()];
  function midpoint() {
    const [a, b] = fingers();
    return {x: (a.x + b.x) / 2, y: (a.y + b.y) / 2, d: Math.hypot(a.x - b.x, a.y - b.y)};
  }
  function insideCanvas(x, y) {
    const box = canvas.getBoundingClientRect(), port = viewport.getBoundingClientRect();
    return x >= Math.max(box.left, port.left) && x < Math.min(box.right, port.right) &&
      y >= Math.max(box.top, port.top) && y < Math.min(box.bottom, port.bottom);
  }
  function padPoint(s) {
    if (!s.pad) {
      const data = s.cursor;
      if (data?.visible && data.epoch === s.epoch) {
        s.pad = {fx: (data.x + 0.5) / canvas.width, fy: (data.y + 0.5) / canvas.height};
      } else {
        const box = canvas.getBoundingClientRect(), port = viewport.getBoundingClientRect();
        s.pad = {
          fx: clamp((port.left + port.width / 2 - box.left) / box.width, 0, 1),
          fy: clamp((port.top + port.height / 2 - box.top) / box.height, 0, 1)
        };
      }
    }
    return {
      x: clamp(Math.floor(s.pad.fx * canvas.width), 0, canvas.width - 1),
      y: clamp(Math.floor(s.pad.fy * canvas.height), 0, canvas.height - 1)
    };
  }
  function movePad(s, dx, dy, dt) {
    padPoint(s);
    // Slow strokes move the pointer as far as the finger moved; quick flicks travel further.
    const speed = Math.hypot(dx, dy) / Math.max(1, dt), gain = 1 + Math.min(1.6, Math.max(0, speed - 0.25) * 1.4);
    const box = canvas.getBoundingClientRect();
    s.pad.fx = clamp(s.pad.fx + dx * gain / box.width, 0, 1);
    s.pad.fy = clamp(s.pad.fy + dy * gain / box.height, 0, 1);
    const p = padPoint(s);
    send({t: "move", ...p});
    setAim(p);
    s.cursor = {...(s.cursor || {shape: "default"}), x: p.x, y: p.y, visible: true, epoch: s.epoch};
    followPointer(p);
    placeCursor();
  }
  // While zoomed in, the view follows the pointer so it never leaves the screen.
  function followPointer(p) {
    if (view.zoom === null) return;
    const box = canvas.getBoundingClientRect(), port = viewport.getBoundingClientRect();
    const x = box.left + (p.x + 0.5) * box.width / canvas.width, y = box.top + (p.y + 0.5) * box.height / canvas.height;
    const mx = port.width * FOLLOW_MARGIN, my = port.height * FOLLOW_MARGIN;
    if (x < port.left + mx) viewport.scrollLeft -= port.left + mx - x;
    else if (x > port.right - mx) viewport.scrollLeft += x - (port.right - mx);
    if (y < port.top + my) viewport.scrollTop -= port.top + my - y;
    else if (y > port.bottom - my) viewport.scrollTop += y - (port.bottom - my);
  }
  function clickAt(p, button = "left") {
    if (button === "left") rememberClick(p);
    setAim(p);
    send({t: "move", ...p});
    send({t: "down", b: button, ...p});
    send({t: "up", b: button, ...p});
  }
  function clickPointer(button, count) {
    if (!canClickPointer() || touches.size || session.buttons.size) return;
    lastTap = null;
    const p = padPoint(session);
    for (let i = 0; i < count; i++) clickAt(p, button);
  }
  $("screen-right-click")?.addEventListener("click", () => clickPointer("right", 1));
  $("screen-double-click")?.addEventListener("click", () => clickPointer("left", 2));
  function toggleZoomAt(x, y) {
    if (view.zoom !== null) { setZoom(null, {x, y}); return; }
    const fit = fitZoom();
    setZoom(fit < 1 ? 1 : ZOOM_STEPS.find(step => step > fit * 1.001) ?? MAX_ZOOM, {x, y});
  }
  function beginOne(now) {
    const finger = fingers()[0];
    const tapped = lastTap && now - lastTap.at < DOUBLE_TAP_MS &&
      Math.hypot(finger.x - lastTap.x, finger.y - lastTap.y) < 40;
    if (!controlling()) {
      gesture = {fingers: 1, kind: "pan", left: viewport.scrollLeft, top: viewport.scrollTop, moved: false, tapped};
    } else if (prefs.direct) {
      gesture = {
        fingers: 1, kind: "direct", moved: false, pressed: false, inside: insideCanvas(finger.x, finger.y),
        timer: setTimeout(longPress, LONG_PRESS_MS)
      };
    } else {
      gesture = {fingers: 1, kind: "pad", moved: false, dragging: false, tapped,
        timer: relay ? setTimeout(longPress, LONG_PRESS_MS) : null};
    }
  }
  function moveOne(finger, dx, dy, dt) {
    const s = session, travel = Math.hypot(finger.x - finger.x0, finger.y - finger.y0);
    if (gesture.kind === "pan") {
      gesture.moved = gesture.moved || travel > TAP_SLOP;
      viewport.scrollLeft = gesture.left - (finger.x - finger.x0);
      viewport.scrollTop = gesture.top - (finger.y - finger.y0);
      return;
    }
    if (gesture.long || (!gesture.moved && travel <= CONTACT_SLOP)) return;
    clearTimeout(gesture.timer);
    if (gesture.kind === "pad") {
      if (!gesture.moved) {
        if (gesture.tapped) {
          const p = padPoint(s);
          send({t: "move", ...p});
          send({t: "down", b: "left", ...p});
          s.buttons.add("left");
          gesture.dragging = true;
        }
        gesture.moved = true;
        // The stroke counts from where the finger landed, not from where it left the tap slop.
        movePad(s, finger.x - finger.x0, finger.y - finger.y0, performance.now() - finger.at);
        return;
      }
      movePad(s, dx, dy, dt);
      return;
    }
    if (gesture.kind !== "direct") return;
    if (!gesture.moved && gesture.inside) {
      const start = pointAt(finger.x0, finger.y0);
      setAim(start);
      send({t: "move", ...start});
      send({t: "down", b: "left", ...start});
      s.buttons.add("left");
      gesture.pressed = true;
    }
    gesture.moved = true;
    if (gesture.pressed) send({t: "move", ...pointAt(finger.x, finger.y)});
  }
  function endOne(finger, now, cancelled) {
    clearTimeout(gesture.timer);
    const s = session, tap = !cancelled && !gesture.long && !gesture.moved && now - finger.at < TAP_MS;
    const remember = () => { lastTap = {at: now, x: finger.x, y: finger.y}; };
    if (gesture.kind === "pan") {
      if (tap && gesture.tapped) { lastTap = null; toggleZoomAt(finger.x, finger.y); }
      else if (tap) remember();
      return;
    }
    if (gesture.kind === "pad") {
      if (gesture.dragging) {
        send({t: "up", b: "left", ...padPoint(s)});
        s.buttons.delete("left");
        lastTap = null;
      } else if (tap) {
        clickAt(padPoint(s));
        remember();
      } else {
        lastTap = null;
      }
      return;
    }
    if (gesture.pressed) {
      send({t: "up", b: "left", ...pointAt(finger.x, finger.y)});
      s.buttons.delete("left");
    } else if (tap && gesture.inside && !gesture.long) {
      clickAt(pointAt(finger.x, finger.y));
    }
  }
  function longPress() {
    if (gesture?.fingers !== 1 || gesture.long || gesture.moved || touches.size !== 1 || !controlling() || session.phase !== "live") return;
    if (gesture.kind === "direct" && !gesture.inside) return;
    clearTimeout(gesture.timer);
    gesture.long = true;
    const finger = fingers()[0];
    clickAt(gesture.kind === "pad" ? padPoint(session) : pointAt(finger.x0, finger.y0), "right");
    navigator.vibrate?.(12);
  }
  // A second finger ends whatever the first one started, without leaving a button held.
  function releaseOne() {
    const s = session;
    if (gesture?.fingers !== 1) return;
    clearTimeout(gesture.timer);
    if ((gesture.dragging || gesture.pressed) && s.buttons.has("left")) {
      const finger = fingers()[0];
      send({t: "up", b: "left", ...(gesture.kind === "pad" ? padPoint(s) : pointAt(finger.x, finger.y))});
      s.buttons.delete("left");
    }
  }
  function beginTwo(now) {
    const held = gesture?.long;
    releaseOne();
    if (held) { gesture = {fingers: 0}; return; }
    const m = midpoint(), box = canvas.getBoundingClientRect();
    gesture = {
      fingers: 2, kind: null, at: now, d0: m.d, x0: m.x, y0: m.y, x: m.x, y: m.y, zoom0: zoomLevel(),
      fx: clamp((m.x - box.left) / box.width, 0, 1), fy: clamp((m.y - box.top) / box.height, 0, 1), wheel: {x: 0, y: 0}
    };
  }
  function moveTwo() {
    const s = session, m = midpoint(), dx = m.x - gesture.x, dy = m.y - gesture.y;
    gesture.x = m.x;
    gesture.y = m.y;
    if (!gesture.kind) {
      if (Math.abs(m.d - gesture.d0) > PINCH_SLOP) gesture.kind = "pinch";
      else if (Math.hypot(m.x - gesture.x0, m.y - gesture.y0) > CONTACT_SLOP) gesture.kind = controlling() ? "scroll" : "pinch";
      else return;
    }
    if (gesture.kind === "pinch") {
      pinchZoom(gesture.zoom0 * m.d / Math.max(1, gesture.d0), gesture.fx, gesture.fy, m.x, m.y);
      return;
    }
    // The remote content follows the fingers, as it does when scrolling a phone.
    const wheel = gesture.wheel;
    wheel.x -= dx * WHEEL_PER_PX;
    wheel.y -= dy * WHEEL_PER_PX;
    const wx = Math.trunc(wheel.x), wy = Math.trunc(wheel.y);
    if (!wx && !wy) return;
    wheel.x -= wx;
    wheel.y -= wy;
    const at = prefs.direct ? pointAt(m.x, m.y) : padPoint(s);
    setAim(at);
    send({t: "wheel", dx: clampWheel(wx), dy: clampWheel(wy), ...at});
  }
  function endTwo(now, cancelled) {
    const s = session;
    if (!gesture.kind && !cancelled && controlling() && now - gesture.at < TAP_MS * 1.6) {
      clickAt(prefs.direct ? pointAt(gesture.x0, gesture.y0) : padPoint(s), "right");
    }
    if (gesture.kind === "pinch") syncStream(true);
    gesture = {fingers: 0};
    lastTap = null;
  }
  function endGesture() {
    clearTimeout(gesture?.timer);
    gesture = null;
    lastTap = null;
    touches.clear();
  }
  viewport.addEventListener("pointerdown", event => {
    if (event.pointerType !== "touch" || !active(session) || canvas.hidden) return;
    event.preventDefault();
    try { viewport.setPointerCapture(event.pointerId); } catch {}
    stopMotion();
    const now = performance.now();
    touches.set(event.pointerId, {x: event.clientX, y: event.clientY, x0: event.clientX, y0: event.clientY, at: now, last: now});
    if (touches.size === 1) beginOne(now);
    else if (touches.size === 2) beginTwo(now);
  });
  viewport.addEventListener("pointermove", event => {
    const finger = touches.get(event.pointerId);
    if (!finger) return;
    event.preventDefault();
    const now = performance.now(), dx = event.clientX - finger.x, dy = event.clientY - finger.y, dt = now - finger.last;
    finger.x = event.clientX;
    finger.y = event.clientY;
    finger.last = now;
    if (!gesture || !active(session)) return;
    if (gesture.fingers === 2 && touches.size >= 2) moveTwo();
    else if (gesture.fingers === 1) moveOne(finger, dx, dy, dt);
  });
  if (relay) viewport.addEventListener("contextmenu", event => {
    event.preventDefault();
    // Some phones recognize the hold and cancel the touch before our timer fires.
    if (gesture?.kind === "direct" || gesture?.kind === "pad") longPress();
  });
  for (const name of ["pointerup", "pointercancel", "lostpointercapture"]) {
    viewport.addEventListener(name, event => {
      const finger = touches.get(event.pointerId);
      if (!finger) return;
      touches.delete(event.pointerId);
      if (gesture && active(session)) {
        const now = performance.now(), cancelled = name !== "pointerup";
        if (gesture.fingers === 2 && touches.size === 1) endTwo(now, cancelled);
        else if (gesture.fingers === 1) endOne(finger, now, cancelled);
      }
      if (!touches.size) gesture = null;
    });
  }
  // Stop the browser from scrolling or zooming the page under a gesture (iOS needs touch events).
  for (const name of ["touchstart", "touchmove"]) {
    viewport.addEventListener(name, event => { if (active(session)) event.preventDefault(); }, {passive: false});
  }
  viewport.addEventListener("gesturestart", event => event.preventDefault());

  // ---- keyboard ------------------------------------------------------------------------------
  const isPaste = event => ((event.ctrlKey || event.metaKey) && !event.altKey && event.code === "KeyV") ||
    (event.shiftKey && event.code === "Insert");
  function syncLocks(event) {
    const locks = session.locks, update = {};
    if (/^Key[A-Z]$/.test(event.code)) {
      const caps = event.getModifierState("CapsLock");
      if (caps !== locks.caps) { locks.caps = caps; update.caps = caps; }
    }
    if (/^Numpad[0-9]$|^NumpadDecimal$/.test(event.code)) {
      const num = event.getModifierState("NumLock");
      if (num !== locks.num) { locks.num = num; update.num = num; }
    }
    if (Object.keys(update).length) send({t: "locks", ...update});
  }
  function releaseRemote() {
    if (relay) endGesture();
    stopScroll();
    const s = session;
    if (!active(s)) return;
    if (s.paste) { clearTimeout(s.paste.timer); s.paste = null; }
    s.pressed.clear();
    s.buttons.clear();
    send({t: "release"});
  }
  function pressPending(s) {
    if (!s?.paste) return;
    clearTimeout(s.paste.timer);
    const code = s.paste.code;
    s.paste = null;
    s.pressed.add(code);
    send({t: "key", code, down: true});
  }
  // Keys and text from the on-screen keyboard and the special-keys row. Sticky modifiers from
  // that row apply to the next key or character, then let go.
  const SENTINEL = " ";
  let composed = "";
  function pressKey(code, modifiers = []) {
    for (const modifier of modifiers) send({t: "key", code: modifier, down: true});
    send({t: "key", code, down: true});
    send({t: "key", code, down: false});
    for (const modifier of [...modifiers].reverse()) send({t: "key", code: modifier, down: false});
  }
  function tapKey(code) {
    pressKey(code, [...sticky]);
    clearSticky();
  }
  function charCode(char) {
    if (/^[a-z]$/i.test(char)) return `Key${char.toUpperCase()}`;
    if (/^[0-9]$/.test(char)) return `Digit${char}`;
    return CHAR_CODES[char] || null;
  }
  function typeText(text) {
    const code = sticky.size && [...text].length === 1 ? charCode(text) : null;
    if (code) { tapKey(code); return; }
    send({t: "text", s: text});
    clearSticky();
  }
  // Phone keyboards type most words as a composition; each change is typed straight away,
  // correcting what was already sent, so text appears on the remote machine as it is typed.
  function retype(text) {
    let same = 0;
    while (same < composed.length && same < text.length && composed[same] === text[same]) same += 1;
    for (let index = composed.length; index > same; index -= 1) pressKey("Backspace");
    if (text.length > same) typeText(text.slice(same));
    composed = text;
  }
  function resetKeyboard() {
    keyboard.value = softKeys ? SENTINEL : "";
    if (softKeys) keyboard.setSelectionRange(keyboard.value.length, keyboard.value.length);
  }
  function clearSticky() {
    sticky.clear();
    for (const button of panel.querySelectorAll("[data-mod]")) button.setAttribute("aria-pressed", "false");
  }
  function showSoftKeys(on) {
    if (on && relay && touchCapable && !typingView) startTypingView();
    softKeys = on;
    const row = $("screen-soft-keys");
    if (row) row.hidden = !on;
    $("screen-soft-keyboard")?.setAttribute("aria-pressed", String(on));
    composed = "";
    if (on) {
      resetKeyboard();
      focusKeyboard();
      if (typingView) fitVisualViewport();
    } else {
      clearSticky();
      if (document.activeElement === keyboard) keyboard.blur();
      keyboard.value = "";
      if (typingView) endTypingView();
    }
    requestResize();
  }
  keyboard.addEventListener("keydown", event => {
    if (!controlling()) return;
    if (event.isComposing || event.keyCode === 229) return;
    const code = event.code;
    if (!code) {
      if (NAMED_KEYS.has(event.key)) { event.preventDefault(); tapKey(event.key); }
      else if (event.key && event.key.length === 1) { event.preventDefault(); typeText(event.key); }
      return;
    }
    if (isPaste(event) && !event.repeat) {
      // Let the browser raise "paste" so the remote clipboard is updated before the key arrives.
      const s = session;
      s.paste = {code, timer: setTimeout(() => pressPending(s), 300)};
      return;
    }
    event.preventDefault();
    syncLocks(event);
    session.pressed.add(code);
    send({t: "key", code, down: true});
  });
  keyboard.addEventListener("keyup", event => {
    const s = session;
    if (!active(s) || !event.code) return;
    event.preventDefault();
    if (s.paste && s.paste.code === event.code) pressPending(s);
    if (!s.pressed.has(event.code)) return;
    s.pressed.delete(event.code);
    send({t: "key", code: event.code, down: false});
  });
  keyboard.addEventListener("paste", event => {
    if (!controlling()) return;
    event.preventDefault();
    const text = event.clipboardData?.getData("text/plain") || "";
    if (text && tooLarge(text)) {
      const s = session;
      if (s.paste) { clearTimeout(s.paste.timer); s.paste = null; }
      toast(`Clipboard text over ${formatBytes(s.clipboardLimit)} is not pasted on the remote machine.`);
      return;
    }
    if (text) void control("clipboard", {text}).catch(error => toast(error.message));
    pressPending(session);
  });
  keyboard.addEventListener("beforeinput", event => {
    if (!controlling() || !event.cancelable) return;
    switch (event.inputType) {
      case "insertText":
        if (event.data) { event.preventDefault(); typeText(event.data); }
        break;
      case "insertLineBreak":
      case "insertParagraph":
        event.preventDefault();
        tapKey("Enter");
        break;
      case "deleteContentBackward":
      case "deleteWordBackward":
        event.preventDefault();
        tapKey("Backspace");
        break;
      case "deleteContentForward":
        event.preventDefault();
        tapKey("Delete");
        break;
    }
  });
  keyboard.addEventListener("compositionstart", () => { composed = ""; });
  keyboard.addEventListener("compositionend", event => {
    if (controlling()) {
      if (softKeys) retype(event.data || "");
      else if (event.data) send({t: "text", s: event.data});
    }
    composed = "";
    resetKeyboard();
  });
  keyboard.addEventListener("input", event => {
    if (controlling()) {
      if (softKeys && event.inputType === "insertCompositionText") retype(event.data || "");
      // Text without a physical key (virtual keyboards, some IMEs) is typed as Unicode on the remote side.
      else if (event.inputType === "insertText" && event.data) send({t: "text", s: event.data});
    }
    if (!event.isComposing) resetKeyboard();
  });
  keyboard.addEventListener("blur", () => {
    canvas.classList.remove("focused");
    releaseRemote();
  });
  window.addEventListener("blur", releaseRemote);
  for (const button of root.querySelectorAll("[data-keys]")) {
    button.addEventListener("click", () => {
      const steps = KEY_SEQUENCES[button.dataset.keys];
      if (!steps || !controlling()) return;
      for (const [code, down] of steps) send({t: "key", code, down});
      button.closest("details").open = false;
      if (lastPointer !== "touch" || softKeys) focusKeyboard();
    });
  }
  for (const button of panel.querySelectorAll("[data-key], [data-mod]")) {
    const act = () => {
      if (!controlling()) return;
      const modifier = button.dataset.mod;
      if (modifier) {
        if (sticky.has(modifier)) sticky.delete(modifier);
        else sticky.add(modifier);
        button.setAttribute("aria-pressed", String(sticky.has(modifier)));
      } else {
        tapKey(button.dataset.key);
      }
      if (softKeys && document.activeElement !== keyboard) focusKeyboard();
    };
    // Acting on pointerup and cancelling touchstart keeps the on-screen keyboard open on phones.
    button.addEventListener("touchstart", event => event.preventDefault(), {passive: false});
    button.addEventListener("mousedown", event => event.preventDefault());
    button.addEventListener("pointerup", event => { if (event.button === 0) act(); });
    button.addEventListener("click", event => { if (event.detail === 0) act(); });
  }

  // ---- clipboard -----------------------------------------------------------------------------
  const utf8 = new TextEncoder();
  const tooLarge = text => utf8.encode(text).length > (session?.clipboardLimit || 512 * 1024);
  async function remoteClipboard(text) {
    const copy = async () => {
      await navigator.clipboard.writeText(text);
      toast(`Copied ${text.length.toLocaleString()} characters from the remote clipboard.`);
      $("screen-clipboard-note").textContent = "Remote clipboard copied here";
    };
    if (document.hasFocus()) {
      try { await copy(); return; } catch {}
    }
    toast("The remote clipboard changed.", {label: "Copy here", run: () => void copy().catch(error => toast(error.message))});
  }
  $("screen-clipboard-send").addEventListener("click", async () => {
    try {
      const text = await navigator.clipboard.readText();
      if (!text) { toast("This computer's clipboard has no text."); return; }
      if (tooLarge(text)) { toast(`Clipboard text over ${formatBytes(session.clipboardLimit)} can't be sent.`); return; }
      await control("clipboard", {text});
    } catch (error) {
      toast(error.name === "NotAllowedError"
        ? "Allow clipboard access to send it, or press Ctrl+V on the remote screen."
        : error.message);
    }
  });
  $("screen-clipboard-get").addEventListener("click", () => {
    void control("clipboard_get").catch(error => toast(error.message));
  });

  // ---- uploads -------------------------------------------------------------------------------
  function formatBytes(size) {
    if (size < 1024) return `${size} B`;
    if (size < 1024 ** 2) return `${(size / 1024).toFixed(1)} KiB`;
    if (size < 1024 ** 3) return `${(size / 1024 ** 2).toFixed(1)} MiB`;
    return `${(size / 1024 ** 3).toFixed(2)} GiB`;
  }
  function uniqueName(name, attempt) {
    const dot = name.lastIndexOf(".");
    return dot > 0 ? `${name.slice(0, dot)} (${attempt})${name.slice(dot)}` : `${name} (${attempt})`;
  }
  function renderUploads() {
    const list = $("screen-upload-list");
    list.replaceChildren(...uploads.map(upload => {
      const item = document.createElement("li");
      const label = document.createElement("div");
      const name = document.createElement("div");
      name.className = "name";
      name.textContent = `${upload.name} · ${formatBytes(upload.file.size)}`;
      name.title = upload.remotePath || upload.name;
      const state = document.createElement("div");
      state.className = `state ${upload.status === "failed" || upload.status === "conflict" ? "error" : upload.status === "done" ? "done" : ""}`;
      state.textContent = upload.text || "Ready";
      label.append(name, state);
      if (upload.status === "conflict") {
        const choices = document.createElement("div");
        choices.className = "choices";
        for (const [text, run] of [["Replace", () => startUpload(upload, {overwrite: true})],
          ["Keep both", () => startUpload(upload, {rename: true})]]) {
          const button = document.createElement("button");
          button.type = "button";
          button.className = "exec-button";
          button.textContent = text;
          button.addEventListener("click", () => void run());
          choices.append(button);
        }
        label.append(choices);
      }
      const progress = document.createElement("progress");
      progress.max = 1;
      progress.value = upload.progress || 0;
      item.append(label, progress);
      return item;
    }));
  }
  function openUploads(files) {
    const s = session;
    if (!active(s)) { toast("Connect to a machine before uploading."); return; }
    const added = [...files].map(file => ({file, name: file.name, status: "ready", progress: 0, attempt: 0}));
    if (!added.length) return;
    uploads = [...uploads.filter(upload => upload.status !== "done"), ...added];
    if (!$("screen-upload-folder").value) $("screen-upload-folder").value = s.downloads || "";
    $("screen-uploads").hidden = false;
    renderUploads();
  }
  function base64(bytes) {
    let binary = "";
    for (let index = 0; index < bytes.length; index += 0x8000) {
      binary += String.fromCharCode.apply(null, bytes.subarray(index, index + 0x8000));
    }
    return btoa(binary);
  }
  async function jobState(jobId) {
    const response = await fetch(`/v1/jobs/${encodeURIComponent(jobId)}?wait_s=1`, {headers: {"X-Privy-UI": "1"}, cache: "no-store"});
    const result = await response.json();
    if (!response.ok) throw new Error(result.error?.message || `Upload status failed (${response.status}).`);
    return result;
  }
  async function startUpload(upload, {overwrite = false, rename = false} = {}) {
    const s = session;
    if (!active(s)) { upload.text = "Connect to a machine first."; renderUploads(); return; }
    const folder = $("screen-upload-folder").value.trim();
    if (!folder) { upload.text = "Choose a destination folder."; upload.status = "failed"; renderUploads(); return; }
    const files = `/v1/screens/${s.id}/files`;
    try {
      if (!upload.staged || upload.screen !== s.id) {
        if (upload.uploadId && upload.screen === s.id) {
          void post(files, {action: "cancel", upload_id: upload.uploadId}).catch(() => {});
        }
        upload.status = "staging";
        upload.text = "Preparing on the hub…";
        renderUploads();
        const begin = await post(files, {action: "begin", name: upload.name, size: upload.file.size});
        upload.uploadId = begin.upload_id;
        upload.name = begin.name;
        upload.screen = s.id;
        for (let offset = 0; offset < upload.file.size; offset += begin.chunk_bytes) {
          const bytes = new Uint8Array(await upload.file.slice(offset, offset + begin.chunk_bytes).arrayBuffer());
          await post(files, {action: "chunk", upload_id: upload.uploadId, offset, data_b64: base64(bytes)});
          upload.progress = 0.5 * (offset + bytes.length) / upload.file.size;
          renderUploads();
        }
        upload.staged = true;
      }
      if (rename) upload.attempt += 1;
      const name = upload.attempt ? uniqueName(upload.name, upload.attempt) : upload.name;
      upload.status = "sending";
      upload.text = "Sending to the remote machine…";
      renderUploads();
      const commit = await post(files, {action: "commit", upload_id: upload.uploadId, directory: folder, name, overwrite});
      upload.remotePath = commit.remote_path;
      for (;;) {
        const job = await jobState(commit.job_id);
        if (job.progress?.bytes_total) upload.progress = 0.5 + 0.5 * job.progress.bytes_done / job.progress.bytes_total;
        renderUploads();
        if (!job.done) continue;
        if (job.state === "succeeded") {
          upload.status = "done";
          upload.progress = 1;
          upload.text = `Saved to ${commit.remote_path}`;
        } else if ((job.error || "").startsWith("destination_exists")) {
          upload.status = "conflict";
          upload.text = `${name} already exists there. Replace it, or keep both?`;
        } else {
          upload.status = "failed";
          upload.text = job.error || `Upload ${job.state}.`;
        }
        break;
      }
    } catch (error) {
      upload.status = "failed";
      upload.text = error.message;
    }
    renderUploads();
  }
  async function uploadAll() {
    if (uploading) return;
    uploading = true;
    $("screen-upload-start").disabled = true;
    try {
      for (const upload of uploads) if (upload.status === "ready" || upload.status === "failed") await startUpload(upload);
    } finally {
      uploading = false;
      $("screen-upload-start").disabled = false;
    }
  }
  const hasFiles = event => [...(event.dataTransfer?.types || [])].includes("Files");
  if (relay) {
    // Files reach a listener through privy hub's verified transfer jobs, which this page cannot run.
    stage.addEventListener("dragover", event => { if (hasFiles(event)) event.preventDefault(); });
    stage.addEventListener("drop", event => {
      if (!hasFiles(event)) return;
      event.preventDefault();
      toast("Uploading files needs privy hub's Screen Control; this page only views and controls the screen.");
    });
  } else {
    $("screen-upload-start").addEventListener("click", () => void uploadAll());
    $("screen-upload-close").addEventListener("click", () => {
      const s = session;
      for (const upload of uploads) {
        if (s && upload.uploadId && upload.screen === s.id && upload.status !== "done" && upload.status !== "sending") {
          void post(`/v1/screens/${s.id}/files`, {action: "cancel", upload_id: upload.uploadId}).catch(() => {});
        }
      }
      uploads = uploads.filter(upload => upload.status === "sending");
      $("screen-uploads").hidden = true;
    });
    $("screen-upload").addEventListener("click", () => $("screen-file").click());
    $("screen-file").addEventListener("change", () => {
      openUploads($("screen-file").files);
      $("screen-file").value = "";
    });
    stage.addEventListener("dragenter", event => {
      if (!hasFiles(event) || !active(session)) return;
      event.preventDefault();
      $("screen-drop").hidden = false;
    });
    stage.addEventListener("dragover", event => {
      if (!hasFiles(event) || !active(session)) return;
      event.preventDefault();
      event.dataTransfer.dropEffect = "copy";
      $("screen-drop").hidden = false;
    });
    stage.addEventListener("dragleave", event => {
      if (!stage.contains(event.relatedTarget)) $("screen-drop").hidden = true;
    });
    stage.addEventListener("drop", event => {
      if (!hasFiles(event)) return;
      event.preventDefault();
      $("screen-drop").hidden = true;
      const items = [...(event.dataTransfer.items || [])].filter(item => item.kind === "file");
      const folders = items.filter(item => item.webkitGetAsEntry?.()?.isDirectory);
      if (folders.length) toast("Folders are not uploaded; drop the files inside them.");
      const files = items.length
        ? items.filter(item => !folders.includes(item)).map(item => item.getAsFile()).filter(Boolean)
        : [...event.dataTransfer.files];
      openUploads(files);
    });
  }

  // ---- controls ------------------------------------------------------------------------------
  $("screen-connect").addEventListener("click", () => void connect());
  $("screen-disconnect").addEventListener("click", () => void disconnect());
  if (!relay) {
    $("screen-target").addEventListener("change", () => { note(); controls(); });
    $("screen-search").addEventListener("input", () => { if (!session) renderTargets($("screen-target").value); });
    $("screen-refresh-targets").addEventListener("click", () => void refresh());
    document.addEventListener("screen-control-refresh", () => void refresh());
  }
  document.addEventListener("pointerdown", event => { lastPointer = event.pointerType || "mouse"; }, true);
  $("screen-touch-mode")?.addEventListener("click", () => {
    prefs.direct = !prefs.direct;
    store("direct", prefs.direct);
    endGesture();
    controls();
    toast(prefs.direct
      ? "Direct touch: tap where you want to click; hold to right-click."
      : relay ? "Touchpad: drag to move the pointer; tap to click; hold or tap with two fingers to right-click."
        : "Touchpad: drag to move the pointer; tap to click; tap with two fingers to right-click.");
  });
  $("screen-soft-keyboard")?.addEventListener("click", () => {
    if (!controlling()) return;
    if (!softKeys) showSoftKeys(true);
    else if (document.activeElement !== keyboard) focusKeyboard();
    else showSoftKeys(false);
  });
  $("screen-redraw")?.addEventListener("click", () => void control("refresh").catch(error => message(error.message)));
  $("screen-display").addEventListener("change", () => {
    const value = $("screen-display").value, s = session;
    prefs.display = value === "" ? null : Number(value);
    if (!active(s)) return;
    releaseRemote();
    // Ask for the new display at the current zoom in the same request, so it arrives sharp.
    const rect = rectOf(s, prefs.display);
    const target = rect ? streamTarget(rect, Math.max(view.zoom ?? 0, fitZoom(rect))) : initialSize();
    if (rect) s.requested = streamSize(rect, target);
    void control("settings", {display: prefs.display, ...target}).catch(error => message(error.message));
  });
  $("screen-quality").addEventListener("change", () => {
    if (active(session)) void control("settings", {quality: $("screen-quality").value}).catch(error => message(error.message));
  });
  $("screen-zoom-in").addEventListener("click", () => stepZoom(1));
  $("screen-zoom-out").addEventListener("click", () => stepZoom(-1));
  $("screen-zoom-level").addEventListener("click", () => {
    if (view.zoom !== null) { setZoom(null); return; }
    const fit = fitZoom();
    setZoom(fit < 1 ? 1 : ZOOM_STEPS.find(step => step > fit * 1.001) ?? MAX_ZOOM);
  });
  $("screen-minimap-toggle").addEventListener("click", () => setMinimap(!prefs.minimap));
  $("screen-minimap-hide").addEventListener("click", () => setMinimap(false));
  // View controls never take keyboard focus from the remote screen.
  for (const element of panel.querySelectorAll("[data-local], .screen-pan, .screen-minimap, .screen-scroll")) {
    element.addEventListener("mousedown", event => event.preventDefault());
  }
  for (const button of stage.querySelectorAll(".screen-pan")) {
    button.addEventListener("pointerdown", event => {
      if (event.button !== 0) return;
      if (typingView) typingView.manual = true;
      event.preventDefault();
      try { button.setPointerCapture(event.pointerId); } catch {}
      stopMotion();
      const [dx, dy] = PAN[button.dataset.pan];
      const h = {direction: button.dataset.pan, dx, dy, started: performance.now(), moving: false, frame: 0};
      h.timer = setTimeout(() => { if (hold === h) holdPan(h); }, 250);
      hold = h;
    });
    button.addEventListener("pointerup", () => endHold(true));
    button.addEventListener("pointercancel", () => endHold(false));
    button.addEventListener("lostpointercapture", () => endHold(false));
    button.addEventListener("click", event => { if (event.detail === 0) panStep(button.dataset.pan); });
  }
  window.addEventListener("pointerup", () => endHold(false));
  minimap.addEventListener("pointerdown", event => {
    if (event.button !== 0 || event.target.closest("#screen-minimap-hide")) return;
    if (typingView) typingView.manual = true;
    event.preventDefault();
    try { minimap.setPointerCapture(event.pointerId); } catch {}
    const frame = minimapCanvas.getBoundingClientRect(), shown = minimapView.getBoundingClientRect();
    const inside = event.clientX >= shown.left && event.clientX <= shown.right &&
      event.clientY >= shown.top && event.clientY <= shown.bottom;
    // Grabbing the highlighted area drags it; clicking elsewhere glides the view there first.
    if (!inside) centerOn(clamp((event.clientX - frame.left) / frame.width, 0, 1), clamp((event.clientY - frame.top) / frame.height, 0, 1), true);
    else stopMotion();
    const box = canvasBox();
    const left = inside ? viewport.scrollLeft : box.left + (event.clientX - frame.left) / frame.width * box.width - viewport.clientWidth / 2;
    const top = inside ? viewport.scrollTop : box.top + (event.clientY - frame.top) / frame.height * box.height - viewport.clientHeight / 2;
    mapDrag = {
      x: event.clientX, y: event.clientY, frame, moved: false,
      left: clamp(left, 0, viewport.scrollWidth - viewport.clientWidth),
      top: clamp(top, 0, viewport.scrollHeight - viewport.clientHeight)
    };
    minimap.classList.add("dragging");
  });
  minimap.addEventListener("pointermove", event => {
    if (!mapDrag) return;
    if (!mapDrag.moved && Math.hypot(event.clientX - mapDrag.x, event.clientY - mapDrag.y) < 3) return;
    mapDrag.moved = true;
    stopMotion();
    const box = canvasBox();
    viewport.scrollLeft = mapDrag.left + (event.clientX - mapDrag.x) / mapDrag.frame.width * box.width;
    viewport.scrollTop = mapDrag.top + (event.clientY - mapDrag.y) / mapDrag.frame.height * box.height;
  });
  for (const name of ["pointerup", "pointercancel", "lostpointercapture"]) {
    minimap.addEventListener(name, () => { mapDrag = null; minimap.classList.remove("dragging"); });
  }
  $("screen-view-only").addEventListener("change", () => {
    endGesture();
    if (viewOnly()) releaseRemote();
    if (active(session)) {
      liveState();
      void control("settings", {view_only: viewOnly()}).catch(error => message(error.message));
    } else {
      controls();
    }
    placeCursor();
  });
  $("screen-fullscreen").addEventListener("click", () => {
    if (fullscreen()) exitFullscreen();
    else void enterFullscreen();
  });
  $("screen-autohide").addEventListener("click", () => setAutohide(!prefs.autohide));
  $("screen-bar-handle").addEventListener("pointerenter", () => reveal(true));
  $("screen-bar-handle").addEventListener("click", () => reveal(true));
  panel.addEventListener("pointermove", event => {
    if (!panel.classList.contains("autohide")) return;
    if (!revealed) {
      // Touching the top edge of the screen brings the toolbar back.
      if (event.clientY <= 2) {
        if (!revealTimer) revealTimer = setTimeout(() => reveal(true), 120);
      } else if (revealTimer) {
        clearTimeout(revealTimer);
        revealTimer = null;
      }
      return;
    }
    if (event.clientY > bar.getBoundingClientRect().bottom + 24) {
      if (!hideTimer || hideDue - performance.now() > 650) scheduleHide(650);
    } else if (hideTimer) {
      clearTimeout(hideTimer);
      hideTimer = null;
    }
  });
  document.addEventListener("fullscreenchange", chromeChanged);
  document.addEventListener("webkitfullscreenchange", chromeChanged);
  window.visualViewport?.addEventListener("resize", fitVisualViewport);
  window.visualViewport?.addEventListener("scroll", fitVisualViewport);
  new ResizeObserver(requestResize).observe(stage);
  viewport.addEventListener("scroll", refreshView, {passive: true});
  document.addEventListener("visibilitychange", () => {
    if (!active(session)) return;
    if (document.visibilityState === "hidden") {
      releaseRemote();
      void control("pause").catch(() => {});
    } else {
      void control("resume").catch(() => {});
    }
  });
  setInterval(() => {
    if (active(session) && document.visibilityState === "visible") void control("presence").catch(() => {});
  }, 60000);
  setInterval(() => {
    const s = session;
    if (!active(s)) { $("screen-stats").textContent = ""; return; }
    const now = performance.now(), seconds = Math.max(0.001, (now - s.statsAt) / 1000);
    const fps = s.frames / seconds, rate = s.bytes / 1024 / seconds;
    s.frames = 0;
    s.bytes = 0;
    s.statsAt = now;
    const sorted = [...s.latencies].sort((a, b) => a - b);
    const parts = [`${fps.toFixed(0)} fps`, `${rate < 10 ? rate.toFixed(1) : rate.toFixed(0)} KB/s`];
    if (typeof s.rtt === "number") {
      parts.push(`rtt ${Math.round(s.rtt)} ms`);
      root.dataset.rttMs = String(Math.round(s.rtt));
    }
    if (sorted.length) {
      const median = Math.round(sorted[Math.floor(sorted.length / 2)]);
      parts.push(`input ${median} ms`);
      root.dataset.inputMs = String(median);
    }
    $("screen-stats").textContent = parts.join(" · ");
    root.dataset.fps = fps.toFixed(1);
    root.dataset.kbps = rate.toFixed(1);
  }, 1000);

  function leave() {
    if (leaving) return;
    leaving = true;
    const s = session;
    if (s && s.phase !== "closed") {
      s.phase = "closed";
      s.abort?.abort();
      transport.beacon(s);
    }
  }
  window.addEventListener("pagehide", leave);
  window.addEventListener("pageshow", event => { if (event.persisted) location.reload(); });

  transport = relay
    ? window.PrivyScreenRelay.transport({
      receive, reconnecting, resumed, resumeSettings, controls, message, toast, controlling,
      ending: reason => ENDINGS[reason] ?? "The listener ended the session.",
      progress(s, text) {
        if (s !== session) return;
        if (text) $("screen-state").textContent = text;
        else liveState();
      },
      lost: (s, text) => ended(s, text),
      rtt: (s, ms) => { s.rtt = ms; },
      current: s => session === s && s.phase !== "closed"
    })
    : hubTransport;
  const params = new URL(location.href).searchParams;
  if (params.get("view_only") === "1") $("screen-view-only").checked = true;
  if (/^[0-9]+$/.test(params.get("display") || "")) prefs.display = Number(params.get("display"));
  applyChrome();
  if (relay) {
    controls();
  } else {
    renderTargets(root.dataset.target);
    if (root.dataset.target) {
      if (targets.some(target => target.id === root.dataset.target)) void connect();
      else message("That machine is offline or does not offer Screen Control.");
    }
  }
})();
