"""The OpenAI-compatible adapter (ADR-0024, section 4).

Most hosts of open-weight models accept ``POST {base}/chat/completions`` in
the shape OpenAI's API made common: OpenRouter, Together, Fireworks, Groq and
DeepInfra do, and so do servers a person runs (vLLM, llama.cpp). One adapter
with a configurable address reaches all of them. "Compatible" is a promise
each host keeps a little differently, so this adapter accepts the common core
and refuses the rest loudly.

What to know before reading the code:

* **An endpoint has a name, and the name is the provider**: the endpoint
  ``together`` of the endpoints file is the provider ``compat_together``.
  There is **no default address**: an endpoint that is not in the file does
  not exist.
* **The file holds no key**, only the name of the variable that holds one
  (``key_env``). The value is read in ``cli/``, handed over as a
  ``SecretStr``, put in exactly one place (the ``Authorization`` header) and
  scrubbed from any text of the host that is quoted in an error.
* **One request has one deadline** (``gateway/transport.py``), and the
  connect phase has a shorter bound of its own.
* **Model output is untrusted.** Tool arguments are parsed strictly and must
  be a JSON object. Nothing is repaired: a harness that guesses what a model
  meant to call is guessing about a side effect.
* ``stream()`` reads server-sent events by hand and turns them into the seven
  events of ADR-0013. It **parses no tool arguments**: fragments are handed
  on as text, and the one accumulator joins and parses them at the call's
  end. A partial tool call can't be acted on, because no response exists
  before ``StreamStop``.
* It is written on the standard library. No ``openai`` SDK (it would be a
  dependency that retries, follows redirects and reads proxy variables by
  default), no ``urllib.request`` (it follows redirects and reads proxies
  too): ``http.client`` does neither.
"""

from __future__ import annotations

import asyncio
import contextlib
import http.client
import ipaddress
import json
import re
import ssl
import threading
import time
from collections.abc import AsyncIterator, Callable, Iterator
from pathlib import Path
from typing import Any, Self
from urllib.parse import urlsplit

from pydantic import (
    BaseModel,
    ConfigDict,
    Field,
    SecretStr,
    StrictBool,
    ValidationError,
    field_validator,
    model_validator,
)

from vanthor.core.errors import (
    ConfigurationError,
    InvalidModelResponse,
    ProviderError,
    VanthorError,
)
from vanthor.core.messages import MAX_TOKEN_COUNT, Message, Role, ToolCall, Usage
from vanthor.gateway.adapter_support import (
    clip_detail,
    is_retryable_status,
    new_tool_call_id,
    normalize_base_url,
    strict_json_loads,
)
from vanthor.gateway.config_files import describe_validation_error, read_json_object
from vanthor.gateway.provider import ModelProvider, ModelRequest, ModelResponse, StopReason
from vanthor.gateway.streaming import (
    StreamEvent,
    StreamStart,
    StreamStop,
    StreamUsage,
    TextDelta,
    ToolCallArgumentsDelta,
    ToolCallEnd,
    ToolCallStart,
)
from vanthor.gateway.transport import (
    DEFAULT_CONNECT_TIMEOUT_SECONDS,
    Call,
    await_in_worker,
    connect_seconds,
    start_worker,
    timed_response_class,
    within,
)

# The provider of the endpoint NAME is ``compat_NAME``.
COMPAT_PREFIX = "compat_"
# With the prefix a name is at most 32 characters, which is what an agent's
# stored provider already allows (``^[a-z][a-z0-9_]{0,31}$``): no migration.
ENDPOINT_NAME_PATTERN = r"^[a-z][a-z0-9_]{0,24}$"
_ENDPOINT_NAME = re.compile(ENDPOINT_NAME_PATTERN)
# The shape of the name of a variable that holds an endpoint's key. Every
# VANTHOR_ variable is reserved (``security/secrets.py``), so such a key can
# never be mapped to a plugin as a secret.
KEY_ENV_PATTERN = r"^VANTHOR_[A-Z0-9_]{1,48}_API_KEY$"
MAX_ENDPOINTS = 32
# The three spellings of "this machine", compared as text and never resolved:
# a comparison that asks DNS can be answered by whoever controls DNS. A test
# holds this equal to ``cli.forge_run.LOCAL_HOSTS``.
LOOPBACK_HOSTS: frozenset[str] = frozenset({"127.0.0.1", "localhost", "::1"})

DEFAULT_TIMEOUT_SECONDS = 60.0
DEFAULT_MAX_RESPONSE_BYTES = 4 * 1024 * 1024
# One line of a stream. A piece of text is a few bytes, and a whole tool call
# in one event is a few kilobytes.
DEFAULT_MAX_LINE_BYTES = 1024 * 1024
_MAX_ERROR_BODY_BYTES = 64 * 1024
_READ_CHUNK_BYTES = 64 * 1024
_MAX_ID_CHARS = 128
# "Short and plain": what a tool-call ID may be made of to be kept.
_PLAIN_ID = re.compile(r"^[A-Za-z0-9_.:\-]{1,128}$")
_REDACTED = "[redacted]"
_THREAD_NAME = "vanthor-compat-http"
_SSE_TYPE = "text/event-stream"
# Words a person might write a key under. An endpoints file with one of them
# is refused with a sentence about keys, not with "extra inputs are not
# permitted".
_KEY_WORDS = frozenset(
    {
        "key",
        "api_key",
        "apikey",
        "api-key",
        "token",
        "secret",
        "password",
        "authorization",
        "bearer",
        "headers",
    }
)


