"""Azure Relay listener that executes incoming privy requests.

Wire protocol on the listener (control) websocket mirrors the Azure Relay
Hybrid Connection pattern used in the reference ``relay-demo``:

* A sender makes an HTTPS ``connect`` POST to the Relay. Azure picks between
  two delivery modes:
    - **inline**: the control websocket receives a request frame that already
      contains ``"method": "POST"``; the body arrives as the next frame on the
      same control socket. Responses up to 64 KiB return on the control socket;
      larger responses upgrade through the request's rendezvous address.
    - **rendezvous**: the control socket receives just ``{"request":
      {"address": "wss://…"}}``; we open that sub-websocket and the request
      frame + body arrive there; we also send the response there.
* For inline requests the *body* must be read on the control socket in arrival
  order, but execution then moves to the thread pool. Workers queue small
  responses for the control-loop thread, which owns both TLS reads and writes
  (each frame carries its ``requestId``, so replies may complete out of order).
  Without this a single slow request — notably a
  long-polling ``action="poll"`` — would stall every other sender. For
  rendezvous requests we hand the whole exchange to the pool.
* A sender WebSocket (Relay ``connect``) arrives as an ``accept`` frame. Screen
  Control connects to its single-use address on a dedicated thread and serves
  the session there; nothing is written to the control socket.
"""

from __future__ import annotations

import json
import logging
import queue
import select
import threading
import time
from concurrent.futures import ThreadPoolExecutor
from typing import Any

import websocket

from privy._logfmt import MAX_LOG_BYTES, decode_for_log, indent, short_id
from privy._relay import (
    DEFAULT_TOKEN_TTL_SECONDS,
    RelayCredential,
    RelayTokenError,
    TokenProvider,
    create_listen_url,
    redact_relay_secrets,
)
from privy.executor import execute, seed_inprocess_globals, set_echo_output
from privy.info import LISTENER_INFO_KIND, collect_listener_info
from privy.protocol import ExecRequest, ExecResponse
from privy.proxy import PROXY_KIND, ProxyRequest, handle_proxy_request
from privy.screen import ScreenManager
from privy.terminal import TerminalManager
from privy.transfer import FILE_TRANSFER_KIND, handle_transfer_request

CONTROL_CHANNEL_BODY_LIMIT = 64 * 1024


def _ensure_default_logging() -> None:
    """Attach a pretty console handler to the privy logger if nothing is set up.

    Idempotent: a flag on the logger prevents duplicate handlers on reconnect.
    """
    privy_log = logging.getLogger("privy")
    if getattr(privy_log, "_privy_handler_attached", False):
        return
    if privy_log.handlers or logging.getLogger().handlers:
        # Caller already configured logging; respect it.
        privy_log._privy_handler_attached = True  # type: ignore[attr-defined]
        return
    handler = logging.StreamHandler()
    handler.setFormatter(
        logging.Formatter(
            fmt="%(asctime)s %(levelname)-5s [%(name)s] %(message)s",
            datefmt="%H:%M:%S",
        )
    )
    privy_log.addHandler(handler)
    privy_log.setLevel(logging.INFO)
    privy_log._privy_handler_attached = True  # type: ignore[attr-defined]


log = logging.getLogger("privy.server")

_MAX_LOG_BYTES = MAX_LOG_BYTES  # truncate very long output in the console dump
_short_id = short_id
_decode_for_log = decode_for_log
_indent = indent


def _format_lifetime(seconds: int) -> str:
    if seconds >= 86400:
        return f"{seconds // 86400}d"
    if seconds >= 3600:
        return f"{seconds // 3600}h"
    if seconds >= 60:
        return f"{seconds // 60}m"
    return f"{seconds}s"


def _log_request(req: ExecRequest, request_id: Any) -> None:
    rid = _short_id(request_id)
    if req.action in ("poll", "cancel"):
        # One line — a long-running job produces many of these.
        log.debug("▶ %s %s job=%s wait=%ss", req.action.upper(), rid, _short_id(req.job_id), req.wait_s)
        return
    code_preview = (
        req.code if len(req.code) <= _MAX_LOG_BYTES else req.code[:_MAX_LOG_BYTES] + "\n… [truncated]"
    )
    msg = (
        f"\n┌── ▶ {req.action.upper():<7}{rid}  kind={req.kind}  mode={req.mode}  "
        f"timeout={req.timeout_s}s\n"
        f"{_indent(code_preview, '│   ')}\n"
        f"└────────────────────────────────────────────────"
    )
    log.info(msg)


