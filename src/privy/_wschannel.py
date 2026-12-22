"""A WebSocket message channel that many threads can use, with one thread touching the socket.

Python's ssl module must not read and write one socket from two threads at once (the listener's
control loop works around the same limit). :class:`WebSocketChannel` therefore owns its socket in
a single pump thread: it waits for readability with ``select``, wakes up through a socket pair when
a message is queued for sending, and reads incoming frames in short slices so that a small
outgoing message (a key press) never waits behind a large incoming one (a screen update).
websocket-client keeps partial-frame state across read timeouts, so a sliced read resumes where
it stopped.
"""

from __future__ import annotations

import collections
import logging
import select
import socket
import threading
import time
from typing import Any, Union

import websocket

from privy._relay import redact_relay_secrets

log = logging.getLogger(__name__)

Message = Union[str, bytes]

#: Longest a single read waits before the pump checks for queued sends again.
READ_SLICE_S = 0.02
#: Sends block (with this timeout) so that a frame is never left half-written.
SEND_TIMEOUT_S = 30.0
#: How long a closing channel waits for the peer to answer its close frame.
CLOSE_REPLY_S = 2.0
DEFAULT_MAX_INBOX_BYTES = 64 * 1024 * 1024
DEFAULT_MAX_OUTBOX_BYTES = 64 * 1024 * 1024


class ChannelClosed(ConnectionError):
    """The channel is closed; the message says why."""


