"""Embeddings through Ollama's ``/api/embed`` HTTP API (ADR-0017).

An embedding backend is a provider like a chat model is: a network service
that VANTHOR sends text to. So its client lives in ``gateway/`` and keeps the
Ollama chat adapter's rules (:mod:`vanthor.gateway.ollama`):

* Standard library only (``http.client``). No redirects are followed (a 3xx
  is an error status) and no proxy settings are read, so a stray
  ``HTTP_PROXY`` can't reroute document text.
* Only ``http`` and ``https`` base URLs, validated by the shared
  :func:`~vanthor.gateway.adapter_support.normalize_base_url`.
* Every call is bounded: a socket timeout per read, a deadline for the whole
  exchange and a cap on the response size.
* Every failure leaves as an :class:`~vanthor.core.errors.EmbeddingError`.
  Its message never contains the text that was being embedded.

It is **synchronous** on purpose. Its callers are the ``vanthor knowledge``
commands and one retrieval step per run, which the runtime moves to a worker
thread. It satisfies :class:`vanthor.memory.retrieval.Embedder` by shape:
``gateway/`` and ``memory/`` don't import each other.

The response is untrusted: a list that isn't numbers, has the wrong count or
mixed lengths, or contains NaN, is rejected instead of being stored.
"""

from __future__ import annotations

import contextlib
import http.client
import json
import math
import ssl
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
        deadline = time.monotonic() + self._timeout
        connection: http.client.HTTPConnection
        if self._tls is not None:
            connection = http.client.HTTPSConnection(
                self._host, self._port, timeout=self._timeout, context=self._tls
            )
        else:
            connection = http.client.HTTPConnection(self._host, self._port, timeout=self._timeout)
        try:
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
            with connection.getresponse() as response:
                if not 200 <= response.status <= 299:
                    raise self._status_error(response)
                return self._read_capped(response, deadline)
        except EmbeddingError:
            raise
        except ssl.SSLCertVerificationError as exc:
            raise EmbeddingError(
                f"ollama TLS certificate verification failed for {self._base_url}"
            ) from exc
        except TimeoutError as exc:
            raise EmbeddingError(
                f"the ollama embedding request timed out after {self._timeout:g}s"
            ) from exc
        except ConnectionRefusedError as exc:
            raise EmbeddingError(
                f"cannot connect to ollama at {self._base_url} (connection refused)"
            ) from exc
        except (OSError, http.client.HTTPException) as exc:
            raise EmbeddingError(
                f"connection to ollama at {self._base_url} failed ({type(exc).__name__})"
            ) from exc
        finally:
            with contextlib.suppress(OSError):
                connection.close()

    def _read_capped(self, response: http.client.HTTPResponse, deadline: float) -> bytes:
        chunks: list[bytes] = []
        total = 0
        while True:
            # The socket timeout bounds each read and the deadline bounds the
            # sum, so a server that trickles bytes can't hold the caller.
            if time.monotonic() > deadline:
                raise EmbeddingError(
                    f"ollama did not finish the embedding response within {self._timeout:g}s"
                )
            chunk = response.read1(_READ_CHUNK_BYTES)
            if not chunk:
                return b"".join(chunks)
            total += len(chunk)
            if total > self._max_response_bytes:
                raise EmbeddingError(
                    f"the ollama embedding response exceeded the "
                    f"{self._max_response_bytes}-byte limit"
                )
            chunks.append(chunk)

    def _status_error(self, response: http.client.HTTPResponse) -> EmbeddingError:
        detail = ""
        try:
            parsed = strict_json_loads(response.read(_MAX_ERROR_BODY_BYTES))
            if isinstance(parsed, dict) and isinstance(parsed.get("error"), str):
                detail = clip_detail(parsed["error"])
        except (OSError, ValueError, http.client.HTTPException):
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
        vector.append(number)
    if not any(vector):
        raise EmbeddingError("ollama returned an embedding that is all zeros")
    return vector
