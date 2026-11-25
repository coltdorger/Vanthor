"""Embeddings through Ollama's ``/api/embed`` HTTP API (ADR-0017).

An embedding backend is a provider like a chat model is: a network service
that VANTHOR sends text to. So its client lives in ``gateway/`` and keeps the
Ollama chat adapter's rules (:mod:`vanthor.gateway.ollama`):

* Standard library only (``http.client``). No redirects are followed (a 3xx
  is an error status) and no proxy settings are read, so a stray
  ``HTTP_PROXY`` can't reroute document text.
* Only ``http`` and ``https`` base URLs, validated by the shared
  :func:`~vanthor.gateway.adapter_support.normalize_base_url`.
* Every call is bounded: one deadline covers the whole exchange (connecting,
  the TLS handshake, sending, the response headers, the body, and the body
  of an error response), and the response size is capped.
* Every failure leaves as an :class:`~vanthor.core.errors.EmbeddingError`.
  Its message never contains the text that was being embedded.

It is **synchronous** on purpose. Its callers are the ``vanthor knowledge``
commands and one retrieval step per run, which the runtime moves to a worker
thread. It satisfies :class:`vanthor.memory.retrieval.Embedder` by shape:
``gateway/`` and ``memory/`` don't import each other.

The response is untrusted: a list that isn't numbers, has the wrong count or
mixed lengths, or contains NaN or a number too large for the float32 the
store keeps, is rejected instead of being stored.
"""

from __future__ import annotations

import contextlib
import http.client
import json
import math
import socket
import ssl
import threading
import time
from collections.abc import Sequence
from urllib.parse import urlsplit

from vanthor.core.errors import ConfigurationError, EmbeddingError
from vanthor.gateway.adapter_support import clip_detail, normalize_base_url, strict_json_loads
from vanthor.gateway.ollama import DEFAULT_BASE_URL

# An embedding takes milliseconds once the model is in memory, and a backend
# that is down refuses the connection at once. The timeout matters in between:
# Ollama loading the model for the first request. Long enough for that, short
# enough that a run doesn't wait a minute for an optional layer.
DEFAULT_EMBEDDING_TIMEOUT_SECONDS = 30.0
# 16 texts of a few thousand dimensions each are a few megabytes of JSON.
DEFAULT_MAX_EMBEDDING_RESPONSE_BYTES = 32 * 1024 * 1024
DEFAULT_BATCH_SIZE = 16
MAX_DIMENSIONS = 8192
# The largest finite float32. Embeddings are stored as float32 and compared
# by multiplying coordinates, so a coordinate beyond this can neither be
# stored nor compared: 1e300 squared is already infinity in a float64.
MAX_COORDINATE = 3.4028234663852886e38
_MAX_ERROR_BODY_BYTES = 64 * 1024
_READ_CHUNK_BYTES = 64 * 1024


