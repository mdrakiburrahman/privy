"""Same-origin browser bridge to listener Screen Control sessions over Relay WebSockets.

The browser never talks to the Relay. ``POST /v1/screens`` opens a Hybrid Connection WebSocket to
an explicitly capable listener and answers with its display layout. ``/stream`` relays the
listener's messages to the page as one chunked binary response, ``/input`` and ``/control``
forward the page's events, acknowledgements, and settings, ``/files`` stages a dropped file on the
hub and uploads it with the existing verified, resumable file-transfer job, and ``/close`` ends the
session. Owner tokens travel only in JSON bodies. Frames, keystrokes, and clipboard text are never
logged or audited.
"""

from __future__ import annotations

import base64
import binascii
import getpass
import json
import logging
import ntpath
import re
import secrets
import shutil
import socket
import struct
import tempfile
import threading
import time
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

from privy._wschannel import ChannelClosed
from privy.client import RelayHTTPError
from privy.hub.jobs import SUCCEEDED
from privy.hub.leases import LeaseError
from privy.hub.purpose import normalize_purpose
from privy.hub.registry import ONLINE, TargetLookupError
from privy.hub.responses import HttpResponse, error_response
from privy.screen import PROTOCOL_VERSION, SCREEN_KIND, SETTING_NAMES, ProtocolError, parse_settings

log = logging.getLogger(__name__)

_TOKEN = re.compile(r"[A-Za-z0-9_-]{16,128}")
_PATH = re.compile(r"/v1/screens/([A-Za-z0-9_-]{16,128})/(stream|input|control|files|close)")
_RESERVED_NAME = re.compile(r"(?i)(con|prn|aux|nul|com[0-9]|lpt[0-9])(\..*)?")
_INVALID_NAME_CHARS = re.compile(r'[<>:"/\\|?*\x00-\x1f\x7f]')
MAX_SCREENS = 16
OPEN_TIMEOUT_S = 35.0
DETACHED_TTL_S = 15.0
HEARTBEAT_S = 5.0
PING_S = 15.0
CLOSED_RETENTION_S = 600.0
MAX_INPUT_BODY = 256 * 1024
MAX_CLIPBOARD_BYTES = 512 * 1024
#: JSON may spend six bytes on one character of clipboard text (``\u0001``).
MAX_CONTROL_BODY = 6 * MAX_CLIPBOARD_BYTES + 4096
UPLOAD_CHUNK_BYTES = 4 * 1024 * 1024
MAX_UPLOAD_BYTES = 4 * 1024**3
MAX_UPLOADS = 32
UPLOAD_TTL_S = 3600.0
KIND_JSON, KIND_UPDATE = 1, 2
CONTROL_ACTIONS = ("settings", "refresh", "clipboard", "clipboard_get", "pause", "resume", "presence")
_OPEN_ERRORS = {
    "capacity": (429, "screen_capacity"),
    "unsupported_version": (409, "screen_unsupported"),
    "unavailable": (409, "screen_unavailable"),
    "bad_request": (400, "invalid_request"),
}


def screen_capability(info: Any) -> dict[str, Any] | None:
    """The listener's Screen Control capability (protocol version 1), or ``None``."""
    if not isinstance(info, dict):
        return None
    capabilities = info.get("capabilities")
    capability = capabilities.get("screen") if isinstance(capabilities, dict) else None
    if not isinstance(capability, dict) or type(capability.get("version")) is not int:
        return None
    return capability if capability["version"] == PROTOCOL_VERSION else None


def frame_message(kind: int, payload: bytes) -> bytes:
    """One message of the browser stream: a kind byte, a 4-byte big-endian length, the payload."""
    return struct.pack(">BI", kind, len(payload)) + payload


def _json_frame(payload: dict[str, Any]) -> bytes:
    return frame_message(KIND_JSON, json.dumps(payload, separators=(",", ":")).encode())