# ============================================================ the endpoints file
class Endpoint(BaseModel):
    """One OpenAI-compatible endpoint, as a person wrote it in the endpoints file."""

    model_config = ConfigDict(frozen=True, extra="forbid")

    name: str = Field(pattern=ENDPOINT_NAME_PATTERN)
    # The address ``/chat/completions`` is appended to, for example
    # ``https://openrouter.ai/api/v1``.
    base_url: str
    # The NAME of the variable that holds the key. Never the key.
    key_env: str | None = Field(default=None, pattern=KEY_ENV_PATTERN)
    # False: this endpoint offers no ``stream()``, and its answers arrive
    # whole. For a host whose streamed tool calls or usage can't be read.
    stream: StrictBool = True

    @field_validator("base_url")
    @classmethod
    def _check_base_url(cls, value: str) -> str:
        return normalize_endpoint_url(value)

    @property
    def provider(self) -> str:
        return COMPAT_PREFIX + self.name

    @property
    def local(self) -> bool:
        """Whether the address is written as this machine."""
        return (urlsplit(self.base_url).hostname or "").lower() in LOOPBACK_HOSTS


class EndpointsFile(BaseModel):
    """The endpoints file: a list of named endpoints, and nothing else."""

    model_config = ConfigDict(frozen=True, extra="forbid")

    endpoints: tuple[Endpoint, ...] = Field(min_length=1, max_length=MAX_ENDPOINTS)

    @model_validator(mode="after")
    def _names_are_unique(self) -> Self:
        names = [endpoint.name for endpoint in self.endpoints]
        if len(set(names)) != len(names):
            raise ValueError("two endpoints have the same name")
        return self


def normalize_endpoint_url(url: str) -> str:
    """Validate an endpoint's address. Raises :class:`ValueError`.

    ``https://`` always, and plain ``http://`` only for an address written
    as this machine: a key is never sent in the clear to another one.
    """
    normalized = normalize_base_url(url)
    parts = urlsplit(normalized)
    if parts.scheme != "https" and (parts.hostname or "").lower() not in LOOPBACK_HOSTS:
        raise ValueError("base URL must use https:// (http:// is only allowed for a local host)")
    return normalized


def endpoint_of(provider: str) -> str | None:
    """The endpoint the provider name ``compat_NAME`` names, or None."""
    if not provider.startswith(COMPAT_PREFIX):
        return None
    name = provider[len(COMPAT_PREFIX) :]
    return name if _ENDPOINT_NAME.fullmatch(name) is not None else None


def load_endpoints(path: Path) -> tuple[Endpoint, ...]:
    """Read the endpoints file (see ``docs/examples/endpoints.json``).

    Read like the routes file: strict JSON, a size cap, no key written twice,
    unknown keys refused. **A file with a key in it is refused**, and no
    message quotes a value of the file: a person who pasted a key into it
    must not find that key again in a terminal's scrollback or a log.
    """
    data = read_json_object(path, "endpoints file")
    listed = data.get("endpoints")
    for entry in listed if isinstance(listed, list) else []:
        if not isinstance(entry, dict):
            continue
        if any(word.lower() in _KEY_WORDS for word in entry):
            raise ConfigurationError(
                f"endpoints file '{path}' seems to hold a key: an endpoints file never does. "
                'Name the variable that holds it ("key_env": "VANTHOR_<NAME>_API_KEY"), set '
                "that variable in the environment, and if a real key was in this file, "
                "revoke it at the provider"
            )
        key_env = entry.get("key_env")
        if isinstance(key_env, str) and re.fullmatch(KEY_ENV_PATTERN, key_env) is None:
            raise ConfigurationError(
                f"endpoints file '{path}': key_env is the NAME of an environment variable, "
                "shaped VANTHOR_<NAME>_API_KEY, never the key itself. If a real key was in "
                "this file, revoke it at the provider"
            )
    try:
        return EndpointsFile.model_validate(data).endpoints
    except ValidationError as exc:
        raise ConfigurationError(
            f"invalid endpoints file '{path}': {describe_validation_error(exc)}"
        ) from exc