class OllamaEmbedder:
    """Embeds text with a model served by Ollama."""

    def __init__(
        self,
        *,
        model: str,
        base_url: str = DEFAULT_BASE_URL,
        timeout_seconds: float = DEFAULT_EMBEDDING_TIMEOUT_SECONDS,
        max_response_bytes: int = DEFAULT_MAX_EMBEDDING_RESPONSE_BYTES,
        batch_size: int = DEFAULT_BATCH_SIZE,
    ) -> None:
        if not model.strip():
            raise ConfigurationError("the embedding model name must not be empty")
        try:
            self._base_url = normalize_base_url(base_url)
        except ValueError as exc:
            raise ConfigurationError(f"invalid Ollama base URL: {exc}") from exc
        if timeout_seconds <= 0:
            raise ConfigurationError("the embedding timeout must be greater than zero")
        if max_response_bytes <= 0 or batch_size <= 0:
            raise ConfigurationError("the embedding size limits must be greater than zero")
        parts = urlsplit(f"{self._base_url}/api/embed")
        self._host, self._port, self._path = parts.hostname or "", parts.port, parts.path
        self._tls = ssl.create_default_context() if parts.scheme == "https" else None
        self._model = model.strip()
        self._timeout = float(timeout_seconds)
        self._max_response_bytes = max_response_bytes
        self._batch_size = batch_size

    @property
    def model(self) -> str:
        return self._model

    @property
    def base_url(self) -> str:
        return self._base_url

    def embed(self, texts: Sequence[str]) -> list[list[float]]:
        """One vector per text, in order. Raises :class:`EmbeddingError`."""
        vectors: list[list[float]] = []
        for start in range(0, len(texts), self._batch_size):
            batch = list(texts[start : start + self._batch_size])
            try:
                vectors.extend(self._embed_batch(batch))
            except EmbeddingError:
                raise
            except Exception as exc:
                # An adapter bug. It still must not escape as a raw exception.
                raise EmbeddingError(
                    f"the ollama embedder failed unexpectedly ({type(exc).__name__})"
                ) from exc
        if len({len(vector) for vector in vectors}) > 1:
            raise EmbeddingError("ollama returned embeddings of different dimensions")
        return vectors

    def _embed_batch(self, texts: list[str]) -> list[list[float]]:
        body = json.dumps({"model": self._model, "input": texts}).encode("utf-8")
        try:
            data = strict_json_loads(self._post(body))
        except ValueError as exc:
            raise EmbeddingError("the ollama embedding response was not valid JSON") from exc
        if not isinstance(data, dict):
            raise EmbeddingError("the ollama embedding response was not a JSON object")
        if isinstance(data.get("error"), str):
            raise EmbeddingError(f"ollama reported an error: {clip_detail(data['error'])}")
        raw = data.get("embeddings")
        if not isinstance(raw, list) or len(raw) != len(texts):
            raise EmbeddingError(
                f"ollama returned the wrong number of embeddings for {len(texts)} text(s)"
            )
        return [_vector(item) for item in raw]

    def _post(self, body: bytes) -> bytes:
        """One exchange, start to finish, inside one deadline.

        ``timeout_seconds`` is a budget for the whole exchange, not for each
        step of it. Two things enforce it, because neither is enough alone:

        * Before every blocking step the socket's timeout is set to what is
          left of the budget, so a step that makes *no* progress ends on time.
        * A step that makes *slow* progress never hits a socket timeout: a
          server that sends one byte of a header every second resets it each
          time, and ``http.client`` reads headers in a loop this code can't
          get between. So a timer shuts the socket down at the deadline,
          which ends whatever read or write is in flight.
        """
        deadline = time.monotonic() + self._timeout
        expired = threading.Event()
        sock: socket.socket | None = None
        watchdog: threading.Timer | None = None
        connection: http.client.HTTPConnection | None = None

        def cut_off(target: socket.socket) -> None:
            expired.set()
            with contextlib.suppress(OSError):
                target.shutdown(socket.SHUT_RDWR)

        try:
            port = self._port or (443 if self._tls is not None else 80)
            sock = socket.create_connection(
                (self._host, port), timeout=self._remaining(deadline, expired)
            )
            if self._tls is not None:
                # Wrapping takes the plain socket over, so the watchdog must
                # be given the wrapped one. The handshake is network I/O too
                # and is done after the watchdog starts, inside the budget.
                sock = self._tls.wrap_socket(
                    sock, server_hostname=self._host, do_handshake_on_connect=False
                )
            watchdog = threading.Timer(self._remaining(deadline, expired), cut_off, (sock,))
            watchdog.daemon = True
            watchdog.start()
            if isinstance(sock, ssl.SSLSocket):
                sock.do_handshake()
                connection = http.client.HTTPSConnection(self._host, self._port, context=self._tls)
            else:
                connection = http.client.HTTPConnection(self._host, self._port)
            # Handed a connected socket, http.client doesn't open one itself.
            connection.sock = sock
            sock.settimeout(self._remaining(deadline, expired))
            connection.request(
                "POST",
                self._path,
                body=body,
                headers={
                    "Content-Type": "application/json",
                    "Accept": "application/json",
                    "User-Agent": "vanthor",
                    "Connection": "close",
                },
            )
            sock.settimeout(self._remaining(deadline, expired))
            with connection.getresponse() as response:
                if not 200 <= response.status <= 299:
                    raise self._status_error(response, sock, deadline, expired)
                data = self._read_capped(
                    response, sock, deadline, expired, limit=self._max_response_bytes
                )
                if data is None:
                    raise EmbeddingError(
                        f"the ollama embedding response exceeded the "
                        f"{self._max_response_bytes}-byte limit"
                    )
                return data
        except EmbeddingError:
            raise
        except ssl.SSLCertVerificationError as exc:
            raise EmbeddingError(
                f"ollama TLS certificate verification failed for {self._base_url}"
            ) from exc
        except ConnectionRefusedError as exc:
            raise EmbeddingError(
                f"cannot connect to ollama at {self._base_url} (connection refused)"
            ) from exc
        except (OSError, http.client.HTTPException) as exc:
            # After the deadline, whatever the socket reported is the cut-off
            # itself (a reset, an empty read, a bad status line), not a
            # separate failure.
            if isinstance(exc, TimeoutError) or expired.is_set() or time.monotonic() >= deadline:
                raise self._timed_out() from exc
            raise EmbeddingError(
                f"connection to ollama at {self._base_url} failed ({type(exc).__name__})"
            ) from exc
        finally:
            if watchdog is not None:
                watchdog.cancel()
            for closable in (connection, sock):
                if closable is not None:
                    with contextlib.suppress(OSError):
                        closable.close()

    def _timed_out(self) -> EmbeddingError:
        return EmbeddingError(f"the ollama embedding request timed out after {self._timeout:g}s")

    def _remaining(self, deadline: float, expired: threading.Event) -> float:
        """What is left of the exchange's budget, in seconds. Raises when nothing is."""
        remaining = deadline - time.monotonic()
        if remaining <= 0 or expired.is_set():
            raise self._timed_out()
        return remaining

    def _read_capped(
        self,
        response: http.client.HTTPResponse,
        sock: socket.socket,
        deadline: float,
        expired: threading.Event,
        *,
        limit: int,
    ) -> bytes | None:
        """The whole body, or None if it is longer than ``limit`` bytes."""
        chunks: list[bytes] = []
        total = 0
        while True:
            # Each read gets only what is left of the budget, so a server
            # that trickles bytes can't hold the caller past the deadline.
            remaining = self._remaining(deadline, expired)
            if response.isclosed():
                # http.client closes the response, and with it the socket,
                # the moment it has read the declared length.
                return b"".join(chunks)
            sock.settimeout(remaining)
            chunk = response.read1(_READ_CHUNK_BYTES)
            if not chunk:
                if expired.is_set():
                    # The watchdog's shutdown reads as an ordinary end of
                    # stream. Half a body must not be taken for a whole one.
                    raise self._timed_out()
                return b"".join(chunks)
            total += len(chunk)
            if total > limit:
                return None
            chunks.append(chunk)

    def _status_error(
        self,
        response: http.client.HTTPResponse,
        sock: socket.socket,
        deadline: float,
        expired: threading.Event,
    ) -> EmbeddingError:
        detail = ""
        # The error body is read under the same deadline as everything else.
        # A timeout while reading it is a timeout, and is raised as one.
        body = self._read_capped(response, sock, deadline, expired, limit=_MAX_ERROR_BODY_BYTES)
        try:
            parsed = strict_json_loads(body or b"")
            if isinstance(parsed, dict) and isinstance(parsed.get("error"), str):
                detail = clip_detail(parsed["error"])
        except ValueError:
            detail = ""
        message = f"ollama returned HTTP {response.status} for an embedding request"
        if detail:
            message += f": {detail}"
        if response.status == 404:
            message += f" (is the model pulled? try `ollama pull {clip_detail(self._model, 80)}`)"
        return EmbeddingError(message)


def _vector(item: object) -> list[float]:
    if not isinstance(item, list) or not 0 < len(item) <= MAX_DIMENSIONS:
        raise EmbeddingError("ollama returned an embedding that is not a list of numbers")
    vector: list[float] = []
    for value in item:
        # bool is an int in Python, and it is not a coordinate.
        if isinstance(value, bool) or not isinstance(value, int | float):
            raise EmbeddingError("ollama returned an embedding that is not a list of numbers")
        number = float(value)
        if not math.isfinite(number):
            raise EmbeddingError("ollama returned an embedding with a value that is not finite")
        if abs(number) > MAX_COORDINATE:
            raise EmbeddingError(
                "ollama returned an embedding with a value outside the float32 range"
            )
        vector.append(number)
    if not any(vector):
        raise EmbeddingError("ollama returned an embedding that is all zeros")
    return vector