def safe_file_name(value: Any) -> str | None:
    """A file name that is valid on Windows, or ``None`` when nothing usable remains."""
    if not isinstance(value, str):
        return None
    name = _INVALID_NAME_CHARS.sub("_", value.replace("\\", "/").rsplit("/", 1)[-1]).strip().rstrip(". ")
    if not name or name in (".", "..") or len(name) > 200:
        return None
    return f"_{name}" if _RESERVED_NAME.fullmatch(name) else name


def _current_user() -> str | None:
    try:
        return getpass.getuser()
    except Exception:  # noqa: BLE001 - getuser raises when no login name can be found
        return None


@dataclass
class _Upload:
    id: str
    name: str
    size: int
    path: Path
    received: int = 0
    job_id: str | None = None
    created: float = field(default_factory=time.monotonic)


@dataclass
class _Screen:
    id: str
    owner: str
    target: str
    created: float
    lease_id: str | None = None
    purpose: str | None = None
    channel: Any = None
    ready: dict[str, Any] | None = None
    opening: bool = True
    closed: bool = False
    reason: str | None = None
    closed_at: float | None = None
    generation: int = 0
    attached: bool = False
    detached_at: float | None = None
    input_seq: int = -1
    rtt_ms: float | None = None
    last_ping: float = 0.0
    uploads: dict[str, _Upload] = field(default_factory=dict)
    read_lock: threading.Lock = field(default_factory=threading.Lock)