# ================================================================== the adapter
class OpenAICompatProvider:
    """A :class:`~vanthor.gateway.provider.ModelProvider` for one named endpoint.

    This class has ``complete()`` only. :class:`StreamingOpenAICompatProvider`
    adds ``stream()``. They are two classes because "can this provider
    stream" is asked of the object (``isinstance(provider,
    StreamingModelProvider)``): an endpoint with ``"stream": false`` must not
    have the method at all, so that the runtime and the router fall back to
    ``complete()`` by themselves. Build one with :func:`build_endpoint_provider`.
    """

    def __init__(
        self,
        *,
        name: str,
        base_url: str,
        api_key: SecretStr | None = None,
        timeout_seconds: float = DEFAULT_TIMEOUT_SECONDS,
        connect_timeout_seconds: float = DEFAULT_CONNECT_TIMEOUT_SECONDS,
        max_response_bytes: int = DEFAULT_MAX_RESPONSE_BYTES,
        max_line_bytes: int = DEFAULT_MAX_LINE_BYTES,
        id_factory: Callable[[], str] = new_tool_call_id,
    ) -> None:
        if _ENDPOINT_NAME.fullmatch(name) is None:
            raise ConfigurationError(
                "an endpoint's name is a lower-case letter, then lower-case letters, digits "
                "or '_', at most 25 characters"
            )
        self._name = COMPAT_PREFIX + name
        try:
            self._base_url = normalize_endpoint_url(base_url)
        except ValueError as exc:
            raise ConfigurationError(f"invalid base URL for {self._name}: {exc}") from exc
        if timeout_seconds <= 0 or connect_timeout_seconds <= 0:
            raise ConfigurationError(f"the timeouts of {self._name} must be greater than zero")
        if max_response_bytes <= 0 or max_line_bytes <= 0:
            raise ConfigurationError(f"the size caps of {self._name} must be greater than zero")
        if api_key is not None and not api_key.get_secret_value().strip():
            raise ConfigurationError(f"the API key of {self._name} must not be empty")
        if api_key is not None and not _header_safe(api_key.get_secret_value()):
            # Never quoted. A key with a line break in it would otherwise be
            # refused by http.client with the value in the exception.
            raise ConfigurationError(
                f"the API key of {self._name} has a character a header can't carry "
                "(a space, a line break or a non-ASCII character)"
            )
        parts = urlsplit(f"{self._base_url}/chat/completions")
        self._host, self._port, self._path = parts.hostname or "", parts.port, parts.path
        self._local = self._host.lower() in LOOPBACK_HOSTS
        # Certificates are verified against the system trust store.
        self._tls = ssl.create_default_context() if parts.scheme == "https" else None
        self._api_key = api_key
        self._timeout = float(timeout_seconds)
        self._connect_timeout = float(connect_timeout_seconds)
        self._max_response_bytes = max_response_bytes
        self._max_line_bytes = max_line_bytes
        self._id_factory = id_factory

    @property
    def name(self) -> str:
        return self._name

    @property
    def base_url(self) -> str:
        return self._base_url

    async def complete(self, request: ModelRequest) -> ModelResponse:
        try:
            body = _encode_body(request, stream=False)
            call = Call()
            raw = await await_in_worker(
                lambda: self._exchange(body, "application/json", self._read_capped, call),
                call,
                _THREAD_NAME,
            )
            return self._decode_response(raw, request)
        except VanthorError:
            raise
        except Exception as exc:
            # The last line of defense for "adapters never leak raw exceptions"
            # (ADR-0011). Reaching it means a bug in this adapter, so it is not
            # retryable: the same input would hit the same bug.
            raise self._unexpected(exc) from None

    # ----------------------------------------------------------- transport
    def _exchange[T](
        self,
        body: bytes,
        accept: str,
        consume: Callable[[http.client.HTTPResponse, float], T],
        call: Call,
    ) -> T:
        """POST ``body`` and let ``consume`` read the answer. Blocking: runs in
        a worker thread, which owns the connection from open to close.

        One deadline for all of it: connecting, sending, the status line, the
        headers and the body. Connecting also has its own, shorter bound.
        """
        deadline = time.monotonic() + self._timeout
        connecting = connect_seconds(self._connect_timeout, self._timeout)
        connection: http.client.HTTPConnection
        if self._tls is not None:
            connection = http.client.HTTPSConnection(
                self._host, self._port, timeout=connecting, context=self._tls
            )
        else:
            connection = http.client.HTTPConnection(self._host, self._port, timeout=connecting)
        connection.response_class = timed_response_class(deadline)
        headers = {
            "Content-Type": "application/json",
            "Accept": accept,
            "User-Agent": "vanthor",
            "Connection": "close",
        }
        if self._api_key is not None:
            # The one place the key is put.
            headers["Authorization"] = f"Bearer {self._api_key.get_secret_value()}"
        # Until the request is on the wire a failure means no work was done.
        # After that the host may have generated, and billed, an answer
        # nobody received.
        connected = sent = False
        try:
            connection.connect()
            connected = True
            if not call.attach(connection.sock):
                raise ProviderError(f"the {self._name} call was abandoned before it was sent")
            if self._local and not _is_loopback(_peer_address(connection.sock)):
                # "localhost" is accepted as this machine only because of
                # this: a hosts file that points it elsewhere is refused
                # here, before a byte of the request is written.
                raise ProviderError(
                    f"{self._name} is configured at a local address, but the connection did "
                    "not reach this machine: nothing was sent",
                    retryable=False,
                )
            within(connection.sock, deadline)
            connection.request("POST", self._path, body=body, headers=headers)
            sent = True
            # With "Connection: close" the response takes over the socket, so
            # it has to be closed as well as the connection.
            with connection.getresponse() as response:
                if response.status != 200:
                    raise self._status_error(response.status, response)
                return consume(response, deadline)
        except VanthorError:
            raise
        except (OSError, http.client.HTTPException) as exc:
            # ``from None``: what http.client raised is not kept. A header it
            # refused would be in that exception, and the header is the key.
            raise self._transport_error(exc, connected=connected, sent=sent) from None
        except ValueError:
            # http.client refuses a header or a path it can't write.
            raise ProviderError(
                f"the request to {self._name} could not be written", retryable=False
            ) from None
        finally:
            call.detach()
            with contextlib.suppress(OSError):
                connection.close()

    def _read_capped(self, response: http.client.HTTPResponse, deadline: float) -> bytes:
        header = response.headers.get("Content-Length")
        declared = int(header) if header is not None and header.isdigit() else None
        if declared is not None and declared > self._max_response_bytes:
            raise self._too_large()
        chunks: list[bytes] = []
        total = 0
        while True:
            if time.monotonic() > deadline:
                raise self._slow()
            # read1 returns as soon as some bytes are there, and each read is
            # given only the time that is left (the deadline reader).
            chunk = response.read1(_READ_CHUNK_BYTES)
            if not chunk:
                break
            total += len(chunk)
            if total > self._max_response_bytes:
                raise self._too_large()
            chunks.append(chunk)
        if declared is not None and total < declared:
            raise self._cut()
        return b"".join(chunks)

    def _too_large(self) -> InvalidModelResponse:
        return InvalidModelResponse(
            f"{self._name} response exceeded the {self._max_response_bytes}-byte limit"
        )

    def _slow(self) -> ProviderError:
        return ProviderError(
            f"{self._name} did not finish responding within {self._timeout:g}s",
            retryable=True,
            unmetered=True,
        )

    def _cut(self) -> ProviderError:
        return ProviderError(
            f"{self._name} closed the connection before the response was complete",
            retryable=True,
            unmetered=True,
        )

    def _unexpected(self, exc: Exception) -> ProviderError:
        return ProviderError(
            f"{self._name} adapter failed unexpectedly ({type(exc).__name__})", retryable=False
        )

    def _scrub(self, text: str, limit: int = 300) -> str:
        """Host-supplied text, safe to quote: the key removed, then cleaned and cut.

        A host can echo the key it was called with ("Incorrect API key
        provided: sk-..."), and an error message ends up in events and logs.
        """
        if self._api_key is not None:
            text = text.replace(self._api_key.get_secret_value(), _REDACTED)
        return clip_detail(text, limit)

    def _error_detail(self, parsed: object) -> str:
        """What a host's error body says, in the two shapes hosts use."""
        if not isinstance(parsed, dict):
            return ""
        error = parsed.get("error")
        if isinstance(error, str):
            return self._scrub(error)
        if isinstance(error, dict) and isinstance(error.get("message"), str):
            return self._scrub(error["message"])
        if isinstance(parsed.get("message"), str):
            return self._scrub(parsed["message"])
        return ""

    def _status_error(self, status: int, response: http.client.HTTPResponse) -> ProviderError:
        detail = ""
        try:
            detail = self._error_detail(strict_json_loads(response.read(_MAX_ERROR_BODY_BYTES)))
        except (OSError, ValueError, http.client.HTTPException):
            detail = ""  # the status code alone is enough to classify the failure
        message = f"{self._name} returned HTTP {status}"
        if detail:
            message += f": {detail}"
        if status in (401, 403):
            message += " (check the key the endpoint's key_env names)"
        elif 300 <= status <= 399:
            message += " (a redirect is never followed: write the final address in base_url)"
        return ProviderError(message, retryable=is_retryable_status(status))

    def _transport_error(self, exc: Exception, *, connected: bool, sent: bool) -> ProviderError:
        if isinstance(exc, ssl.SSLCertVerificationError):
            # A certificate problem does not fix itself between attempts.
            return ProviderError(
                f"{self._name} TLS certificate verification failed for {self._base_url}",
                retryable=False,
            )
        if isinstance(exc, http.client.IncompleteRead):
            return self._cut()
        if isinstance(exc, TimeoutError):
            if not connected:
                waited = connect_seconds(self._connect_timeout, self._timeout)
                return ProviderError(
                    f"cannot connect to {self._name} at {self._base_url}: no answer to the "
                    f"connection attempt within {waited:g}s",
                    retryable=True,
                )
            return ProviderError(
                f"{self._name} request timed out after {self._timeout:g}s",
                retryable=True,
                unmetered=sent,
            )
        if isinstance(exc, ConnectionRefusedError):
            return ProviderError(
                f"cannot connect to {self._name} at {self._base_url} (connection refused)",
                retryable=True,
            )
        return ProviderError(
            f"connection to {self._name} at {self._base_url} failed ({type(exc).__name__})",
            retryable=True,
            unmetered=sent,
        )

    # ------------------------------------------------------------ decoding
    def _reported_error(self, data: dict[str, Any]) -> ProviderError | None:
        """A failure a host reports inside a 200 body or a stream, if any.

        Aggregators do this when the host behind them fails: the HTTP status
        was already sent. A numeric ``code`` is read as the status it stands
        for, so a rate limit behind an aggregator is still retryable.
        """
        error = data.get("error")
        if not error:
            return None  # absent, null, or an empty placeholder
        code = error.get("code") if isinstance(error, dict) else None
        retryable = (
            isinstance(code, int) and not isinstance(code, bool) and is_retryable_status(code)
        )
        detail = self._error_detail(data)
        message = f"{self._name} reported an error"
        if detail:
            message += f": {detail}"
        # The request was accepted, so work may have been done and billed.
        return ProviderError(message, retryable=retryable, unmetered=True)

    def _decode_response(self, raw: bytes, request: ModelRequest) -> ModelResponse:
        try:
            data = strict_json_loads(raw)
        except ValueError as exc:
            raise InvalidModelResponse(f"{self._name} response was not valid JSON") from exc
        if not isinstance(data, dict):
            raise InvalidModelResponse(f"{self._name} response was not a JSON object")
        reported = self._reported_error(data)
        if reported is not None:
            raise reported
        choice = self._only_choice(data.get("choices"))
        wire_message = choice.get("message")
        if not isinstance(wire_message, dict):
            raise InvalidModelResponse(f"{self._name} response had no message object")
        if wire_message.get("role") != "assistant":
            raise InvalidModelResponse(f"{self._name} response message was not from the assistant")
        # ``reasoning_content`` and ``reasoning`` are not read at all:
        # VANTHOR has no type for a model's reasoning (ADR-0014).
        text = self._text_of(wire_message)
        calls = self._decode_tool_calls(wire_message.get("tool_calls"))
        stop_reason = self._stop_reason(choice.get("finish_reason"), has_calls=bool(calls))
        try:
            return ModelResponse(
                message=Message.assistant(
                    text=text if text and text.strip() else None, tool_calls=calls
                ),
                stop_reason=stop_reason,
                usage=self._usage(data.get("usage")) or Usage(),
                # The model that was asked for, not the "model" field of the
                # answer. The name selects the price (ADR-0012), and a host
                # must not be able to pick the price it is charged at.
                model=request.model,
            )
        except ValidationError as exc:
            raise InvalidModelResponse(
                f"{self._name} response did not fit the provider-independent response shape"
            ) from exc

    def _only_choice(self, choices: object) -> dict[str, Any]:
        if not isinstance(choices, list) or len(choices) != 1:
            # None is no answer. More than one is an answer nobody asked for
            # (the request says n: 1), and picking one would be a guess.
            raise InvalidModelResponse(f"{self._name} response did not have exactly one choice")
        choice = choices[0]
        if not isinstance(choice, dict):
            raise InvalidModelResponse(f"{self._name} response choice was not an object")
        return choice

    def _text_of(self, wire: dict[str, Any]) -> str | None:
        """The text of a message or of a stream's delta.

        ``content``, or ``refusal`` when the model declined and a host says
        so in that field: it is what the model said to the person.
        """
        content = wire.get("content")
        if content is not None and not isinstance(content, str):
            raise InvalidModelResponse(f"{self._name} response content was not a string")
        if content:
            return content
        refusal = wire.get("refusal")
        return refusal if isinstance(refusal, str) and refusal else content

    def _kept_id(self, wire_id: object, seen: set[str]) -> str:
        """A tool call's ID: the host's if it is short, plain and new, else ours."""
        if isinstance(wire_id, str) and _PLAIN_ID.fullmatch(wire_id) and wire_id not in seen:
            call_id = wire_id
        else:
            call_id = self._id_factory()
        seen.add(call_id)
        return call_id

    def _decode_tool_calls(self, wire_calls: object) -> tuple[ToolCall, ...]:
        if wire_calls is None:
            return ()
        if not isinstance(wire_calls, list):
            raise InvalidModelResponse(f"{self._name} tool_calls was not a list")
        seen: set[str] = set()
        calls: list[ToolCall] = []
        for wire_call in wire_calls:
            function = wire_call.get("function") if isinstance(wire_call, dict) else None
            if not isinstance(function, dict) or wire_call.get("type", "function") != "function":
                raise InvalidModelResponse(f"{self._name} tool call was not a function call")
            name = function.get("name")
            if not isinstance(name, str) or not name:
                raise InvalidModelResponse(f"{self._name} tool call had no function name")
            try:
                calls.append(
                    ToolCall(
                        id=self._kept_id(wire_call.get("id"), seen),
                        name=name,
                        arguments=self._decode_arguments(function.get("arguments")),
                    )
                )
            except ValidationError as exc:
                raise InvalidModelResponse(f"{self._name} tool call was malformed") from exc
        return tuple(calls)

    def _decode_arguments(self, arguments: object) -> dict[str, Any]:
        """Tool arguments are JSON text a model wrote: an object, or an error."""
        if arguments is None:
            return {}  # a tool with no parameters
        if not isinstance(arguments, str):
            # The wire format says a JSON *string*. An object here is a host
            # that is not compatible in the way this adapter was tested for.
            raise InvalidModelResponse(f"{self._name} tool call arguments were not a JSON string")
        if not arguments.strip():
            return {}
        try:
            parsed = strict_json_loads(arguments)
        except ValueError as exc:
            raise InvalidModelResponse(
                f"{self._name} tool call arguments were not valid JSON"
            ) from exc
        if not isinstance(parsed, dict):
            raise InvalidModelResponse(f"{self._name} tool call arguments were not a JSON object")
        return parsed

    def _stop_reason(self, finish_reason: object, *, has_calls: bool) -> StopReason:
        if finish_reason == "content_filter":
            # The host's filter cut the answer. Asking again gets the same.
            raise ProviderError(
                f"{self._name} stopped the answer with its content filter",
                retryable=False,
                unmetered=True,
            )
        if finish_reason == "tool_calls":
            if not has_calls:
                raise InvalidModelResponse(
                    f"{self._name} said the model asked for tools and sent no tool call"
                )
            return StopReason.TOOL_USE
        if finish_reason == "stop":
            # Some hosts say "stop" for an answer that carries tool calls.
            # The calls are what was sent, so they decide.
            return StopReason.TOOL_USE if has_calls else StopReason.END_TURN
        if finish_reason == "length":
            return StopReason.MAX_TOKENS
        shown = self._scrub(finish_reason, 40) if isinstance(finish_reason, str) else "none"
        raise InvalidModelResponse(f"{self._name} returned an unknown finish_reason ({shown})")

    def _usage(self, usage: object) -> Usage | None:
        """The token counts of a ``usage`` object, or None if there is none.

        A count that is missing is 0, which accounting reads as "not
        reported": the cost is then unknown, never zero (ADR-0012). Reasoning
        tokens are inside ``completion_tokens`` where a host reports them,
        and cached input is charged at the full input price.
        """
        if not isinstance(usage, dict):
            return None
        return Usage(
            input_tokens=self._token_count(usage.get("prompt_tokens")),
            output_tokens=self._token_count(usage.get("completion_tokens")),
        )

    def _token_count(self, value: object) -> int:
        if not isinstance(value, int) or isinstance(value, bool) or value < 0:
            return 0
        if value > MAX_TOKEN_COUNT:
            raise InvalidModelResponse(f"{self._name} reported an impossibly large token count")
        return value


