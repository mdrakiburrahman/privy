(() => {
  "use strict";
  const root = document.querySelector("#screen-control");
  if (!root) return;
  const $ = id => document.getElementById(id);
  const canvas = $("screen-canvas"), stage = $("screen-stage"), keyboard = $("screen-keyboard");
  const panel = $("screen-panel"), bar = $("screen-bar"), viewport = $("screen-viewport"), content = $("screen-content");
  const pointer = $("screen-cursor"), minimap = $("screen-minimap"), minimapCanvas = $("screen-minimap-canvas");
  const minimapView = $("screen-minimap-view"), minimapCursor = $("screen-minimap-cursor"), hud = $("screen-zoom-hud");
  const context = canvas.getContext("2d", {alpha: false, desynchronized: true});
  const minimapContext = minimapCanvas.getContext("2d", {alpha: false});
  const decoder = new TextDecoder();
  const BUTTONS = ["left", "middle", "right", "x1", "x2"];
  const KEY_SEQUENCES = {
    "win": [["MetaLeft", true], ["MetaLeft", false]],
    "alt-tab": [["AltLeft", true], ["Tab", true], ["Tab", false], ["AltLeft", false]],
    "ctrl-esc": [["ControlLeft", true], ["Escape", true], ["Escape", false], ["ControlLeft", false]],
    "task-manager": [["ControlLeft", true], ["ShiftLeft", true], ["Escape", true], ["Escape", false],
      ["ShiftLeft", false], ["ControlLeft", false]],
    "print-screen": [["PrintScreen", true], ["PrintScreen", false]]
  };
  const ENDINGS = {
    stopped_locally: "The person at the remote machine stopped the session.",
    idle: "The session ended after 60 minutes without a visible viewer.",
    viewer_gone: "The session ended because this page stopped receiving it.",
    viewer_lost: "The listener stopped hearing from this hub.",
    listener_shutdown: "The listener shut down.",
    hub_shutdown: "The hub shut down.",
    capture_failed: "Screen capture failed on the remote machine.",
    viewer_closed: ""
  };
  // Zoom is in device pixels per remote pixel: 100% shows the remote screen's own pixels.
  const ZOOM_STEPS = [0.25, 1 / 3, 0.5, 2 / 3, 0.75, 1, 1.5, 2, 3, 4];
  const MAX_ZOOM = 4;
  const PAN = {left: [-1, 0], right: [1, 0], up: [0, -1], down: [0, 1]};
  const owner = randomToken();
  const prefs = {display: null, minimap: stored("minimap", true), autohide: stored("autohide", false)};
  const view = {zoom: null};
  let targets = JSON.parse($("screen-data").dataset.targets);
  let session = null, leaving = false, refreshing = false, toastTimer = null, resizeTimer = null, streamTimer = null;
  let uploads = [], uploading = false, totalFrames = 0;
  let glide = null, hold = null, mapDrag = null, panDrag = null, viewFrame = 0, hudTimer = null, wheelZoom = 0;
  let minimapAt = 0, minimapTimer = null, revealed = false, revealTimer = null, hideTimer = null, hideDue = 0;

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
  const fullscreen = () => document.fullscreenElement === panel;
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
  const controlling = () => active(session) && !viewOnly();

  function controls() {
    const s = session, live = active(s);
    $("screen-connect").disabled = !!s || !$("screen-target").value;
    $("screen-disconnect").disabled = !s;
    $("screen-target").disabled = !!s;
    $("screen-display").disabled = !live;
    for (const id of ["screen-redraw", "screen-clipboard-get", "screen-upload", "screen-minimap-toggle"]) $(id).disabled = !live;
    $("screen-fullscreen").disabled = !live && !fullscreen();
    $("screen-clipboard-send").disabled = !live || viewOnly();
    for (const button of root.querySelectorAll("[data-keys]")) button.disabled = !controlling();
    $("screen-focus").textContent = viewOnly()
      ? "View only: nothing reaches the remote machine. Ctrl+scroll zooms; drag the picture to pan."
      : "Click the screen to send mouse and keyboard input. Zoom with − and +; drag the minimap or use the arrows to pan.";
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

  // ---- requests ------------------------------------------------------------------------------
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
  const fatal = error => [403, 404, 410].includes(error.status);

  // Input and control requests share one ordered outbox, so a clipboard update always reaches
  // the remote machine before the Ctrl+V that pastes it.
  function send(event) {
    const s = session;
    if (!active(s)) return;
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
          try { item.resolve(await post(`/v1/screens/${s.id}/control`, item.control)); }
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
        try { await post(`/v1/screens/${s.id}/input`, body); }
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
    s.epoch = geometry.epoch;
    s.display = geometry.display;
    if (geometry.displays) s.displays = geometry.displays;
    const after = remoteRect(s);
    const same = !!before && !!after && ["left", "top", "width", "height"].every(key => before[key] === after[key]);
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
    const target = targets.find(item => item.id === $("screen-target").value);
    if (!target || session) return;
    message();
    const s = {
      id: randomToken(), target: target.id, label: target.label, phase: "connecting", outbox: [], seq: 0,
      ack: null, pumping: false, epoch: 0, inbox: [], draining: false, pressed: new Set(), buttons: new Set(),
      locks: {caps: null, num: null}, frames: 0, bytes: 0, statsAt: performance.now(), inputTimes: new Map(),
      latencies: [], startedAt: performance.now(), paste: null, wheel: {x: 0, y: 0}, cursor: null,
      pointerInside: false, displays: [], display: null
    };
    session = s;
    view.zoom = null;
    setState("connecting", "Connecting…");
    $("screen-session-label").textContent = `${target.label} · connecting`;
    try {
      const result = await post("/v1/screens", {
        request_id: s.id, target: target.id, display: prefs.display, view_only: viewOnly(),
        quality: $("screen-quality").value, clipboard: true, ...initialSize()
      });
      if (session !== s) {
        void post(`/v1/screens/${s.id}/close`, {}).catch(() => {});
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
      $("screen-panel").scrollIntoView({block: "start"});
      liveState();
      void stream(s);
    } catch (error) {
      if (session === s) {
        session = null;
        setState("idle", "Ready");
        $("screen-session-label").textContent = "Your next session starts here";
      }
      message(error.message);
    }
  }
  function ended(s, text) {
    if (s.phase === "closed") return;
    s.phase = "closed";
    s.abort?.abort();
    for (const item of s.outbox) item.reject?.(new Error("The session has ended."));
    s.outbox = [];
    if (session !== s) return;
    session = null;
    stopMotion();
    panDrag = mapDrag = null;
    pointer.hidden = true;
    canvas.classList.remove("focused", "grab", "grabbing");
    $("screen-locked").hidden = true;
    setState("ended", "Disconnected");
    $("screen-session-label").textContent = `${s.label} · ended`;
    refreshView();
    if (fullscreen()) void document.exitFullscreen().catch(() => {});
    if (text) message(text);
  }
  async function disconnect() {
    const s = session;
    if (!s) return;
    ended(s, "");
    try { await post(`/v1/screens/${s.id}/close`, {}); } catch {}
    setState("idle", "Ready");
    $("screen-session-label").textContent = "Your next session starts here";
  }

  // ---- stream --------------------------------------------------------------------------------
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
          else onMessage(s, JSON.parse(decoder.decode(payload)));
        } catch (error) {
          console.warn("Screen Control message failed", error);
        }
      }
    } finally {
      s.draining = false;
    }
  }
  async function render(s, bytes) {
    const view = new DataView(bytes.buffer, bytes.byteOffset, bytes.byteLength);
    const headerLength = view.getUint32(0);
    const header = JSON.parse(decoder.decode(bytes.subarray(4, 4 + headerLength)));
    s.bytes += bytes.length;
    if (header.epoch !== s.epoch) {
      if (header.final) acknowledge(s, header.seq);
      return;
    }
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
        context.drawImage(bitmap, x, y);
        bitmap.close();
      }
    } finally {
      if (header.final) acknowledge(s, header.seq);
    }
    if (!header.final) return;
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
        if (data.epoch === s.epoch) { s.cursor = data; placeCursor(); }
        break;
      case "clipboard":
        void remoteClipboard(data.text);
        break;
      case "state":
        $("screen-locked").hidden = data.desktop !== "unavailable";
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
    hud.textContent = view.zoom === null ? `Fit · ${percent(zoomLevel())}` : percent(view.zoom);
    hud.classList.add("show");
    clearTimeout(hudTimer);
    hudTimer = setTimeout(() => hud.classList.remove("show"), 900);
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
    const wide = fullscreen() ? 260 : 210, tall = fullscreen() ? 190 : 150;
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
    try {
      await panel.requestFullscreen({navigationUI: "hide"});
    } catch (error) {
      toast(error.message);
      return;
    }
    try { await navigator.keyboard?.lock?.(); } catch {}
    if (controlling()) focusKeyboard();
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
  function point(event) {
    const box = canvas.getBoundingClientRect();
    const x = Math.floor((event.clientX - box.left) * canvas.width / box.width);
    const y = Math.floor((event.clientY - box.top) * canvas.height / box.height);
    return {x: Math.max(0, Math.min(canvas.width - 1, x)), y: Math.max(0, Math.min(canvas.height - 1, y))};
  }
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
    (down ? s.buttons.add : s.buttons.delete).call(s.buttons, button);
    send({t: down ? "down" : "up", b: button, ...point(event)});
  }
  canvas.addEventListener("pointerdown", event => {
    if (!active(session)) return;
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
    if (!active(session)) return;
    event.preventDefault();
    if (panDrag) { panDrag = null; placeCursor(); return; }
    if (controlling()) pressButton(event, false);
  });
  canvas.addEventListener("pointermove", event => {
    if (panDrag) {
      viewport.scrollLeft = panDrag.left - (event.clientX - panDrag.x);
      viewport.scrollTop = panDrag.top - (event.clientY - panDrag.y);
      return;
    }
    if (!controlling()) return;
    send({t: "move", ...point(event)});
    if (event.button > -1 && BUTTONS[event.button]) pressButton(event, (event.buttons & BUTTON_MASKS[event.button]) !== 0);
  });
  canvas.addEventListener("lostpointercapture", () => { if (panDrag) { panDrag = null; placeCursor(); } });
  canvas.addEventListener("pointercancel", () => { if (active(session) && session.buttons.size) releaseRemote(); });
  canvas.addEventListener("pointerenter", () => { if (session) { session.pointerInside = true; placeCursor(); } });
  canvas.addEventListener("pointerleave", () => { if (session) { session.pointerInside = false; placeCursor(); } });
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
    const scale = event.deltaMode === 1 ? 40 : event.deltaMode === 2 ? 360 : 1.2;
    const wheel = session.wheel;
    wheel.x += event.deltaX * scale;
    wheel.y += event.deltaY * scale;
    const dx = Math.trunc(wheel.x), dy = Math.trunc(wheel.y);
    if (!dx && !dy) return;
    wheel.x -= dx;
    wheel.y -= dy;
    send({t: "wheel", dx: clampWheel(dx), dy: clampWheel(dy), ...point(event)});
  }, {passive: false});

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
  keyboard.addEventListener("keydown", event => {
    if (!controlling()) return;
    if (event.isComposing || event.keyCode === 229) return;
    const code = event.code;
    if (!code) {
      if (event.key && event.key.length === 1) { event.preventDefault(); send({t: "text", s: event.key}); }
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
  keyboard.addEventListener("compositionend", event => {
    if (controlling() && event.data) send({t: "text", s: event.data});
    keyboard.value = "";
  });
  keyboard.addEventListener("input", event => {
    // Text without a physical key (virtual keyboards, some IMEs) is typed as Unicode on the remote side.
    if (controlling() && event.inputType === "insertText" && event.data) send({t: "text", s: event.data});
    if (!event.isComposing) keyboard.value = "";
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
      focusKeyboard();
    });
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
  const hasFiles = event => [...(event.dataTransfer?.types || [])].includes("Files");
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

  // ---- controls ------------------------------------------------------------------------------
  $("screen-connect").addEventListener("click", () => void connect());
  $("screen-disconnect").addEventListener("click", () => void disconnect());
  $("screen-target").addEventListener("change", () => { note(); controls(); });
  $("screen-search").addEventListener("input", () => { if (!session) renderTargets($("screen-target").value); });
  $("screen-refresh-targets").addEventListener("click", () => void refresh());
  document.addEventListener("screen-control-refresh", () => void refresh());
  $("screen-redraw").addEventListener("click", () => void control("refresh").catch(error => message(error.message)));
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
  for (const element of panel.querySelectorAll("[data-local], .screen-pan, .screen-minimap")) {
    element.addEventListener("mousedown", event => event.preventDefault());
  }
  for (const button of stage.querySelectorAll(".screen-pan")) {
    button.addEventListener("pointerdown", event => {
      if (event.button !== 0) return;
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
    if (fullscreen()) void document.exitFullscreen().catch(error => toast(error.message));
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
  document.addEventListener("fullscreenchange", () => {
    const full = fullscreen();
    if (!full) navigator.keyboard?.unlock?.();
    applyChrome();
    if (full && prefs.autohide) {
      reveal(true);
      scheduleHide(1500);
    }
    requestResize();
  });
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
    if (typeof s.rtt === "number") parts.push(`rtt ${Math.round(s.rtt)} ms`);
    if (sorted.length) parts.push(`input ${Math.round(sorted[Math.floor(sorted.length / 2)])} ms`);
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
      const url = `/v1/screens/${s.id}/close`;
      const body = JSON.stringify({owner});
      if (!navigator.sendBeacon(url, new Blob([body], {type: "application/json"}))) {
        void fetch(url, {method: "POST", headers: {"Content-Type": "application/json"}, body, keepalive: true});
      }
    }
  }
  window.addEventListener("pagehide", leave);
  window.addEventListener("pageshow", event => { if (event.persisted) location.reload(); });

  const params = new URL(location.href).searchParams;
  if (params.get("view_only") === "1") $("screen-view-only").checked = true;
  if (/^[0-9]+$/.test(params.get("display") || "")) prefs.display = Number(params.get("display"));
  applyChrome();
  renderTargets(root.dataset.target);
  if (root.dataset.target) {
    if (targets.some(target => target.id === root.dataset.target)) void connect();
    else message("That machine is offline or does not offer Screen Control.");
  }
})();
