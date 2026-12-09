"""One HTTP request with one deadline, on ``http.client`` (ADR-0024, section 4.5).

A socket timeout bounds each read. A server that sends one byte every few
seconds therefore never times out, and can hold a request open for as long as
it likes. The rule here is the one ``forge/github.py`` learned in review
(ADR-0022, section 20.12): **one request has one deadline**, and every read of
the socket is given only what is left of it.

Three pieces, used by the OpenAI-compatible adapter:

* :func:`timed_response_class` and :func:`within`: the deadline. The status
  line, the headers and the body are all read through :class:`_DeadlineReader`.
* :func:`connect_seconds`: the connect phase gets a bound of its own, shorter
  than the deadline. While ``connect()`` blocks there is no socket yet that
  another thread could shut down, so a host that drops every packet would
  otherwise keep a thread until the whole provider timeout (issue #107).
* :class:`Call`, :func:`await_in_worker` and :func:`start_worker`: the worker
  thread that owns the connection, and the one thing its caller may do to it,
  which is end it.

``gateway/`` can't import ``forge/`` and should not: the two share forty
lines, not a module. The Ollama adapter keeps its own copy of the worker
thread for now: moving every adapter onto this module is a refactor of its
own, held by the contract tests, once the Bedrock adapter is merged too.

``http.client`` is used directly because of what it does not do. It follows
no redirect (a 3xx is a status like any other), reads no proxy variable, and
opens only the host it was given.
"""

from __future__ import annotations

import asyncio
import contextlib
import http.client
import io
import socket
import sys
import threading
import time
from collections.abc import Callable
from typing import Any

# How long connecting (the TCP handshake and, for https, the TLS handshake)
# may take. A host that is there answers in well under a second. One that
# drops packets answers never, and this is how long its thread lives.
DEFAULT_CONNECT_TIMEOUT_SECONDS = 10.0


def connect_seconds(connect_timeout: float, timeout: float) -> float:
    """The bound on the connect phase: never more than the whole request's."""
    return min(connect_timeout, timeout)


def within(sock: Any, deadline: float) -> None:
    """Give ``sock``'s next operation the time left until ``deadline``.

    Raises :class:`TimeoutError` if none is left.
    """
    left = deadline - time.monotonic()
    if left <= 0:
        raise TimeoutError
    sock.settimeout(left)


class _DeadlineReader(io.RawIOBase):
    """What an answer is read through: **every** ``recv`` is given only the
    time that is left until ``deadline``."""

    def __init__(self, raw: Any, sock: Any, deadline: float) -> None:
        super().__init__()
        self._raw = raw
        self._sock = sock
        self._deadline = deadline

    def readable(self) -> bool:
        return True

    def readinto(self, buffer: Any) -> int | None:
        within(self._sock, self._deadline)
        read: int | None = self._raw.readinto(buffer)
        return read

    def close(self) -> None:
        try:
            self._raw.close()
        finally:
            super().close()


class _TimedResponse(http.client.HTTPResponse):
    """An answer whose every read is bounded by :attr:`deadline`.

    ``http.client`` builds the response itself, from the socket, so the
    deadline travels on a class made for the one request.
    """

    deadline: float = 0.0

    def __init__(self, sock: Any, *args: Any, **kwargs: Any) -> None:
        super().__init__(sock, *args, **kwargs)
        # The raw file of the socket is kept (it is what keeps the socket
        # open for this answer) and read only through the deadline.
        raw = self.fp.detach()
        self.fp = io.BufferedReader(_DeadlineReader(raw, sock, self.deadline))


def timed_response_class(deadline: float) -> type[http.client.HTTPResponse]:
    """A response class for ``connection.response_class``, bound to ``deadline``."""
    return type("_Timed", (_TimedResponse,), {"deadline": deadline})


class Call:
    """One HTTP call in flight, and the only thing its caller may do to it: end it.

    The worker thread owns the connection and registers the socket here once
    it is connected. The event-loop side calls :meth:`abort`, which shuts the
    socket down so that a blocked read returns at once. ``shutdown`` (unlike
    ``close``) is safe while another thread reads, and the worker still does
    the closing. On Windows only closing the handle wakes the reader, and the
    handle is detached first so that the socket object does not later close a
    number the system has given to something else (see ``gateway/ollama.py``,
    where this was learned).
    """

    def __init__(self) -> None:
        self._lock = threading.Lock()
        self._socket: socket.socket | None = None
        self._aborted = False

    @property
    def aborted(self) -> bool:
        with self._lock:
            return self._aborted

    def attach(self, sock: socket.socket) -> bool:
        """Register the connected socket. False if the call was already ended."""
        with self._lock:
            if self._aborted:
                return False
            self._socket = sock
            return True

    def detach(self) -> None:
        with self._lock:
            self._socket = None

    def abort(self) -> None:
        with self._lock:
            self._aborted = True
            if self._socket is None:
                return
            with contextlib.suppress(OSError):
                self._socket.shutdown(socket.SHUT_RDWR)
            if sys.platform == "win32":  # pragma: no cover - Windows only
                with contextlib.suppress(OSError):
                    handle = self._socket.detach()
                    if handle >= 0:
                        socket.close(handle)


def start_worker(target: Callable[[], None], name: str) -> None:
    """Run ``target`` in a daemon thread of its own.

    Never the event loop's default executor: ``asyncio.run`` waits for that
    executor's threads when it shuts down, so a read blocked there would hold
    the command until the socket timeout. ``target`` must not raise, because
    nobody joins the thread.
    """
    threading.Thread(target=target, name=name, daemon=True).start()


async def await_in_worker[T](work: Callable[[], T], call: Call, name: str) -> T:
    """Run blocking ``work`` in a worker thread and wait for its result.

    If the waiting task is cancelled (the run timed out or was stopped), the
    call is ended from this side and the worker is left to finish by itself.
    """
    loop = asyncio.get_running_loop()
    future: asyncio.Future[T] = loop.create_future()

    def settle(result: T | None, error: BaseException | None) -> None:
        if future.done():
            return  # the caller has gone
        if error is not None:
            future.set_exception(error)
        else:
            future.set_result(result)  # type: ignore[arg-type]

    def run() -> None:
        result: T | None = None
        error: BaseException | None = None
        try:
            result = work()
        except BaseException as exc:
            error = exc
        # The event loop may already be closed, in which case nobody is waiting.
        with contextlib.suppress(RuntimeError):
            loop.call_soon_threadsafe(settle, result, error)

    start_worker(run, name)
    try:
        return await future
    finally:
        call.abort()
