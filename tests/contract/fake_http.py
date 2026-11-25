"""A scripted HTTP server on 127.0.0.1 for adapter tests.

Provider adapters are tested against a real socket rather than a patched
``urlopen``: status codes, timeouts, refused connections, redirects and
oversized bodies are exactly the behaviors an adapter must map correctly, and
a patched function cannot produce them faithfully.

The server replays :class:`Reply` objects in order and records every request,
so a test can assert on what the adapter actually put on the wire. It binds to
127.0.0.1 on a random free port and never touches the network.
"""

from __future__ import annotations

import json
import socket
import threading
import time
from collections import deque
from collections.abc import Mapping
from dataclasses import dataclass, field
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from types import TracebackType
from typing import Any, Self


@dataclass(frozen=True)
class Reply:
    """One scripted HTTP response."""

    status: int = 200
    body: bytes = b"{}"
    headers: Mapping[str, str] = field(default_factory=dict)
    content_type: str = "application/json"
    hang: bool = False  # accept the request, then never answer (until shutdown)
    drip_seconds: float = 0.0  # pause this long between single body bytes
    header_drip_seconds: float = 0.0  # pause this long between single header bytes
    declared_length: int | None = None  # lie about Content-Length
    omit_length: bool = False  # send no Content-Length (body ends at close)
    # A streamed body: each part is sent as one HTTP chunk (Transfer-Encoding:
    # chunked, which is what a streaming API uses) and flushed. When parts are
    # given, ``body`` is ignored.
    parts: tuple[bytes, ...] = ()
    part_delay_seconds: float = 0.0  # pause after each part
    cut_after_parts: bool = False  # drop the connection without ending the body
    hang_after_parts: bool = False  # send the parts, then go silent (until shutdown)


def json_reply(payload: Any, status: int = 200) -> Reply:
    return Reply(status=status, body=json.dumps(payload).encode("utf-8"))


@dataclass(frozen=True)
class Received:
    """One request as the server saw it."""

    method: str
    path: str
    headers: Mapping[str, str]
    body: bytes

    def json(self) -> Any:
        return json.loads(self.body)


class _Server(ThreadingHTTPServer):
    daemon_threads = True
    allow_reuse_address = True

    def __init__(self) -> None:
        super().__init__(("127.0.0.1", 0), _Handler)
        self.replies: deque[Reply] = deque()
        self.requests: list[Received] = []
        self.release = threading.Event()


class _Handler(BaseHTTPRequestHandler):
    server: _Server

    def log_message(self, format: str, *args: Any) -> None:
        return  # keep test output clean

    def _handle(self) -> None:
        length = int(self.headers.get("Content-Length") or 0)
        body = self.rfile.read(length) if length else b""
        self.server.requests.append(
            Received(self.command, self.path, {k.lower(): v for k, v in self.headers.items()}, body)
        )
        try:
            reply = self.server.replies.popleft()
        except IndexError:
            reply = json_reply({"error": "fake server: no scripted reply left"}, status=500)
        if reply.hang:
            self.server.release.wait(timeout=10)
            return
        try:
            if reply.header_drip_seconds:
                # A server that is slow before the body: the status line and
                # headers arrive one byte at a time, each inside any per-read
                # socket timeout.
                head = (
                    f"HTTP/1.0 {reply.status} Scripted\r\nContent-Type: {reply.content_type}\r\n"
                    f"Content-Length: {len(reply.body)}\r\n\r\n"
                ).encode("ascii")
                for index in range(len(head)):
                    self.wfile.write(head[index : index + 1])
                    self.wfile.flush()
                    if self.server.release.wait(timeout=reply.header_drip_seconds):
                        return
                self._send_body(reply)
                return
            if reply.parts:
                self.protocol_version = "HTTP/1.1"  # chunked encoding needs 1.1
                self.close_connection = True
            self.send_response(reply.status)
            self.send_header("Content-Type", reply.content_type)
            if not reply.omit_length and not reply.parts:
                declared = reply.declared_length
                self.send_header(
                    "Content-Length", str(len(reply.body) if declared is None else declared)
                )
            for key, value in reply.headers.items():
                self.send_header(key, value)
            if reply.parts:
                self._send_parts(reply)
                return
            self.end_headers()
            self._send_body(reply)
        except OSError:
            return  # the client gave up (timeout tests do this on purpose)

    def _send_body(self, reply: Reply) -> None:
        if not reply.drip_seconds:
            self.wfile.write(reply.body)
            return
        for index in range(len(reply.body)):
            self.wfile.write(reply.body[index : index + 1])
            self.wfile.flush()
            if self.server.release.wait(timeout=reply.drip_seconds):
                return

    def _send_parts(self, reply: Reply) -> None:
        self.send_header("Transfer-Encoding", "chunked")
        self.send_header("Connection", "close")
        self.end_headers()
        for part in reply.parts:
            self.wfile.write(f"{len(part):x}\r\n".encode("ascii") + part + b"\r\n")
            self.wfile.flush()
            if reply.part_delay_seconds and self.server.release.wait(
                timeout=reply.part_delay_seconds
            ):
                return
        if reply.hang_after_parts:
            self.server.release.wait(timeout=10)
            return
        if not reply.cut_after_parts:
            self.wfile.write(b"0\r\n\r\n")

    do_GET = _handle
    do_POST = _handle


class ScriptedHttpServer:
    """Context manager: start the server, script replies, inspect requests."""

    def __init__(self) -> None:
        self._server = _Server()
        self._thread = threading.Thread(
            # A short poll interval keeps shutdown (once per test) fast.
            target=self._server.serve_forever,
            kwargs={"poll_interval": 0.01},
            daemon=True,
        )

    def __enter__(self) -> Self:
        self._thread.start()
        return self

    def __exit__(
        self,
        exc_type: type[BaseException] | None,
        exc: BaseException | None,
        tb: TracebackType | None,
    ) -> None:
        self._server.release.set()
        self._server.shutdown()
        self._server.server_close()
        self._thread.join(timeout=5)

    @property
    def url(self) -> str:
        host, port = self._server.server_address[:2]
        return f"http://{host!s}:{port}"

    def enqueue(self, *replies: Reply) -> None:
        self._server.replies.extend(replies)

    @property
    def requests(self) -> list[Received]:
        return self._server.requests

    @property
    def last_request(self) -> Received:
        deadline = time.monotonic() + 2
        while not self._server.requests and time.monotonic() < deadline:
            time.sleep(0.01)  # pragma: no cover - only when a handler thread is slow
        return self._server.requests[-1]


def unused_local_url() -> str:
    """A 127.0.0.1 URL nothing is listening on (for connection-refused tests)."""
    with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as probe:
        probe.bind(("127.0.0.1", 0))
        port = probe.getsockname()[1]
    return f"http://127.0.0.1:{port}"