class StreamingOpenAICompatProvider(OpenAICompatProvider):
    """The same endpoint, with ``stream()`` (ADR-0024, section 4.6)."""

    async def stream(self, request: ModelRequest) -> AsyncIterator[StreamEvent]:
        """Yield the answer as it is generated.

        The same request with ``"stream": true``. The answer is server-sent
        events: lines of ``data: {json}`` and ``data: [DONE]`` at the end.

        ``StreamStart`` is yielded at the first line of the body, whatever
        that line is: a comment a host sends to keep the connection open
        counts, and so does a piece of reasoning that is then dropped. A
        chain's bound on the first event asks "is this host alive", not "has
        it said something useful" (ADR-0024, decision 18).
        """
        try:
            body = _encode_body(request, stream=True)
            loop = asyncio.get_running_loop()
            queue: asyncio.Queue[bytes | VanthorError | None] = asyncio.Queue()
            stop = threading.Event()
            call = Call()

            def deliver(item: bytes | VanthorError | None) -> None:
                try:
                    loop.call_soon_threadsafe(queue.put_nowait, item)
                except RuntimeError:
                    stop.set()  # the event loop is gone, so nobody is listening

            # One thread owns the HTTP response from open to close. Nothing
            # awaits it. When the consumer walks away, this side sets `stop`
            # and shuts the socket down, so the thread's read returns at once.
            start_worker(lambda: self._pump_lines(body, deliver, stop, call), _THREAD_NAME)
            decoder = _SseDecoder(self, request.model)
            try:
                while not decoder.done:
                    item = await queue.get()
                    if item is None:
                        break
                    if isinstance(item, VanthorError):
                        raise item
                    for event in decoder.feed(item):
                        yield event
            finally:
                stop.set()
                call.abort()
            if not decoder.done:
                # The body ended without "[DONE]": a cut connection, not a
                # malformed answer. No StreamStop was yielded, so no response
                # exists and no tool of this turn can run.
                raise ProviderError(
                    f"{self._name} closed the stream before the response was complete",
                    retryable=True,
                    unmetered=True,
                )
        except VanthorError:
            raise
        except Exception as exc:
            raise self._unexpected(exc) from None

    def _pump_lines(
        self,
        body: bytes,
        deliver: Callable[[bytes | VanthorError | None], None],
        stop: threading.Event,
        call: Call,
    ) -> None:
        """Blocking streamed POST. Runs in a worker thread for the whole stream.

        Every line of the body is handed to ``deliver``, a failure as the
        exception to raise, and ``None`` marks the end. Nothing is raised
        from here, because nobody awaits this thread.
        """
        try:
            self._exchange(
                body,
                _SSE_TYPE,
                lambda response, deadline: self._read_lines(response, deadline, deliver, stop),
                call,
            )
        except VanthorError as exc:
            deliver(exc)
        except Exception as exc:
            deliver(self._unexpected(exc))
        finally:
            deliver(None)

    def _read_lines(
        self,
        response: http.client.HTTPResponse,
        deadline: float,
        deliver: Callable[[bytes], None],
        stop: threading.Event,
    ) -> None:
        """Split the body into lines as it arrives.

        Lines are cut on the byte for a line feed, and only a whole line is
        handed on. No byte of a multi-byte UTF-8 character is a line feed, so
        a character cut by a chunk boundary is still one character when its
        line is decoded.
        """
        content_type = (response.headers.get("Content-Type") or "").split(";")[0].strip().lower()
        if content_type != _SSE_TYPE:
            raise self._not_a_stream(response, content_type)
        buffer = b""
        total = 0
        while not stop.is_set():
            if time.monotonic() > deadline:
                raise self._slow()
            chunk = response.read1(_READ_CHUNK_BYTES)
            if not chunk:
                break
            total += len(chunk)
            if total > self._max_response_bytes:
                raise self._too_large()
            *lines, buffer = (buffer + chunk).split(b"\n")
            for line in lines:
                if len(line) > self._max_line_bytes:
                    raise self._long_line()
                if line.strip():
                    deliver(line)
            if len(buffer) > self._max_line_bytes:
                raise self._long_line()
        if buffer.strip() and not stop.is_set():
            deliver(buffer)  # a last line with no line feed after it

    def _long_line(self) -> InvalidModelResponse:
        return InvalidModelResponse(
            f"{self._name} stream had a line longer than {self._max_line_bytes} bytes"
        )

    def _not_a_stream(self, response: http.client.HTTPResponse, content_type: str) -> VanthorError:
        """Why a 200 answer to a stream request that is no event stream fails."""
        try:
            parsed = strict_json_loads(response.read(_MAX_ERROR_BODY_BYTES))
        except (OSError, ValueError, http.client.HTTPException):
            parsed = None
        reported = self._reported_error(parsed) if isinstance(parsed, dict) else None
        if reported is not None:
            return reported
        shown = self._scrub(content_type, 60) or "no content type"
        return InvalidModelResponse(
            f"{self._name} answered a stream request with {shown}, not {_SSE_TYPE}. "
            'If this host can\'t stream, set "stream": false for the endpoint'
        )