class ScreenBridge:
    """Hub side of Screen Control: one Relay WebSocket per browser session."""

    def __init__(self, service: Any, *, staging_root: Path | None = None) -> None:
        self.service = service
        self._screens: dict[str, _Screen] = {}
        self._lock = threading.Lock()
        self._staging_root = (
            staging_root or Path(tempfile.gettempdir()) / f"privy-hub-screen-{secrets.token_hex(4)}"
        )
        self._watchdog: threading.Thread | None = None
        self._stopped = threading.Event()
        self.viewer = {"user": _current_user(), "host": socket.gethostname()}

    def set_staging_root(self, path: Path) -> None:
        """Stage dropped files under ``path``; anything left there by an earlier hub is removed."""
        shutil.rmtree(path, ignore_errors=True)
        self._staging_root = path

    # ---- routing ------------------------------------------------------------------------------

    def route(
        self,
        method: str,
        path: str,
        headers: Any,
        body: bytes,
        *,
        query: dict[str, list[str]] | None = None,
    ) -> HttpResponse | None:
        match = _PATH.fullmatch(path)
        if path != "/v1/screens" and match is None:
            return None
        if method != "POST":
            return error_response(405, "method_not_allowed", "use POST", {"Allow": "POST"})
        if headers.get("Content-Type", "").split(";", 1)[0].strip().lower() != "application/json":
            return error_response(415, "json_required", "screen operations require application/json")
        if match is not None and match[2] == "input" and len(body) > MAX_INPUT_BODY + 4096:
            return error_response(413, "payload_too_large", "screen input is limited to 256 KiB per request")
        if match is not None and match[2] == "control" and len(body) > MAX_CONTROL_BODY:
            return error_response(413, "payload_too_large", "clipboard text is limited to 512 KiB")
        try:
            args = json.loads(body)
        except (ValueError, UnicodeError):
            return error_response(400, "invalid_request", "body must be a JSON object")
        if not isinstance(args, dict) or not self._token(args.get("owner")):
            return error_response(400, "invalid_request", "a valid screen workspace owner is required")
        supplied = [v for v in (headers.get("X-Privy-Lease"), args.get("lease_id")) if v is not None]
        supplied.extend((query or {}).get("lease_id", []))
        if supplied:
            if any(not isinstance(v, str) or not v.strip() for v in supplied) or len(set(supplied)) != 1:
                return error_response(400, "invalid_argument", "provide one non-empty, consistent lease_id")
            args["lease_id"] = supplied[0]
        try:
            if match is None:
                return self._open(args)
            screen, problem = self._lookup(match[1], args["owner"], allow_closed=match[2] == "close")
            if problem is not None:
                return problem
            assert screen is not None
            action = match[2]
            if action == "stream":
                return self._stream(screen)
            if action == "input":
                return self._input(screen, args)
            if action == "control":
                return self._control(screen, args)
            if action == "files":
                return self._files(screen, args)
            return self._close(screen, "viewer_closed")
        except TargetLookupError as exc:
            return error_response(404, "unknown_target", str(exc))
        except LeaseError as exc:
            return HttpResponse(
                exc.status,
                {
                    "error": {
                        "code": exc.code,
                        "message": str(exc),
                        **({"details": exc.details} if exc.details is not None else {}),
                    }
                },
            )
        except ProtocolError as exc:
            return error_response(400, "invalid_request", str(exc))
        except ChannelClosed:
            return error_response(410, "screen_closed", "The screen session has ended. Connect again.")

    @staticmethod
    def _token(value: Any) -> bool:
        return isinstance(value, str) and _TOKEN.fullmatch(value) is not None

    def _lookup(
        self, screen_id: str, owner: str, *, allow_closed: bool
    ) -> tuple[_Screen | None, HttpResponse | None]:
        with self._lock:
            screen = self._screens.get(screen_id)
        if screen is None:
            return None, error_response(
                404, "screen_missing", "This screen session no longer belongs to this hub. Connect again."
            )
        if not secrets.compare_digest(screen.owner, owner):
            return None, error_response(403, "forbidden", "screen session belongs to another workspace")
        if screen.closed and not allow_closed:
            return None, error_response(
                410, "screen_closed", f"The screen session has ended ({screen.reason or 'closed'})."
            )
        if screen.opening and not allow_closed:
            return None, error_response(409, "screen_connecting", "The screen session is still connecting.")
        return screen, None

    # ---- open -----------------------------------------------------------------------------------

    def _open(self, args: dict[str, Any]) -> HttpResponse:
        try:
            purpose = normalize_purpose(args.get("purpose"))
        except ValueError as exc:
            return error_response(400, "invalid_argument", str(exc))
        request_id, target_id = args.get("request_id"), args.get("target")
        if not self._token(request_id) or not isinstance(target_id, str):
            return error_response(400, "invalid_request", "request_id and an exact target ID are required")
        settings = parse_settings({name: args[name] for name in SETTING_NAMES if name in args})
        target = self.service.registry.resolve(target_id)
        if target.id != target_id:
            return error_response(400, "invalid_target", "use the exact target ID")
        probe = self.service.registry.probe(target, refresh=True)
        if probe.status != ONLINE or screen_capability(probe.info) is None:
            return error_response(
                409,
                "screen_unavailable",
                "This listener is offline or does not offer Screen Control. It needs a privy release with Screen "
                "Control on Windows, running in an interactive desktop session without --no-screen.",
            )
        usage = self.service.leases.use(target_id, args.get("lease_id"), origin="ui")
        if purpose is None:
            purpose = usage["purpose"]
        now = time.monotonic()
        with self._lock:
            existing = self._screens.get(request_id)
            if existing is not None:
                if existing.owner != args["owner"] or existing.target != target_id:
                    return error_response(403, "forbidden", "screen session belongs to another workspace")
                return error_response(
                    409,
                    "already_opened",
                    "This screen request already exists. Disconnect it; do not resubmit.",
                )
            if sum(1 for s in self._screens.values() if not s.closed) >= MAX_SCREENS:
                return error_response(
                    429, "screen_capacity", "Screen Control capacity reached; disconnect a session."
                )
            screen = _Screen(
                request_id, args["owner"], target_id, now, lease_id=args.get("lease_id"), purpose=purpose
            )
            self._screens[request_id] = screen
            self._ensure_watchdog()
        try:
            channel = self.service.registry.client(target).open_channel(
                timeout_s=OPEN_TIMEOUT_S, name=f"screen-{request_id[:8]}"
            )
        except RelayHTTPError as exc:
            self._mark_closed(screen, "connect_failed")
            log.warning("Screen Control connect to %s failed: %s", target_id, exc)
            if exc.status_code in (403, 404):
                return error_response(
                    409,
                    "screen_refused",
                    "The listener refused the connection: Screen Control may be off there (--no-screen), "
                    "or this hub's key lacks Send rights.",
                )
            return error_response(
                502, "relay_unavailable", "Could not open a Relay connection to the listener. Try again."
            )
        hello = {
            "type": "hello",
            "kind": SCREEN_KIND,
            "protocol_version": PROTOCOL_VERSION,
            "session": request_id,
            "viewer": self.viewer,
            **settings.describe(),
        }
        ready: dict[str, Any] | None = None
        failure: HttpResponse | None = None
        try:
            channel.send(json.dumps(hello))
            reply = channel.recv(OPEN_TIMEOUT_S)
            message = json.loads(reply) if isinstance(reply, str) else None
            if isinstance(message, dict) and message.get("type") == "ready":
                ready = message
            elif isinstance(message, dict) and message.get("type") == "error":
                status, code = _OPEN_ERRORS.get(str(message.get("code")), (502, "screen_failed"))
                failure = error_response(status, code, str(message.get("message") or "The listener refused."))
            else:
                failure = error_response(
                    502, "screen_failed", "The listener did not start a screen session in time."
                )
        except (ChannelClosed, ValueError):
            failure = error_response(502, "screen_failed", "The listener closed the screen connection.")
        if failure is not None or ready is None:
            channel.close()
            self._mark_closed(screen, "open_failed")
            return failure or error_response(502, "screen_failed", "The listener did not start a session.")
        with self._lock:
            screen.channel, screen.ready, screen.opening = channel, ready, False
            screen.detached_at = screen.last_ping = time.monotonic()
            cancelled = screen.closed
        if cancelled:
            self._send(screen, {"type": "close"})
            channel.close()
            return error_response(409, "screen_closed", "The screen session was closed while connecting.")
        self.service.metrics.purposes.record(target_id, purpose)
        self.service.jobs.audit.record(
            "screen.open",
            target=target_id,
            screen_id=request_id,
            display=ready.get("display"),
            view_only=settings.view_only,
        )
        log.info(
            "Screen Control: opened %s on %s (display %s, %s)",
            request_id[:8],
            target_id,
            ready.get("display"),
            "view only" if settings.view_only else "control",
        )
        result = {key: value for key, value in ready.items() if key != "type"}
        result.update({"ok": True, "screen_id": request_id, "target": target_id})
        if usage.get("lease_warning"):
            result["lease_warning"] = usage["lease_warning"]
        return HttpResponse(200, result)

    # ---- live session ---------------------------------------------------------------------------

    def _stream(self, screen: _Screen) -> HttpResponse:
        with self._lock:
            screen.generation += 1
            generation = screen.generation
            screen.attached, screen.detached_at = True, None
        if generation > 1:
            self._send(screen, {"type": "refresh"})

        def body(write: Any) -> None:
            try:
                write(_json_frame({"type": "attached", "generation": generation}))
                last_write = time.monotonic()
                while True:
                    with screen.read_lock:
                        if screen.generation != generation:
                            return
                        if screen.closed:
                            write(_json_frame({"type": "closed", "reason": screen.reason}))
                            return
                        try:
                            message = screen.channel.recv(0.5)
                        except ChannelClosed as exc:
                            reason = self._mark_closed(screen, f"listener_disconnected: {exc}")
                            write(_json_frame({"type": "closed", "reason": reason}))
                            return
                    now = time.monotonic()
                    if message is None:
                        if now - last_write >= HEARTBEAT_S:
                            write(_json_frame({"type": "heartbeat", "rtt_ms": screen.rtt_ms}))
                            last_write = now
                        continue
                    if isinstance(message, bytes):
                        write(frame_message(KIND_UPDATE, message))
                        last_write = now
                        continue
                    try:
                        parsed = json.loads(message)
                    except ValueError:
                        continue
                    kind = parsed.get("type") if isinstance(parsed, dict) else None
                    if kind == "pong":
                        sent = parsed.get("t")
                        if isinstance(sent, (int, float)):
                            screen.rtt_ms = round(time.monotonic() * 1000 - sent, 1)
                        continue
                    if kind == "closed":
                        reason = self._mark_closed(screen, str(parsed.get("reason") or "closed"))
                        write(_json_frame({"type": "closed", "reason": reason}))
                        return
                    write(frame_message(KIND_JSON, message.encode()))
                    last_write = now
            finally:
                with self._lock:
                    if screen.generation == generation:
                        screen.attached, screen.detached_at = False, time.monotonic()

        return HttpResponse(
            200,
            content_type="application/octet-stream",
            stream=body,
            note=f"screen stream {screen.id[:8]}",
            quiet=True,
        )

    def _input(self, screen: _Screen, args: dict[str, Any]) -> HttpResponse:
        seq, epoch, ack = args.get("seq"), args.get("epoch"), args.get("ack")
        events = args.get("events", [])
        if type(seq) is not int or seq < 0:
            return error_response(400, "invalid_request", "seq must be a non-negative integer")
        if not isinstance(events, list) or len(events) > 512:
            return error_response(400, "invalid_request", "events must be a list of at most 512 events")
        if ack is not None and (type(ack) is not int or ack < 0):
            return error_response(400, "invalid_request", "ack must be a non-negative integer")
        with self._lock:
            duplicate = seq <= screen.input_seq
            if not duplicate:
                screen.input_seq = seq
        if not duplicate:
            if events:
                self._send(screen, {"type": "input", "epoch": epoch, "seq": seq, "events": events})
            if ack is not None:
                self._send(screen, {"type": "ack", "seq": ack})
        return HttpResponse(200, {"ok": True, "duplicate": duplicate}, quiet=True)

    def _control(self, screen: _Screen, args: dict[str, Any]) -> HttpResponse:
        action = args.get("action")
        if action not in CONTROL_ACTIONS:
            return error_response(
                400, "invalid_request", f"action must be one of {', '.join(CONTROL_ACTIONS)}"
            )
        message: dict[str, Any] = {"type": action}
        if action == "settings":
            changes = {name: args[name] for name in SETTING_NAMES if name in args}
            parse_settings(changes)
            message.update(changes)
            self.service.leases.use(screen.target, args.get("lease_id") or screen.lease_id, origin="ui")
        elif action == "clipboard":
            text = args.get("text")
            if not isinstance(text, str) or len(text.encode("utf-8", "surrogatepass")) > MAX_CLIPBOARD_BYTES:
                return error_response(
                    400, "invalid_request", "clipboard text must be a string of at most 512 KiB"
                )
            message["text"] = text
        self._send(screen, message)
        return HttpResponse(200, {"ok": True}, quiet=action in ("presence", "refresh"))

    def _close(self, screen: _Screen, reason: str) -> HttpResponse:
        with self._lock:
            already = screen.closed
        if not already:
            self._send(screen, {"type": "close"}, quiet=True)
            self._mark_closed(screen, reason)
        return HttpResponse(200, {"ok": True, "state": "closed", "reason": screen.reason})

    def _send(self, screen: _Screen, message: dict[str, Any], *, quiet: bool = False) -> None:
        channel = screen.channel
        if channel is None:
            return
        try:
            channel.send(json.dumps(message, separators=(",", ":")))
        except ChannelClosed:
            if not quiet:
                self._mark_closed(screen, channel.closed_reason or "listener_disconnected")
                raise

    def _mark_closed(self, screen: _Screen, reason: str) -> str:
        with self._lock:
            if screen.closed:
                return screen.reason or reason
            screen.closed, screen.reason, screen.closed_at = True, reason, time.monotonic()
            uploads = [u for u in screen.uploads.values() if u.job_id is None]
            for upload in uploads:
                screen.uploads.pop(upload.id, None)
        if screen.channel is not None:
            screen.channel.close(reason)
        for upload in uploads:
            self._discard(upload)
        if not screen.opening:
            self.service.jobs.audit.record(
                "screen.close",
                target=screen.target,
                screen_id=screen.id,
                reason=reason,
                duration_s=round(time.monotonic() - screen.created, 1),
            )
            log.info("Screen Control: closed %s on %s (%s)", screen.id[:8], screen.target, reason)
        return reason

    # ---- dropped files --------------------------------------------------------------------------

    def _files(self, screen: _Screen, args: dict[str, Any]) -> HttpResponse:
        action = args.get("action")
        if action == "begin":
            name, size = safe_file_name(args.get("name")), args.get("size")
            if name is None:
                return error_response(400, "invalid_request", "name must be a usable file name")
            if type(size) is not int or not 0 <= size <= MAX_UPLOAD_BYTES:
                return error_response(400, "invalid_request", "size must be from 0 bytes to 4 GiB")
            upload_id = secrets.token_urlsafe(12)
            directory = self._staging_root / screen.id[:16] / upload_id
            directory.mkdir(parents=True, mode=0o700)
            path = directory / name
            path.touch(mode=0o600)
            with self._lock:
                if len(screen.uploads) >= MAX_UPLOADS:
                    shutil.rmtree(directory, ignore_errors=True)
                    return error_response(429, "upload_capacity", "Too many uploads in progress.")
                screen.uploads[upload_id] = _Upload(upload_id, name, size, path)
            return HttpResponse(
                200, {"ok": True, "upload_id": upload_id, "name": name, "chunk_bytes": UPLOAD_CHUNK_BYTES}
            )
        upload = screen.uploads.get(args.get("upload_id")) if isinstance(args.get("upload_id"), str) else None
        if upload is None:
            return error_response(404, "upload_missing", "This upload is no longer staged on the hub.")
        if action == "chunk":
            offset, data = args.get("offset"), args.get("data_b64")
            if upload.job_id is not None or type(offset) is not int or offset != upload.received:
                return error_response(
                    409,
                    "upload_offset",
                    "Send chunks in order from the staged size.",
                    {"X-Privy-Received": str(upload.received)},
                )
            if not isinstance(data, str) or len(data) > (UPLOAD_CHUNK_BYTES * 4) // 3 + 4:
                return error_response(400, "invalid_request", "data_b64 must hold at most 4 MiB")
            try:
                chunk = base64.b64decode(data, validate=True)
            except (binascii.Error, ValueError):
                return error_response(400, "invalid_request", "data_b64 must be base64")
            if upload.received + len(chunk) > upload.size:
                return error_response(400, "invalid_request", "the chunk goes past the declared size")
            with upload.path.open("ab") as stream:
                stream.write(chunk)
            upload.received += len(chunk)
            return HttpResponse(200, {"ok": True, "received": upload.received}, quiet=True)
        if action == "commit":
            return self._commit(screen, upload, args)
        if action == "cancel":
            if upload.job_id is not None:
                return error_response(409, "upload_running", "This upload is already being transferred.")
            with self._lock:
                screen.uploads.pop(upload.id, None)
            self._discard(upload)
            return HttpResponse(200, {"ok": True})
        return error_response(400, "invalid_request", "action must be begin, chunk, commit, or cancel")

    def _commit(self, screen: _Screen, upload: _Upload, args: dict[str, Any]) -> HttpResponse:
        if upload.received != upload.size:
            return error_response(
                409, "upload_incomplete", f"Only {upload.received} of {upload.size} bytes arrived."
            )
        if upload.job_id is not None:
            job = self.service.jobs.get(upload.job_id)
            if not job.done:
                return error_response(409, "upload_running", "This upload is already being transferred.")
        directory, name, overwrite = (
            args.get("directory"),
            args.get("name", upload.name),
            args.get("overwrite", False),
        )
        if (
            not isinstance(directory, str)
            or not ntpath.isabs(directory)
            or "\0" in directory
            or len(directory) > 1024
        ):
            return error_response(400, "invalid_request", "directory must be an absolute Windows folder path")
        if safe_file_name(name) != name:
            return error_response(400, "invalid_request", "name must be a valid Windows file name")
        if type(overwrite) is not bool:
            return error_response(400, "invalid_request", "overwrite must be true or false")
        remote_path = ntpath.join(directory, name)
        try:
            job_view = self.service.invoke(
                "upload_file",
                {
                    "target": screen.target,
                    "local_path": str(upload.path),
                    "remote_path": remote_path,
                    "overwrite": overwrite,
                    "wait_s": 0,
                    "purpose": screen.purpose,
                    **({"lease_id": screen.lease_id} if screen.lease_id else {}),
                },
                origin="ui",
            )
        except Exception as exc:  # noqa: BLE001 - HubError and friends carry status and code
            status, code = getattr(exc, "status", 400), getattr(exc, "code", "upload_failed")
            return error_response(status, code, str(exc))
        upload.job_id = job_view["job_id"]
        self.service.jobs.audit.record(
            "screen.upload",
            target=screen.target,
            screen_id=screen.id,
            job_id=upload.job_id,
            remote_path=remote_path,
            size=upload.size,
        )
        threading.Thread(
            target=self._settle_upload, args=(screen, upload), name="privy-screen-upload", daemon=True
        ).start()
        return HttpResponse(200, {"ok": True, "job_id": upload.job_id, "remote_path": remote_path})

    def _settle_upload(self, screen: _Screen, upload: _Upload) -> None:
        """Drop the staged copy once it reached the listener; keep it for a retry after a failure."""
        job = self.service.jobs.get(upload.job_id)
        while not job.done and not self._stopped.is_set():
            self.service.jobs.wait(job, 5.0)
        succeeded = job.state == SUCCEEDED
        with self._lock:
            if succeeded or screen.closed:
                screen.uploads.pop(upload.id, None)
                discard = True
            else:
                upload.job_id = None if job.done else upload.job_id
                discard = False
        if discard:
            self._discard(upload)

    @staticmethod
    def _discard(upload: _Upload) -> None:
        shutil.rmtree(upload.path.parent, ignore_errors=True)
        try:
            upload.path.parent.parent.rmdir()
        except OSError:
            pass

    # ---- housekeeping ---------------------------------------------------------------------------

    def _ensure_watchdog(self) -> None:
        if self._watchdog is None or not self._watchdog.is_alive():
            self._watchdog = threading.Thread(target=self._watch, name="privy-hub-screens", daemon=True)
            self._watchdog.start()

    def _watch(self) -> None:
        while not self._stopped.wait(2.0):
            now = time.monotonic()
            with self._lock:
                screens = list(self._screens.values())
            for screen in screens:
                if screen.closed:
                    if (
                        screen.closed_at is not None
                        and now - screen.closed_at > CLOSED_RETENTION_S
                        and not screen.uploads
                    ):
                        with self._lock:
                            self._screens.pop(screen.id, None)
                    continue
                if screen.opening:
                    continue
                if screen.channel.closed:
                    self._mark_closed(screen, f"listener_disconnected: {screen.channel.closed_reason}")
                elif (
                    not screen.attached
                    and screen.detached_at is not None
                    and now - screen.detached_at > DETACHED_TTL_S
                ):
                    self._send(screen, {"type": "close"}, quiet=True)
                    self._mark_closed(screen, "viewer_gone")
                elif now - screen.last_ping >= PING_S:
                    screen.last_ping = now
                    self._send(screen, {"type": "ping", "t": round(now * 1000, 1)}, quiet=True)
                for upload in list(screen.uploads.values()):
                    if upload.job_id is None and now - upload.created > UPLOAD_TTL_S:
                        with self._lock:
                            screen.uploads.pop(upload.id, None)
                        self._discard(upload)

    def close(self) -> None:
        """Close every session (hub shutdown) and remove staged files."""
        self._stopped.set()
        with self._lock:
            screens = [s for s in self._screens.values() if not s.closed]
        for screen in screens:
            self._send(screen, {"type": "close"}, quiet=True)
            self._mark_closed(screen, "hub_shutdown")
        shutil.rmtree(self._staging_root, ignore_errors=True)