class WebSocketChannel:
    """Bidirectional text/binary messages over one connected ``websocket.WebSocket``."""

    def __init__(
        self,
        ws: Any,
        *,
        name: str = "channel",
        max_inbox_bytes: int = DEFAULT_MAX_INBOX_BYTES,
        max_outbox_bytes: int = DEFAULT_MAX_OUTBOX_BYTES,
    ) -> None:
        self._ws = ws
        self._max_inbox_bytes = max_inbox_bytes
        self._max_outbox_bytes = max_outbox_bytes
        self._cond = threading.Condition()
        self._inbox: collections.deque[Message] = collections.deque()
        self._inbox_bytes = 0
        self._outbox: collections.deque[Message] = collections.deque()
        self._outbox_bytes = 0
        self._closing: str | None = None
        self._reason: str | None = None
        self._fragments: list[bytes] = []
        self._fragment_opcode = 0
        self.last_received = time.monotonic()
        self.bytes_sent = 0
        self.bytes_received = 0
        self._wake_r, self._wake_w = socket.socketpair()
        self._wake_r.setblocking(False)
        self._wake_w.setblocking(False)
        self._thread = threading.Thread(target=self._run, name=f"privy-ws-{name}", daemon=True)
        self._thread.start()

    # ---- public API -------------------------------------------------------------------

    @property
    def closed(self) -> bool:
        with self._cond:
            return self._reason is not None

    @property
    def closed_reason(self) -> str | None:
        with self._cond:
            return self._reason

    def send(self, message: Message) -> None:
        """Queue one text (``str``) or binary (``bytes``) message; raises :class:`ChannelClosed`."""
        size = len(message)
        with self._cond:
            if self._reason is not None or self._closing is not None:
                raise ChannelClosed(self._reason or self._closing or "closed")
            if self._outbox_bytes + size > self._max_outbox_bytes:
                raise ChannelClosed("send buffer is full")
            self._outbox.append(message)
            self._outbox_bytes += size
        self._wake()

    def recv(self, timeout: float | None = None) -> Message | None:
        """The next message, or ``None`` after ``timeout``; raises :class:`ChannelClosed`."""
        deadline = None if timeout is None else time.monotonic() + timeout
        with self._cond:
            while not self._inbox:
                if self._reason is not None:
                    raise ChannelClosed(self._reason)
                remaining = None if deadline is None else deadline - time.monotonic()
                if remaining is not None and remaining <= 0:
                    return None
                self._cond.wait(remaining)
            message = self._inbox.popleft()
            self._inbox_bytes -= len(message)
            return message

    def pending_send_bytes(self) -> int:
        with self._cond:
            return self._outbox_bytes

    def close(self, reason: str = "closed") -> None:
        """Send what is queued, then a close frame. Idempotent and non-blocking."""
        with self._cond:
            if self._reason is not None or self._closing is not None:
                return
            self._closing = reason
        self._wake()

    def join(self, timeout: float | None = None) -> bool:
        self._thread.join(timeout)
        return not self._thread.is_alive()

    # ---- pump thread ------------------------------------------------------------------

    def _wake(self) -> None:
        try:
            self._wake_w.send(b"\0")
        except OSError:
            pass

    def _drain_wake(self) -> None:
        try:
            while self._wake_r.recv(4096):
                pass
        except OSError:
            pass

    def _finish(self, reason: str) -> None:
        with self._cond:
            if self._reason is None:
                self._reason = reason
            self._outbox.clear()
            self._outbox_bytes = 0
            self._cond.notify_all()

    def _run(self) -> None:
        reason = "closed"
        try:
            reason = self._pump()
        except Exception as exc:  # noqa: BLE001 - any socket failure ends the channel
            reason = f"connection lost ({type(exc).__name__}: {redact_relay_secrets(str(exc))})"
        finally:
            self._finish(reason)
            try:
                self._ws.shutdown()
            except Exception:  # noqa: BLE001 - already broken
                pass
            for sock in (self._wake_r, self._wake_w):
                try:
                    sock.close()
                except OSError:
                    pass

    def _pump(self) -> str:
        sock = self._ws.sock
        if sock is None:
            return "connection is not open"
        while True:
            self._flush(sock)
            with self._cond:
                closing = self._closing if not self._outbox else None
            if closing is not None:
                sock.settimeout(SEND_TIMEOUT_S)
                try:
                    self._ws.send_close(websocket.STATUS_NORMAL, b"")
                except Exception:  # noqa: BLE001 - the peer may already be gone
                    return closing
                self._await_close_reply(sock)
                return closing
            pending = getattr(sock, "pending", None)
            if not (pending is not None and pending()):
                readable, _, _ = select.select([sock, self._wake_r], [], [], 1.0)
                if self._wake_r in readable:
                    self._drain_wake()
                if sock not in readable:
                    continue
            sock.settimeout(READ_SLICE_S)
            try:
                frame = self._ws.recv_frame()
            except websocket.WebSocketTimeoutException:
                continue
            ended = self._handle(sock, frame)
            if ended is not None:
                return ended

    def _await_close_reply(self, sock: Any) -> None:
        """Read until the peer answers our close frame (briefly), so both sides see a clean close."""
        deadline = time.monotonic() + CLOSE_REPLY_S
        while (remaining := deadline - time.monotonic()) > 0:
            sock.settimeout(remaining)
            try:
                if self._ws.recv_frame().opcode == websocket.ABNF.OPCODE_CLOSE:
                    return
            except Exception:  # noqa: BLE001 - a timeout or a vanished peer ends the wait
                return

    def _flush(self, sock: Any) -> None:
        while True:
            with self._cond:
                if not self._outbox:
                    return
                message = self._outbox.popleft()
                self._outbox_bytes -= len(message)
            sock.settimeout(SEND_TIMEOUT_S)
            if isinstance(message, str):
                data = message.encode("utf-8")
                self._ws.send(data, websocket.ABNF.OPCODE_TEXT)
            else:
                data = message
                self._ws.send_binary(data)
            self.bytes_sent += len(data)

    def _handle(self, sock: Any, frame: Any) -> str | None:
        abnf = websocket.ABNF
        self.last_received = time.monotonic()
        opcode = frame.opcode
        if opcode == abnf.OPCODE_PING:
            sock.settimeout(SEND_TIMEOUT_S)
            self._ws.pong(frame.data)
            return None
        if opcode == abnf.OPCODE_PONG:
            return None
        if opcode == abnf.OPCODE_CLOSE:
            code = int.from_bytes(frame.data[:2], "big") if len(frame.data) >= 2 else None
            sock.settimeout(SEND_TIMEOUT_S)
            try:
                self._ws.send_close(websocket.STATUS_NORMAL, b"")
            except Exception:  # noqa: BLE001 - best effort
                pass
            return "closed by peer" + (f" ({code})" if code is not None else "")
        if opcode in (abnf.OPCODE_TEXT, abnf.OPCODE_BINARY):
            if self._fragments:
                return "protocol error: new message before the previous one finished"
            if frame.fin:
                return self._deliver(opcode, frame.data)
            self._fragment_opcode = opcode
            self._fragments = [frame.data]
            return None
        if opcode == abnf.OPCODE_CONT:
            if not self._fragments:
                return "protocol error: continuation without a message"
            self._fragments.append(frame.data)
            if sum(len(part) for part in self._fragments) > self._max_inbox_bytes:
                return "incoming message is too large"
            if not frame.fin:
                return None
            data = b"".join(self._fragments)
            self._fragments = []
            return self._deliver(self._fragment_opcode, data)
        return f"protocol error: unexpected opcode {opcode}"

    def _deliver(self, opcode: int, data: bytes) -> str | None:
        if opcode == websocket.ABNF.OPCODE_TEXT:
            try:
                message: Message = data.decode("utf-8")
            except UnicodeDecodeError:
                return "protocol error: text message is not UTF-8"
        else:
            message = bytes(data)
        self.bytes_received += len(data)
        with self._cond:
            if self._inbox_bytes + len(message) > self._max_inbox_bytes:
                return "receive buffer is full"
            self._inbox.append(message)
            self._inbox_bytes += len(message)
            self._cond.notify_all()
        return None