class _OpenCall:
    __slots__ = ("name", "wire_id")

    def __init__(self, name: str, wire_id: str | None) -> None:
        self.name = name
        self.wire_id = wire_id


class _SseDecoder:
    """Turns the lines of a streamed ``/chat/completions`` answer into stream events.

    It parses no tool arguments. What it refuses, it refuses as an
    :class:`InvalidModelResponse`, and it repairs nothing.
    """

    def __init__(self, provider: OpenAICompatProvider, model: str) -> None:
        self._provider = provider
        self._who = provider.name
        self._model = model
        self._started = False
        self._calls: dict[int, _OpenCall] = {}
        self._seen_ids: set[str] = set()
        self._finish: StopReason | None = None
        self.done = False

    def feed(self, line: bytes) -> list[StreamEvent]:
        events: list[StreamEvent] = []
        if not self._started:
            # The first sign of life, before there is anything to show. The
            # requested model, as in complete(): never the host's claim.
            self._started = True
            events.append(StreamStart(model=self._model))
        try:
            text = line.decode("utf-8").strip("\r")
        except UnicodeDecodeError as exc:
            raise InvalidModelResponse(f"{self._who} stream was not valid UTF-8") from exc
        field, colon, value = text.partition(":")
        if colon and field in ("", "event", "id", "retry"):
            return events  # a comment, or a field this format does not use
        if not colon or field != "data":
            raise InvalidModelResponse(f"{self._who} stream had a line that is not an event")
        payload = value.strip()
        if payload == "[DONE]":
            if self._finish is None:
                raise InvalidModelResponse(
                    f"{self._who} stream ended without saying why (no finish_reason)"
                )
            self.done = True
            events.append(StreamStop(stop_reason=self._finish))
            return events
        try:
            data = strict_json_loads(payload)
        except ValueError as exc:
            raise InvalidModelResponse(f"{self._who} stream event was not valid JSON") from exc
        if not isinstance(data, dict):
            raise InvalidModelResponse(f"{self._who} stream event was not a JSON object")
        reported = self._provider._reported_error(data)
        if reported is not None:
            raise reported
        try:
            events.extend(self._decode(data))
        except ValidationError as exc:
            raise InvalidModelResponse(f"{self._who} stream tool call was malformed") from exc
        return events

    def _decode(self, data: dict[str, Any]) -> Iterator[StreamEvent]:
        choices = data.get("choices")
        if choices is None:
            choices = []
        if not isinstance(choices, list) or len(choices) > 1:
            raise InvalidModelResponse(f"{self._who} stream event had more than one choice")
        if choices:
            yield from self._decode_choice(choices[0])
        # After the choice, so that a host that puts the counts on its last
        # piece still gets: the calls' ends, then the usage, then the stop.
        usage = self._provider._usage(data.get("usage"))
        if usage is not None:
            yield StreamUsage(input_tokens=usage.input_tokens, output_tokens=usage.output_tokens)

    def _decode_choice(self, choice: object) -> Iterator[StreamEvent]:
        if not isinstance(choice, dict):
            raise InvalidModelResponse(f"{self._who} stream choice was not an object")
        delta = choice.get("delta")
        if delta is None:
            delta = {}
        if not isinstance(delta, dict):
            raise InvalidModelResponse(f"{self._who} stream delta was not an object")
        if delta.get("role") not in (None, "assistant"):
            raise InvalidModelResponse(f"{self._who} stream message was not from the assistant")
        # ``reasoning_content`` and ``reasoning`` are dropped, as in complete().
        text = self._provider._text_of(delta)
        pieces = delta.get("tool_calls")
        if self._finish is not None and (text or pieces):
            raise InvalidModelResponse(f"{self._who} stream continued after its finish_reason")
        if text:
            yield TextDelta(text=text)
        if pieces is not None:
            if not isinstance(pieces, list):
                raise InvalidModelResponse(f"{self._who} stream tool_calls was not a list")
            for piece in pieces:
                yield from self._decode_piece(piece)
        finish_reason = choice.get("finish_reason")
        if finish_reason is not None:
            if self._finish is not None:
                raise InvalidModelResponse(f"{self._who} stream finished twice")
            self._finish = self._provider._stop_reason(finish_reason, has_calls=bool(self._calls))
            for index in self._calls:
                yield ToolCallEnd(index=index)

    def _decode_piece(self, piece: object) -> Iterator[StreamEvent]:
        if not isinstance(piece, dict):
            raise InvalidModelResponse(f"{self._who} stream tool call piece was not an object")
        index = piece.get("index")
        if not isinstance(index, int) or isinstance(index, bool) or index < 0:
            # Without an index nothing says which call a fragment belongs
            # to. Guessing "the last one" would glue two calls together.
            raise InvalidModelResponse(f"{self._who} stream tool call piece had no index")
        function = piece.get("function")
        if function is None:
            function = {}
        if not isinstance(function, dict) or piece.get("type", "function") != "function":
            raise InvalidModelResponse(f"{self._who} stream tool call was not a function call")
        name = function.get("name")
        if name is not None and not isinstance(name, str):
            raise InvalidModelResponse(f"{self._who} stream tool call name was not a string")
        wire_id = piece.get("id")
        if wire_id is not None and not isinstance(wire_id, str):
            raise InvalidModelResponse(f"{self._who} stream tool call id was not a string")
        fragment = function.get("arguments")
        if fragment is not None and not isinstance(fragment, str):
            raise InvalidModelResponse(f"{self._who} stream tool call arguments were not JSON text")
        call = self._calls.get(index)
        if call is None:
            if not name:
                what = "sent arguments for" if fragment else "began"
                raise InvalidModelResponse(
                    f"{self._who} stream {what} a tool call that was never named"
                )
            self._calls[index] = _OpenCall(name, wire_id or None)
            # The ID is final before ToolCallStart: kept or replaced here.
            yield ToolCallStart(
                index=index, id=self._provider._kept_id(wire_id, self._seen_ids), name=name
            )
        else:
            if name and name != call.name:
                raise InvalidModelResponse(f"{self._who} stream changed a tool call's name")
            if wire_id:
                if call.wire_id is not None and wire_id != call.wire_id:
                    raise InvalidModelResponse(f"{self._who} stream gave one tool call a second id")
                if call.wire_id is None:
                    # The first piece had none, so the call already has an
                    # ID of ours. One that arrives late is a second one.
                    raise InvalidModelResponse(f"{self._who} stream gave one tool call a second id")
        if fragment:
            yield ToolCallArgumentsDelta(index=index, fragment=fragment)


