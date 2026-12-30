(() => {
  "use strict";
  // Screen Control straight over Azure Relay, for the static site. The page signs a short-lived
  // SAS token with Web Crypto from the connection string the user pastes, opens the Hybrid
  // Connection as a sender, and speaks the listener's screen protocol on that WebSocket.
  const FIELDS = {
    endpoint: "Endpoint", sharedaccesskeyname: "SharedAccessKeyName", sharedaccesskey: "SharedAccessKey",
    entitypath: "EntityPath"
  };
  const ENDPOINT = /^sb:\/\/([A-Za-z0-9][A-Za-z0-9-]*\.servicebus\.windows\.net)\/?$/;
  const KEY_NAME = /^[A-Za-z0-9_.-]+$/;
  const ENTITY = /^[A-Za-z0-9_.-]+(?:\/[A-Za-z0-9_.-]+)*$/;
  const BASE64 = /^(?:[A-Za-z0-9+/]{4})*(?:[A-Za-z0-9+/]{2}==|[A-Za-z0-9+/]{3}=)?$/;
  const SAS_TTL_S = 600;
  const OPEN_TIMEOUT_MS = 20000, READY_TIMEOUT_MS = 35000, PING_MS = 15000, SILENCE_MS = 45000, INPUT_GAP_MS = 16;
  const RETRY_MS = [400, 1000, 2000, 4000, 8000];
  const REFRESH_MS = 6000, FIRST_FRAME_MS = 25000;
  const REMEMBER = "privy.screen.connection";
  const UNREACHABLE = "Couldn't reach the listener through Azure Relay. Check that it is online with Screen Control " +
    "on, and that the connection string is for its Hybrid Connection and has Send rights.";

  function parseConnectionString(raw) {
    let text = typeof raw === "string" ? raw.trim() : "";
    const quoted = /^(["'])([\s\S]*)\1$/.exec(text);
    if (quoted) text = quoted[2].trim();
    const fail = error => ({ok: false, error});
    if (!text) return fail("Paste the connection string of a shared access policy on the Hybrid Connection.");
    if (text.length > 4096) return fail("That is too long to be a Relay connection string.");
    if (/^SharedAccessSignature\s/i.test(text)) {
      return fail("That is a SAS token. Paste a connection string with a SharedAccessKey instead.");
    }
    const fields = {};
    for (const part of text.replace(/;\s*$/, "").split(";")) {
      const at = part.indexOf("=");
      const key = (at < 0 ? part : part.slice(0, at)).trim().toLowerCase(), value = at < 0 ? "" : part.slice(at + 1).trim();
      if (!Object.hasOwn(FIELDS, key)) {
        return fail("A Relay connection string holds only Endpoint, SharedAccessKeyName, SharedAccessKey, and EntityPath, " +
          "separated by semicolons.");
      }
      if (Object.hasOwn(fields, key)) return fail(`${FIELDS[key]} appears twice.`);
      if (!value) return fail(`${FIELDS[key]} is empty.`);
      fields[key] = value;
    }
    for (const key of Object.keys(FIELDS)) {
      if (Object.hasOwn(fields, key)) continue;
      return fail(key === "entitypath"
        ? "EntityPath is missing. Copy the connection string from the Hybrid Connection's own shared access " +
          "policies, or add ;EntityPath=<Hybrid Connection name>."
        : `${FIELDS[key]} is missing.`);
    }
    const endpoint = ENDPOINT.exec(fields.endpoint);
    if (!endpoint) return fail("Endpoint must look like sb://<namespace>.servicebus.windows.net/.");
    if (!KEY_NAME.test(fields.sharedaccesskeyname)) {
      return fail("SharedAccessKeyName must be a policy name: letters, numbers, '.', '_', or '-'.");
    }
    if (!BASE64.test(fields.sharedaccesskey)) return fail("SharedAccessKey must be the policy's base64 key.");
    if (!ENTITY.test(fields.entitypath) || fields.entitypath.split("/").some(part => part === "." || part === "..")) {
      return fail("EntityPath must be a Hybrid Connection name: letters, numbers, '.', '_', '-', or '/'.");
    }
    return {
      ok: true,
      value: {
        namespace: endpoint[1].toLowerCase(), keyName: fields.sharedaccesskeyname, key: fields.sharedaccesskey,
        entityPath: fields.entitypath, text
      }
    };
  }
  // The same token privy._relay.create_sas_token mints: HMAC-SHA256 over the URL-encoded
  // http:// audience and the expiry, keyed with the policy key's text.
  async function signSas(namespace, entityPath, keyName, key, expiry) {
    const audience = encodeURIComponent(`http://${namespace}/${entityPath}`), encoder = new TextEncoder();
    const hmac = await crypto.subtle.importKey("raw", encoder.encode(key), {name: "HMAC", hash: "SHA-256"}, false, ["sign"]);
    const signature = new Uint8Array(await crypto.subtle.sign("HMAC", hmac, encoder.encode(`${audience}\n${expiry}`)));
    let binary = "";
    for (const byte of signature) binary += String.fromCharCode(byte);
    return `SharedAccessSignature sr=${audience}&sig=${encodeURIComponent(btoa(binary))}&se=${expiry}&skn=${keyName}`;
  }
  // No sb-hc-id: with a caller-chosen id the Relay rejects the listener's accept as too late.
  const connectUrl = (namespace, entityPath, token) =>
    `wss://${namespace}/$hc/${entityPath}?sb-hc-action=connect&sb-hc-token=${encodeURIComponent(token)}`;
  // privy._relay.create_http_send_url: where a request for the listener's HTTP side goes.
  const sendUrl = (namespace, entityPath, token) =>
    `https://${namespace}/${entityPath}?sb-hc-action=connect&sb-hc-id=privy&sb-hc-token=${encodeURIComponent(token)}`;

  async function postPowerShell(target, code, timeout, valid) {
    const token = await signSas(target.namespace, target.entityPath, target.keyName, target.key,
      Math.floor(Date.now() / 1000) + 300);
    if (!valid()) return;
    await fetch(sendUrl(target.namespace, target.entityPath, token), {
      method: "POST", mode: "no-cors", credentials: "omit", cache: "no-store", referrerPolicy: "no-referrer",
      headers: {"Content-Type": "text/plain"},
      body: JSON.stringify({kind: "powershell", code, mode: "subprocess", timeout_s: timeout,
        action: "exec", protocol_version: 2})
    });
  }

  // Relay HTTP replies are opaque. Show the driver's actual choices and run the rollback timer
  // on the streamed desktop, independent of the browser's connection.
  const resolutionScript = RESOLUTION_SCRIPT;
  function resolutionPicker(core, current) {
    const button = document.getElementById("screen-resolution");
    const display = document.getElementById("screen-display");
    let pending = null;
    function selected() {
      const s = current()?.s;
      if (!s || !core.controlling() || !document.getElementById("screen-locked").hidden ||
          !s.display || display.value !== String(s.display)) return null;
      const d = s.displays.find(item => item.index === s.display);
      if (!d || typeof d.name !== "string" || !/^\\\\\.\\DISPLAY[1-9]\d{0,4}$/.test(d.name) ||
          s.displays.filter(item => item.name === d.name).length !== 1) return null;
      return d;
    }
    function update() {
      button.disabled = !selected() || pending === current();
      button.title = button.disabled ? "Requires control of one live Windows display." :
        "Choose a Windows resolution on the remote desktop";
    }
    display.addEventListener("change", update);
    button.addEventListener("click", async () => {
      const d = selected(), state = current();
      if (!d || pending === state) return;
      const size = [d.width, d.height, Math.round(screen.width * devicePixelRatio),
        Math.round(screen.height * devicePixelRatio)];
      if (!size.every(n => Number.isSafeInteger(n) && n > 0 && n <= 65535)) {
        return core.toast("Can't determine screen dimensions.");
      }
      const number = Number(d.name.slice(11));
      pending = state;
      update();
      core.toast("Look for Resolution on the remote desktop. If it doesn't appear, Windows or PowerShell may be unavailable.");
      try {
        await postPowerShell(state.s.endpoint.connection, `& {\n${resolutionScript}\n} ${number} ${size.join(" ")}`,
          120, () => {
            const now = selected();
            return state === current() && now && now.name === d.name && now.index === d.index &&
              now.width === d.width && now.height === d.height;
          });
      } catch {
        if (state === current()) core.toast("Relay lost contact. Check the remote desktop for the resolution dialog.");
      } finally {
        if (pending === state) pending = null;
        update();
      }
    });
    return update;
  }

  // What the banner on the remote machine calls this viewer, as in "web@iPhone".
  function device() {
    const agent = navigator.userAgent || "", platform = navigator.userAgentData?.platform || "";
    if (/iPhone/.test(agent)) return "iPhone";
    if (/iPad/.test(agent) || (/Macintosh/.test(agent) && navigator.maxTouchPoints > 1)) return "iPad";
    if (/Android/.test(agent) || platform === "Android") return /Mobile/.test(agent) ? "Android phone" : "Android tablet";
    if (/CrOS/.test(agent) || platform === "Chrome OS") return "Chromebook";
    if (/Windows/.test(agent) || platform === "Windows") return "Windows";
    if (/Macintosh|Mac OS X/.test(agent) || platform === "macOS") return "Mac";
    if (/Linux/.test(agent) || platform === "Linux") return "Linux";
    return "browser";
  }
  const refusal = (text, code) => Object.assign(new Error(text), {refused: true, code});
  const transient = text => Object.assign(new Error(text), {retry: true});

  function transport(core) {
    const field = document.getElementById("screen-connection");
    const saved = document.getElementById("screen-saved");
    const save = document.getElementById("screen-save"), remove = document.getElementById("screen-delete");
    const problem = document.getElementById("screen-connection-error");
    const links = new WeakMap();
    let live = null;

    function showProblem(text) {
      problem.textContent = text;
      problem.hidden = !text;
      field.setAttribute("aria-invalid", String(!!text));
    }
    let entries = [];
    function showEntries(index) {
      saved.replaceChildren(new Option("New connection", "-1"), ...entries.map((entry, i) =>
        new Option(`${entry.entityPath} · ${entry.namespace} · ${entry.keyName}`, String(i))));
      saved.value = String(index);
      field.value = entries[index]?.text || "";
      remove.disabled = index < 0;
    }
    function store(next, index) {
      try {
        if (next.length) localStorage.setItem(REMEMBER, JSON.stringify({items: next.map(e => e.text), index}));
        else localStorage.removeItem(REMEMBER);
      } catch {
        saved.value = String(entries.findIndex(e => e.text === field.value));
        showProblem("Couldn't update saved connections. Check this browser's local storage settings.");
        return;
      }
      entries = next;
      showProblem("");
      showEntries(index);
      core.controls();
    }
    showEntries(-1);
    try {
      const raw = localStorage.getItem(REMEMBER);
      if (raw) {
        const {items, index} = raw.startsWith("{") ? JSON.parse(raw) : {items: [raw], index: 0};
        const parsed = items.map(parseConnectionString);
        if (!parsed.every(entry => entry.ok) || !Number.isInteger(index) || index < -1 || index >= items.length) {
          throw new Error("Invalid saved connections");
        }
        entries = parsed.map(entry => entry.value);
        showEntries(index);
      }
    } catch {
      showProblem("Couldn't read saved connections. You can still paste a connection string.");
    }
    saved.addEventListener("change", () => store(entries, Number(saved.value)));
    save.addEventListener("click", () => {
      const connection = target()?.connection;
      if (!connection) return;
      const next = entries.filter(e => e.namespace !== connection.namespace ||
        e.entityPath !== connection.entityPath || e.keyName !== connection.keyName);
      store([connection, ...next], 0);
    });
    remove.addEventListener("click", () => {
      const index = Number(saved.value);
      if (index >= 0) store(entries.filter((_, i) => i !== index), -1);
    });
    field.addEventListener("input", () => {
      showProblem("");
      saved.value = String(entries.findIndex(e => e.text === field.value));
      core.controls();
    });
    field.addEventListener("paste", () => setTimeout(() => { field.value = field.value.trim(); core.controls(); }));
    field.form?.addEventListener("submit", event => event.preventDefault());

    function target() {
      const parsed = parseConnectionString(field.value);
      if (!parsed.ok) {
        showProblem(parsed.error);
        field.focus();
        return null;
      }
      showProblem("");
      const connection = parsed.value;
      field.value = connection.text;
      return {id: connection.entityPath, label: connection.entityPath, host: connection.namespace.split(".")[0], connection};
    }
    function link(s) {
      if (!links.has(s)) {
        links.set(s, {s, ws: null, started: false, queue: [], done: false, timers: [], lastInput: 0, lastMessage: 0,
          wake: null, abort: null, reconnecting: false, attempts: 0, handshakeFailures: 0, painted: false});
      }
      return links.get(s);
    }
    function detach(ws) {
      ws.onopen = ws.onmessage = ws.onerror = ws.onclose = null;
    }
    const open = ws => ws?.readyState === WebSocket.OPEN;
    function sendJson(state, message) {
      if (open(state.ws)) state.ws.send(JSON.stringify(message));
    }

    async function dial(state, settings) {
      const connection = state.s.endpoint.connection;
      if (!window.crypto?.subtle) throw refusal("Open this page over HTTPS: signing Relay tokens needs a secure page.");
      const token = await signSas(connection.namespace, connection.entityPath, connection.keyName, connection.key,
        Math.floor(Date.now() / 1000) + SAS_TTL_S);
      if (state.done || !core.current(state.s)) throw Object.assign(new Error("Disconnected."), {aborted: true});
      return new Promise((resolve, reject) => {
        let ws, opened = false, settled = false, timer = null;
        const settle = (error, ready) => {
          if (settled) return;
          settled = true;
          clearTimeout(timer);
          state.abort = null;
          if (!error) { resolve(ready); return; }
          detach(ws);
          try { ws.close(1000, "not started"); } catch {}
          if (state.ws === ws) state.ws = null;
          reject(error);
        };
        try {
          ws = new WebSocket(connectUrl(connection.namespace, connection.entityPath, token));
        } catch {
          reject(new Error(UNREACHABLE));
          return;
        }
        ws.binaryType = "arraybuffer";
        state.ws = ws;
        state.abort = () => settle(Object.assign(new Error("Disconnected."), {aborted: true}));
        timer = setTimeout(() => settle(transient(UNREACHABLE)), OPEN_TIMEOUT_MS);
        ws.onopen = () => {
          opened = true;
          state.handshakeFailures = 0;
          core.progress(state.s, `Waiting for listener (${state.attempts})…`);
          clearTimeout(timer);
          timer = setTimeout(() => settle(transient("The listener did not start a screen session in time.")), READY_TIMEOUT_MS);
          ws.send(JSON.stringify({
            type: "hello", kind: "screen", protocol_version: 1, session: state.s.id, viewer: {user: "web", host: device()},
            ...settings
          }));
        };
        ws.onmessage = event => {
          state.lastMessage = performance.now();
          if (settled) { deliver(state, ws, event.data); return; }
          if (typeof event.data !== "string") return;
          let message = null;
          try { message = JSON.parse(event.data); } catch {}
          if (message?.type === "ready") settle(null, message);
          else if (message?.type === "closed") {
            settle(refusal(core.ending(message.reason), message.reason));
          } else if (message?.type === "error") {
            const text = message.message || "The listener refused the screen session.";
            settle(["startup_timeout", "session_pending"].includes(message.code)
              ? transient(text) : refusal(text, message.code));
          }
        };
        ws.onerror = () => {};
        ws.onclose = event => {
          const refused = [1008, 4401, 4403].includes(event.code);
          if (refused || ["stopped_locally", "viewer_closed", "capacity", "listener_shutdown"].includes(event.reason)) {
            const text = refused ? "The listener refused the connection." : core.ending(event.reason);
            if (!settled) settle(refusal(text));
            else if (ws === state.ws) core.lost(state.s, text);
            return;
          }
          if (!settled) {
            // A browser hides HTTP authentication errors behind an opaque failed handshake.
            if (!opened && navigator.onLine !== false && ++state.handshakeFailures >= 3) settle(refusal(UNREACHABLE));
            else settle(transient(opened ? "The listener closed the connection before the session started." : UNREACHABLE));
          } else {
            dropped(state, ws);
          }
        };
      });
    }
    function deliver(state, ws, data) {
      if (ws !== state.ws) return;
      if (typeof data === "string") {
        let message = null;
        try { message = JSON.parse(data); } catch { return; }
        if (message?.type === "pong") {
          if (typeof message.t === "number") core.rtt(state.s, performance.now() - message.t);
          return;
        }
        if (message?.type === "closed") {
          if (["viewer_lost", "first_frame_timeout", "capture_failed"].includes(message.reason)) {
            silent(state);
          } else {
            core.lost(state.s, core.ending(message.reason));
          }
          return;
        }
      }
      const item = typeof data === "string" ? [1, data] : [2, new Uint8Array(data)];
      if (state.started) core.receive(state.s, ...item);
      else state.queue.push(item);
    }
    function dropped(state, ws) {
      if (ws !== state.ws) return;
      stopTimers(state);
      state.ws = null;
      state.started = false;
      state.queue.length = 0;
      if (state.done || !core.current(state.s)) return;
      void reconnect(state);
    }
    function silent(state) {
      const ws = state.ws;
      if (!ws) return;
      detach(ws);
      try { ws.close(4000, "silent"); } catch {}
      dropped(state, ws);
    }
    function startTimers(state) {
      stopTimers(state);
      state.lastMessage = performance.now();
      const ping = () => sendJson(state, {type: "ping", t: performance.now()});
      ping();
      state.timers.push(setInterval(ping, PING_MS));
      state.timers.push(setInterval(() => {
        if (state.ws && performance.now() - state.lastMessage > SILENCE_MS) silent(state);
      }, 5000));
    }
    function stopPictureTimers(state) {
      clearTimeout(state.refreshTimer);
      clearTimeout(state.firstTimer);
    }
    function stopTimers(state) {
      stopPictureTimers(state);
      for (const timer of state.timers.splice(0)) clearInterval(timer);
    }
    function waitForPicture(state) {
      core.progress(state.s, "Waiting for picture…");
      stopPictureTimers(state);
      const ws = state.ws;
      state.refreshTimer = setTimeout(() => {
        if (state.ws === ws && !state.painted) sendJson(state, {type: "refresh"});
      }, REFRESH_MS);
      state.firstTimer = setTimeout(() => {
        if (state.ws === ws && !state.painted) silent(state);
      }, FIRST_FRAME_MS);
    }
    function pause(state, ms) {
      return new Promise(resolve => {
        const done = () => {
          clearTimeout(timer);
          state.wake = null;
          resolve();
        };
        const timer = setTimeout(done, ms);
        state.wake = done;
      });
    }
    function begin(state) {
      state.started = true;
      state.painted = false;
      state.awaitingRecovery = false;
      state.failedRecoveries = 0;
      startTimers(state);
      waitForPicture(state);
      for (const item of state.queue.splice(0)) core.receive(state.s, ...item);
    }
    // A ready message is not a picture. Keep the same viewer ID and back off until a frame paints.
    async function establish(state, settings) {
      while (!state.done && core.current(state.s)) {
        if (state.attempts || state.reconnecting) {
          core.progress(state.s, "Reconnecting…");
          const delay = RETRY_MS[Math.min(Math.max(0, state.attempts - 1), RETRY_MS.length - 1)];
          await pause(state, navigator.onLine === false ? 5000 : delay);
          if (state.done || !core.current(state.s)) break;
        }
        state.attempts += 1;
        core.progress(state.s, "Connecting…");
        try {
          return await dial(state, settings());
        } catch (error) {
          if (!error.retry) throw error;
        }
      }
      throw Object.assign(new Error("Disconnected."), {aborted: true});
    }
    async function reconnect(state) {
      if (state.reconnecting) return;
      state.reconnecting = true;
      state.started = false;
      core.reconnecting(state.s);
      try {
        const ready = await establish(state, () => core.resumeSettings(state.s));
        if (state.done || !core.current(state.s)) return;
        core.resumed(state.s, ready);
        begin(state);
      } catch (error) {
        if (!state.done && core.current(state.s)) core.lost(state.s, error.message);
      } finally {
        state.reconnecting = false;
      }
    }
    function close(s) {
      const state = links.get(s);
      if (!state) return Promise.resolve();
      state.done = true;
      stopTimers(state);
      state.wake?.();
      state.abort?.();
      const ws = state.ws;
      state.ws = null;
      if (ws) {
        detach(ws);
        try {
          if (open(ws)) ws.send(JSON.stringify({type: "close"}));
          ws.close(1000, "viewer closed");
        } catch {}
      }
      if (live === state) live = null;
      return Promise.resolve();
    }
    // Back from the background, or back online: try now instead of waiting out the back-off,
    // and replace a connection that went quiet while the page slept.
    const wake = () => {
      if (!live) return;
      if (live.wake) live.wake();
      else if (live.started && live.ws && performance.now() - live.lastMessage > SILENCE_MS) silent(live);
    };
    document.addEventListener("visibilitychange", () => { if (document.visibilityState === "visible") wake(); });
    window.addEventListener("online", wake);

    return {
      updateResolution: resolutionPicker(core, () => live),
      locked: ["screen-connection", "screen-save", "screen-saved"],
      updateSaved(connected) {
        remove.disabled = connected || Number(saved.value) < 0;
      },
      ready: () => field.value.trim() !== "",
      target,
      async open(s, settings) {
        const state = link(s);
        live = state;
        return establish(state, () => ({...settings, view_only: document.getElementById("screen-view-only").checked}));
      },
      start: s => begin(link(s)),
      desktop(s, message) {
        const state = links.get(s);
        if (!state?.started || state.done) return;
        if (message.desktop === "unavailable") {
          state.painted = false;
          stopPictureTimers(state);
          core.progress(s, "Waiting for desktop…");
          // Older listeners announce availability before BitBlt succeeds. Reopen a stuck
          // capture thread only after repeated failed recoveries, never for a steady lock.
          if (state.awaitingRecovery && !message.reason && ++state.failedRecoveries >= 2) {
            silent(state);
          }
          state.awaitingRecovery = false;
        } else if (message.desktop === "available" && !state.painted) {
          state.awaitingRecovery = true;
          waitForPicture(state);
        }
      },
      painted(s) {
        const state = links.get(s);
        if (!state?.started || state.painted || state.done) return;
        state.painted = true;
        state.awaitingRecovery = false;
        state.failedRecoveries = 0;
        state.attempts = 0;
        stopPictureTimers(state);
        core.progress(s, null);
      },
      input(s, body) {
        const state = links.get(s);
        if (!state?.started || !open(state.ws)) return Promise.resolve();
        if (body.events.length) sendJson(state, {type: "input", epoch: body.epoch, seq: body.seq, events: body.events});
        if (body.ack != null) sendJson(state, {type: "ack", seq: body.ack});
        // At most one input message per frame: pointer moves made meanwhile merge into the next.
        return new Promise(resolve => setTimeout(resolve, INPUT_GAP_MS));
      },
      control(s, message) {
        const state = links.get(s);
        const {action, ...rest} = message;
        if (!state?.started || !open(state.ws)) {
          return action === "clipboard" || action === "clipboard_get"
            ? Promise.reject(new Error("Reconnecting to the listener. Try again in a moment."))
            : Promise.resolve({ok: true});
        }
        sendJson(state, {type: action, ...rest});
        return Promise.resolve({ok: true});
      },
      close,
      ended: close,
      beacon: close
    };
  }

  window.PrivyScreenRelay = Object.freeze({parseConnectionString, signSas, connectUrl, device, transport});
})();