def _log_response(resp: ExecResponse, request_id: Any) -> None:
    rid = _short_id(request_id)
    if resp.state == "running":
        # Job accepted, or still going — nothing interesting to dump yet.
        log.debug("◀ %s job=%s state=running", rid, _short_id(resp.job_id))
        return
    status = "✓" if resp.exit_code == 0 and not resp.timed_out else "✗"
    header = (
        f"\n┌── ◀ RESPONSE {rid}  {status} exit={resp.exit_code}  "
        f"{resp.duration_ms}ms"
        + ("  timed_out" if resp.timed_out else "")
        + (f"  error={resp.error}" if resp.error else "")
        + (f"  job={_short_id(resp.job_id)}" if resp.job_id else "")
    )
    parts = [header]
    stdout_text = _decode_for_log(resp.stdout)
    stderr_text = _decode_for_log(resp.stderr)
    parts.append("│ stdout:")
    parts.append(_indent(stdout_text, "│   "))
    parts.append("│ stderr:")
    parts.append(_indent(stderr_text, "│   "))
    parts.append("└────────────────────────────────────────────────")
    log.info("\n".join(parts))


class RelayServer:
    """Long-running listener that executes requests arriving via Azure Relay.

    The caller passes credentials explicitly — the class never reads files or
    environment variables.

    Example (Fabric notebook)::

        from privy import RelayServer
        RelayServer(
            namespace="my-relay",
            path="demo",
            keyrule="demo-listen-send",
            key="<primary-key>",
            # Expose this cell's live `spark`/`sc` to mode="inprocess" requests.
            inprocess_globals={"spark": spark, "sc": sc},
        ).serve_forever()
    """

    def __init__(
        self,
        *,
        namespace: str,
        path: str,
        keyrule: str | None = None,
        key: str | None = None,
        token: TokenProvider | None = None,
        ttl_seconds: int = DEFAULT_TOKEN_TTL_SECONDS,
        max_workers: int = 32,
        recv_timeout_s: float = 1.0,
        proxy_target: str | None = None,
        inprocess_globals: dict[str, Any] | None = None,
        echo_output: bool = True,
        screen: bool | None = None,
        screen_manager: ScreenManager | None = None,
    ) -> None:
        # NOTE: a long-polling ``action="poll"`` occupies a worker for the
        # duration of its wait, so the pool must comfortably exceed the number
        # of concurrent clients (e.g. dbt threads).
        self._credential = RelayCredential(
            namespace=namespace,
            path=path,
            keyrule=keyrule,
            key=key,
            token=token,
            ttl_seconds=ttl_seconds,
        )
        self._max_workers = max_workers
        self._recv_timeout_s = recv_timeout_s
        self._proxy_target = proxy_target
        self._token_expires_at: int | None = None
        self._started_at = time.time()
        self._terminals = TerminalManager()
        self._screens = screen_manager if screen_manager is not None else ScreenManager(enabled=screen)

        # Output of every job is copied to this process's stdout/stderr (prefixed
        # with the job id) as it is produced; pass False for shared/sensitive logs.
        set_echo_output(echo_output)

        if inprocess_globals:
            # Lets the host notebook expose live objects (e.g. Fabric's
            # `spark`/`sc`) to code later submitted with mode="inprocess".
            seed_inprocess_globals(inprocess_globals)

        self._stop = threading.Event()
        self._listening = threading.Event()
        self._pool: ThreadPoolExecutor | None = None
        # The control websocket is a single byte stream: only one writer at a
        # time may emit a (response frame, body frame) pair.
        self._send_lock = threading.Lock()

    # ---- lifecycle -----------------------------------------------------

    def stop(self) -> None:
        """Signal the serve loop to exit after the current iteration."""
        self._stop.set()
        self._terminals.close()
        self._screens.close()

    def wait_until_listening(self, timeout: float | None = None) -> bool:
        """Block until the listener websocket is connected (useful for tests)."""
        return self._listening.wait(timeout)

    def serve_forever(self) -> None:
        """Run the listen loop forever, reconnecting with exponential backoff."""
        _ensure_default_logging()
        backoff = 1.0
        self._pool = ThreadPoolExecutor(max_workers=self._max_workers, thread_name_prefix="privy-worker")
        log.info("Screen Control: %s", self._screens.describe())
        try:
            while not self._stop.is_set():
                try:
                    self._serve_once()
                    backoff = 1.0
                except KeyboardInterrupt:
                    log.info("Exiting listener.")
                    return
                except RelayTokenError:
                    raise
                except Exception as exc:  # noqa: BLE001
                    log.warning(
                        "Listener error (%s: %s). Reconnecting in %ss…",
                        type(exc).__name__,
                        redact_relay_secrets(str(exc)),
                        backoff,
                    )
                    if self._stop.wait(backoff):
                        return
                    backoff = min(backoff * 2, 30.0)
        finally:
            self._terminals.close()
            self._screens.close()
            if self._pool is not None:
                self._pool.shutdown(wait=False, cancel_futures=True)
                self._pool = None
            self._listening.clear()

    # ---- internals -----------------------------------------------------

    def _listen_url(self) -> str:
        token, claims = self._credential.resolve()
        self._token_expires_at = claims["se"]
        return create_listen_url(
            self._credential.namespace,
            self._credential.path,
            token,
        )

    def _serve_once(self) -> None:
        ws = websocket.create_connection(self._listen_url())
        ws.settimeout(self._recv_timeout_s)
        responses: queue.Queue[tuple[Any, str]] = queue.Queue(maxsize=self._max_workers * 2)
        self._listening.set()
        remaining = max(0, (self._token_expires_at or 0) - int(time.time()))
        log.info(
            "Listening on Azure Relay: wss://%s/$hc/%s (token valid for %s)",
            self._credential.namespace,
            self._credential.path,
            _format_lifetime(remaining),
        )

        try:
            while not self._stop.is_set():
                self._flush_control_responses(ws, responses)
                if not self._control_readable(ws):
                    continue
                try:
                    raw = ws.recv()
                except websocket.WebSocketTimeoutException:
                    continue
                if raw is None or raw == "":
                    log.warning("Control channel closed by peer.")
                    return

                try:
                    frame: dict[str, Any] = json.loads(raw)
                except json.JSONDecodeError:
                    log.debug("Dropping non-JSON control frame: %r", raw)
                    continue

                accept_meta = frame.get("accept") if isinstance(frame, dict) else None
                if isinstance(accept_meta, dict):
                    # A sender opened a WebSocket; it is accepted on its own thread.
                    self._screens.accept(accept_meta)
                    continue

                req_meta = frame.get("request")
                if not req_meta:
                    log.debug("Ignoring non-request frame: %s", frame)
                    continue

                if "method" in req_meta:
                    # Inline mode: body (if any) comes on the same control
                    # socket, and the response goes back on it too. Read the
                    # body here (ordering matters), then execute off-thread.
                    self._handle_inline(ws, req_meta, response_queue=responses)
                else:
                    # Rendezvous mode: hand off to a worker which opens a
                    # dedicated sub-websocket per request, leaving the
                    # listener free to accept more traffic.
                    if self._pool is None:  # pragma: no cover
                        raise RuntimeError("worker pool not initialised")
                    self._pool.submit(self._handle_rendezvous, req_meta)
        finally:
            self._listening.clear()
            try:
                ws.close()
            except Exception:  # pragma: no cover
                pass

    # Each handler below follows the same three-step shape:
    #   1) read the optional body from `opws`
    #   2) execute the request
    #   3) write a response frame (+ body frame) back on `opws`

    def _control_readable(self, ws: websocket.WebSocket) -> bool:
        sock = ws.sock
        if sock is None:
            raise websocket.WebSocketConnectionClosedException("control socket is closed")
        pending = getattr(sock, "pending", None)
        if pending is not None and pending():
            return True
        return bool(select.select([sock], [], [], max(0.001, min(self._recv_timeout_s, 0.025)))[0])

    def _flush_control_responses(
        self, ws: websocket.WebSocket, responses: queue.Queue[tuple[Any, str]]
    ) -> None:
        for _ in range(self._max_workers * 2):
            try:
                request_id, body = responses.get_nowait()
            except queue.Empty:
                break
            self._send_response(ws, request_id, body)

    def _handle_inline(
        self,
        ws: websocket.WebSocket,
        req_meta: dict[str, Any],
        *,
        response_queue: queue.Queue[tuple[Any, str]] | None = None,
    ) -> None:
        try:
            payload_raw = self._maybe_recv_body(ws, req_meta)
        except Exception as exc:  # noqa: BLE001
            log.exception("inline body read failed: %s", exc)
            return

        request_id = req_meta.get("id")

        def work() -> None:
            try:
                result = self._execute(payload_raw, request_id=request_id)
                body = result if isinstance(result, str) else result.to_json()
                if response_queue is not None and len(body.encode("utf-8")) <= CONTROL_CHANNEL_BODY_LIMIT:
                    # SSL sockets must not send in a worker while the control loop receives.
                    response_queue.put((request_id, body), timeout=self._recv_timeout_s)
                else:
                    self._send_inline_response(ws, req_meta, request_id, body)
            except Exception as exc:  # noqa: BLE001
                log.error(
                    "inline request handler crashed (%s: %s)",
                    type(exc).__name__,
                    redact_relay_secrets(str(exc)),
                )

        if self._pool is None:  # pragma: no cover - defensive
            work()
        else:
            self._pool.submit(work)

    def _handle_rendezvous(self, req_meta: dict[str, Any]) -> None:
        addr = req_meta.get("address")
        if not addr:
            log.warning("Rendezvous request missing address; dropping.")
            return
        try:
            opws = websocket.create_connection(addr)
        except Exception as exc:  # noqa: BLE001
            log.error(
                "failed to open rendezvous %s: %s",
                redact_relay_secrets(addr),
                redact_relay_secrets(str(exc)),
            )
            return
        try:
            try:
                first_raw = opws.recv()
            except Exception as exc:  # noqa: BLE001
                log.exception("rendezvous recv failed: %s", exc)
                return
            try:
                first = json.loads(first_raw) if first_raw else {}
            except json.JSONDecodeError:
                log.warning("rendezvous first frame not JSON: %r", first_raw)
                return
            inner = first.get("request", {})
            payload_raw = self._maybe_recv_body(opws, inner)
            result = self._execute(payload_raw, request_id=inner.get("id") or req_meta.get("id"))
            if isinstance(result, str):
                self._send_response(opws, inner.get("id") or req_meta.get("id"), result)
            else:
                self._send_response(opws, inner.get("id") or req_meta.get("id"), result.to_json())
        finally:
            try:
                opws.close()
            except Exception:  # pragma: no cover
                pass

    def _send_inline_response(
        self,
        control_ws: websocket.WebSocket,
        req_meta: dict[str, Any],
        request_id: Any,
        body_json: str,
    ) -> None:
        if len(body_json.encode("utf-8")) <= CONTROL_CHANNEL_BODY_LIMIT:
            with self._send_lock:
                self._send_response(control_ws, request_id, body_json)
            return

        address = req_meta.get("address")
        if not isinstance(address, str) or not address:
            raise RuntimeError("large inline response is missing its rendezvous address")
        try:
            response_ws = websocket.create_connection(address)
        except Exception as exc:  # noqa: BLE001
            raise RuntimeError(
                f"cannot open response rendezvous ({type(exc).__name__}: {redact_relay_secrets(str(exc))})"
            ) from None
        try:
            self._send_response(response_ws, request_id, body_json)
        finally:
            try:
                response_ws.close()
            except Exception:  # pragma: no cover
                pass

    @staticmethod
    def _maybe_recv_body(ws: websocket.WebSocket, meta: dict[str, Any]) -> str | None:
        if not meta.get("body"):
            return None
        body = ws.recv()
        if isinstance(body, bytes):
            body = body.decode("utf-8", "replace")
        return body

    @staticmethod
    def _send_response(ws: websocket.WebSocket, request_id: Any, body_json: str) -> None:
        frame = {
            "response": {
                "requestId": request_id,
                "body": True,
                "statusCode": 200,
                "responseHeaders": {"Content-Type": "application/json"},
            }
        }
        ws.send(json.dumps(frame))
        ws.send(body_json)

    def _execute(self, payload_raw: str | None, *, request_id: Any) -> ExecResponse | str:
        """Execute a request. Returns ExecResponse for code, or JSON string for proxy."""
        if not payload_raw:
            return ExecResponse.from_output(
                exit_code=2,
                stdout=b"",
                stderr=b"empty request body\n",
                duration_ms=0,
                error="empty_body",
            )

        # Check if this is an HTTP proxy request
        try:
            raw_obj = json.loads(payload_raw)
            if isinstance(raw_obj, dict) and raw_obj.get("kind") == LISTENER_INFO_KIND:
                # Hubs probe with this often; keep it out of the INFO log.
                log.debug("INFO request %s", _short_id(request_id))
                return json.dumps(
                    collect_listener_info(
                        started_at=self._started_at,
                        proxy_enabled=bool(self._proxy_target),
                        terminal_capabilities=self._terminals.capabilities(),
                        screen_capabilities=self._screens.capabilities(),
                    )
                )
            if isinstance(raw_obj, dict) and raw_obj.get("kind") == "terminal":
                return json.dumps(self._terminals.handle(raw_obj))
            if isinstance(raw_obj, dict) and raw_obj.get("kind") == FILE_TRANSFER_KIND:
                log.info("FILE %s %s", raw_obj.get("action", "unknown"), raw_obj.get("path", ""))
                return handle_transfer_request(payload_raw).to_json()
            if isinstance(raw_obj, dict) and raw_obj.get("kind") == PROXY_KIND and self._proxy_target:
                proxy_req = ProxyRequest.from_json(payload_raw)
                log.info("PROXY %s %s → %s", proxy_req.method, proxy_req.path, self._proxy_target)
                proxy_resp = handle_proxy_request(proxy_req, self._proxy_target)
                return proxy_resp.to_json()
        except (json.JSONDecodeError, KeyError):
            pass

        try:
            req = ExecRequest.from_json(payload_raw)
        except Exception as exc:  # noqa: BLE001
            return ExecResponse.from_output(
                exit_code=2,
                stdout=b"",
                stderr=f"invalid request: {exc}\n".encode(),
                duration_ms=0,
                error="bad_request",
            )
        _log_request(req, request_id)
        resp = execute(req)
        _log_response(resp, request_id)
        return resp