# ==================================================================== encoding
def _encode_body(request: ModelRequest, *, stream: bool) -> bytes:
    messages: list[dict[str, Any]] = []
    if request.system:
        messages.append({"role": "system", "content": request.system})
    for message in request.messages:
        messages.extend(_encode_message(message))
    payload: dict[str, Any] = {
        "model": request.model,
        "messages": messages,
        "max_tokens": request.max_output_tokens,
        "n": 1,
        "stream": stream,
    }
    if stream:
        # Without it a streamed answer has no token counts, and its cost
        # would be unknown.
        payload["stream_options"] = {"include_usage": True}
    if request.tools:
        payload["tools"] = [
            {
                "type": "function",
                "function": {
                    "name": tool.name,
                    "description": tool.description,
                    "parameters": tool.input_schema,
                },
            }
            for tool in request.tools
        ]
    return json.dumps(payload, allow_nan=False).encode("utf-8")


def _encode_message(message: Message) -> list[dict[str, Any]]:
    if message.role is Role.TOOL:
        # One "tool" message per result, paired with its call by ID.
        return [
            {"role": "tool", "tool_call_id": result.tool_call_id, "content": result.content}
            for result in message.tool_results
        ]
    encoded: dict[str, Any] = {"role": message.role.value, "content": message.text or ""}
    if message.tool_calls:
        if not message.text:
            encoded["content"] = None
        encoded["tool_calls"] = [
            {
                "id": call.id,
                "type": "function",
                # A JSON *string*, as the wire format wants it.
                "function": {
                    "name": call.name,
                    "arguments": json.dumps(call.arguments, allow_nan=False),
                },
            }
            for call in message.tool_calls
        ]
    return [encoded]


# ===================================================================== helpers
def _header_safe(value: str) -> bool:
    return value.isascii() and value.isprintable() and " " not in value


def _peer_address(sock: Any) -> str:
    """The address the connected socket reached, as text."""
    try:
        return str(sock.getpeername()[0])
    except (OSError, IndexError, TypeError):
        return ""


def _is_loopback(address: str) -> bool:
    """Whether ``address`` is 127.0.0.0/8 or ``::1``. Anything unreadable is not."""
    try:
        return ipaddress.ip_address(address.split("%")[0]).is_loopback
    except ValueError:
        return False


def build_endpoint_provider(
    endpoint: Endpoint,
    *,
    api_key: SecretStr | None,
    timeout_seconds: float = DEFAULT_TIMEOUT_SECONDS,
    connect_timeout_seconds: float = DEFAULT_CONNECT_TIMEOUT_SECONDS,
) -> ModelProvider:
    """The provider for ``endpoint``: with ``stream()`` unless the file says not."""
    if endpoint.key_env is not None and api_key is None:
        raise ConfigurationError(
            f"provider '{endpoint.provider}' needs a key: set the environment variable "
            f"{endpoint.key_env}"
        )
    kind = StreamingOpenAICompatProvider if endpoint.stream else OpenAICompatProvider
    return kind(
        name=endpoint.name,
        base_url=endpoint.base_url,
        # An endpoint that names no variable sends no Authorization header,
        # whatever key happens to be around.
        api_key=api_key if endpoint.key_env is not None else None,
        timeout_seconds=timeout_seconds,
        connect_timeout_seconds=connect_timeout_seconds,
    )
