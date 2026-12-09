"""Amazon Bedrock adapter: hosted models through the Converse API (ADR-0023).

Bedrock hosts many vendors' models (Amazon's own Nova and Ergo among them)
behind one request shape, the Converse API. This adapter speaks that API
directly over HTTPS and follows the same contract as the others (ADR-0011):

* It translates :mod:`vanthor.core.messages` types to Converse's wire format
  and back. Nothing Bedrock-shaped leaves this module.
* Every failure leaves as a :class:`ProviderError` (the call failed) or an
  :class:`InvalidModelResponse` (the call worked but the answer is unusable).
* It classifies failures and never retries (ADR-0012).

Two choices make it different from the Anthropic adapter, both deliberate:

* **No SDK.** AWS's own SDK (``boto3``) would be a large new dependency and
  signs every request with long-lived account credentials (SigV4). Bedrock
  also accepts a *Bedrock API key* as a plain bearer token, which can be made
  short-lived and limited to Bedrock. With a bearer token the Converse API is
  one JSON POST, so the standard library is enough and VANTHOR gains no
  dependency. The cost: a person who only has access keys must create a
  Bedrock API key first.
* **No streaming yet.** Converse streams in AWS's binary event-stream
  framing, which is a separate piece of work. ``complete()`` is enough for
  the agent loop, and the runtime only streams from a provider that can.

The HTTP transport is the Ollama adapter's: ``http.client`` in a daemon
worker thread that the caller can end (see ``ollama.py``). It follows no
redirects and reads no proxy settings, so neither can send the key elsewhere.

The API key is held in a ``SecretStr``. It is put in exactly one place, the
``Authorization`` header, and it is scrubbed from any text Bedrock sends back
before that text is quoted in an error.
"""

from __future__ import annotations

import contextlib
import http.client
import json
import re
import ssl
import time
from collections.abc import Callable
from typing import Any
from urllib.parse import quote, urlsplit

from pydantic import SecretStr, ValidationError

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

# The worker-thread transport is shared with the Ollama adapter on purpose:
# its cancellation rules (ADR-0013 section 9) took several reviews to get
# right on Windows, and a second copy would drift.
from vanthor.gateway.ollama import _await_in_worker, _Call
from vanthor.gateway.provider import ModelRequest, ModelResponse, StopReason

PROVIDER_NAME = "bedrock"
DEFAULT_REGION = "us-east-1"
DEFAULT_TIMEOUT_SECONDS = 60.0
# A Converse reply is a few kilobytes. The cap exists so a broken or hostile
# server cannot make the harness buffer an unbounded body.
DEFAULT_MAX_RESPONSE_BYTES = 4 * 1024 * 1024
_MAX_ERROR_BODY_BYTES = 64 * 1024
_READ_CHUNK_BYTES = 64 * 1024
_MAX_ID_CHARS = 128
_LOOPBACK_HOSTS = frozenset({"127.0.0.1", "localhost", "::1"})
_REDACTED = "[redacted]"
# us-east-1, eu-central-2, us-gov-west-1, ap-southeast-5 ...
_REGION_PATTERN = re.compile(r"[a-z]{2}(-[a-z]+)+-\d{1,2}")

# What Converse's stop reasons mean for VANTHOR.
_FINISHED = frozenset({"end_turn", "stop_sequence"})
_TRUNCATED = frozenset({"max_tokens", "model_context_window_exceeded"})
_FILTERED = frozenset({"guardrail_intervened", "content_filtered"})
# Content blocks that carry no part of the answer. Reasoning is not part of
# VANTHOR's message type yet (the same choice as the Anthropic adapter), so it
# is dropped. Models with reasoning that is always on, such as Ergo, send it.
_IGNORED_BLOCKS = frozenset({"reasoningContent"})


def default_base_url(region: str) -> str:
    return f"https://bedrock-runtime.{region}.amazonaws.com"


def check_region(region: str) -> str:
    """Validate an AWS region name. Raises :class:`ValueError`.

    The region becomes part of a host name, so it is checked against the
    shape of a real region rather than trusted.
    """
    if _REGION_PATTERN.fullmatch(region) is None:
        raise ValueError(f"{region!r} is not an AWS region name (for example us-east-1)")
    return region


def normalize_bedrock_base_url(url: str) -> str:
    """Validate an endpoint override. Raises :class:`ValueError`.

    Plain ``http://`` is only accepted for a loopback host: every request
    carries the API key, so an unencrypted URL anywhere else would send the
    key in the clear.
    """
    normalized = normalize_base_url(url)
    parts = urlsplit(normalized)
    if parts.scheme != "https" and parts.hostname not in _LOOPBACK_HOSTS:
        raise ValueError("base URL must use https:// (http:// is only allowed for a local host)")
    return normalized


class BedrockProvider:
    """A :class:`~vanthor.gateway.provider.ModelProvider` backed by Bedrock's Converse API."""

    def __init__(
        self,
        *,
        api_key: SecretStr,
        region: str = DEFAULT_REGION,
        base_url: str | None = None,
        timeout_seconds: float = DEFAULT_TIMEOUT_SECONDS,
        max_response_bytes: int = DEFAULT_MAX_RESPONSE_BYTES,
        id_factory: Callable[[], str] = new_tool_call_id,
    ) -> None:
        if not api_key.get_secret_value().strip():
            raise ConfigurationError("the Bedrock API key is empty")
        try:
            check_region(region)
            self._base_url = normalize_bedrock_base_url(base_url or default_base_url(region))
        except ValueError as exc:
            raise ConfigurationError(f"invalid Bedrock endpoint: {exc}") from exc
        if timeout_seconds <= 0:
            raise ConfigurationError("the Bedrock timeout must be greater than zero")
        if max_response_bytes <= 0:
            raise ConfigurationError("the Bedrock response size cap must be greater than zero")
        parts = urlsplit(self._base_url)
        self._host, self._port, self._prefix = parts.hostname or "", parts.port, parts.path
        self._tls = ssl.create_default_context() if parts.scheme == "https" else None
        self._api_key = api_key
        self._region = region
        self._timeout = float(timeout_seconds)
        self._max_response_bytes = max_response_bytes
        self._id_factory = id_factory

    @property
    def name(self) -> str:
        return PROVIDER_NAME

    @property
    def base_url(self) -> str:
        return self._base_url

    def __repr__(self) -> str:  # never shows the key
        return f"BedrockProvider(base_url={self._base_url!r})"

    async def complete(self, request: ModelRequest) -> ModelResponse:
        try:
            body = json.dumps(self._encode_request(request), allow_nan=False).encode("utf-8")
            path = f"{self._prefix}/model/{quote(request.model, safe='')}/converse"
            call = _Call()
            raw = await _await_in_worker(lambda: self._exchange(path, body, call), call)
            return self._decode_response(raw, request)
        except VanthorError:
            raise
        except Exception as exc:
            # A bug in this adapter: not retryable, and not chained, because
            # the exception's frames could hold the request and the key.
            raise ProviderError(
                f"bedrock adapter failed unexpectedly ({type(exc).__name__})", retryable=False
            ) from None

    # ------------------------------------------------------------ encoding
    def _encode_request(self, request: ModelRequest) -> dict[str, Any]:
        system: list[dict[str, Any]] = [{"text": request.system}] if request.system else []
        messages: list[dict[str, Any]] = []
        for message in request.messages:
            if message.role is Role.SYSTEM:
                if message.text:
                    system.append({"text": message.text})
                continue
            role, content = self._encode_message(message)
            if not content:
                continue
            if messages and messages[-1]["role"] == role:
                # Converse wants user and assistant turns to alternate. Tool
                # results travel in a user turn, so a user message that follows
                # them joins the same turn.
                messages[-1]["content"].extend(content)
            else:
                messages.append({"role": role, "content": content})
        body: dict[str, Any] = {
            "messages": messages,
            "inferenceConfig": {"maxTokens": request.max_output_tokens},
        }
        if system:
            body["system"] = system
        if request.tools:
            body["toolConfig"] = {
                "tools": [
                    {
                        "toolSpec": {
                            "name": tool.name,
                            "description": tool.description,
                            "inputSchema": {"json": tool.input_schema},
                        }
                    }
                    for tool in request.tools
                ]
            }
        return body

    @staticmethod
    def _encode_message(message: Message) -> tuple[str, list[dict[str, Any]]]:
        if message.role is Role.TOOL:
            return "user", [
                {
                    "toolResult": {
                        "toolUseId": result.tool_call_id,
                        "content": [{"text": result.content}],
                        "status": "error" if result.is_error else "success",
                    }
                }
                for result in message.tool_results
            ]
        content: list[dict[str, Any]] = []
        # Converse rejects an empty text block, so blank text is left out.
        if message.text and message.text.strip():
            content.append({"text": message.text})
        if message.role is Role.ASSISTANT:
            content.extend(
                {"toolUse": {"toolUseId": call.id, "name": call.name, "input": call.arguments}}
                for call in message.tool_calls
            )
            return "assistant", content
        return "user", content

    # ----------------------------------------------------------- transport
    def _exchange(self, path: str, body: bytes, call: _Call) -> bytes:
        """POST ``body`` and return the reply body. Blocking: runs in the
        worker thread, which owns the connection from open to close."""
        deadline = time.monotonic() + self._timeout
        connection: http.client.HTTPConnection
        if self._tls is not None:
            connection = http.client.HTTPSConnection(
                self._host, self._port, timeout=self._timeout, context=self._tls
            )
        else:
            connection = http.client.HTTPConnection(self._host, self._port, timeout=self._timeout)
        sent = False
        try:
            connection.connect()
            if not call.attach(connection.sock):
                raise ProviderError("the bedrock call was abandoned before it was sent")
            connection.request(
                "POST",
                path,
                body=body,
                headers={
                    "Content-Type": "application/json",
                    "Accept": "application/json",
                    "Authorization": f"Bearer {self._api_key.get_secret_value()}",
                    "User-Agent": "vanthor",
                    "Connection": "close",
                },
            )
            sent = True
            with connection.getresponse() as response:
                if not 200 <= response.status <= 299:
                    raise self._status_error(response.status, response)
                return self._read_capped(response, deadline)
        except VanthorError:
            raise
        except (OSError, http.client.HTTPException) as exc:
            raise self._transport_error(exc, sent=sent) from None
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
                raise ProviderError(
                    f"bedrock did not finish responding within {self._timeout:g}s",
                    retryable=True,
                    unmetered=True,
                )
            chunk = response.read1(_READ_CHUNK_BYTES)
            if not chunk:
                break
            total += len(chunk)
            if total > self._max_response_bytes:
                raise self._too_large()
            chunks.append(chunk)
        if declared is not None and total < declared:
            raise ProviderError(
                "bedrock closed the connection before the response was complete",
                retryable=True,
                unmetered=True,
            )
        return b"".join(chunks)

    def _too_large(self) -> InvalidModelResponse:
        return InvalidModelResponse(
            f"bedrock response exceeded the {self._max_response_bytes}-byte limit"
        )

    def _scrub(self, text: str) -> str:
        key = self._api_key.get_secret_value()
        return clip_detail(text.replace(key, _REDACTED) if key else text)

    def _status_error(self, status: int, response: http.client.HTTPResponse) -> ProviderError:
        error_type = (response.headers.get("x-amzn-ErrorType") or "").split(":")[0]
        detail = ""
        try:
            parsed = strict_json_loads(response.read(_MAX_ERROR_BODY_BYTES))
            if isinstance(parsed, dict):
                text = parsed.get("message", parsed.get("Message"))
                if isinstance(text, str):
                    detail = self._scrub(text)
        except (OSError, ValueError, http.client.HTTPException):
            detail = ""  # the status code alone is enough to classify the failure
        message = f"bedrock returned HTTP {status}"
        if error_type:
            message += f" ({self._scrub(error_type)})"
        if detail:
            message += f": {detail}"
        if status in (401, 403):
            message += (
                f" (check that AWS_BEARER_TOKEN_BEDROCK is a current Bedrock API key for "
                f"{self._region}, and that the model is enabled in that region)"
            )
        elif status == 404:
            message += " (is the model ID right? cross-region models need a prefix like us.)"
        return ProviderError(message, retryable=is_retryable_status(status))

    def _transport_error(self, exc: Exception, *, sent: bool) -> ProviderError:
        if isinstance(exc, ssl.SSLCertVerificationError):
            return ProviderError(
                f"bedrock TLS certificate verification failed for {self._base_url}",
                retryable=False,
            )
        if isinstance(exc, http.client.IncompleteRead):
            return ProviderError(
                "bedrock closed the connection before the response was complete",
                retryable=True,
                unmetered=True,
            )
        if isinstance(exc, TimeoutError):
            return ProviderError(
                f"bedrock request timed out after {self._timeout:g}s",
                retryable=True,
                unmetered=sent,
            )
        return ProviderError(
            f"connection to bedrock at {self._base_url} failed ({type(exc).__name__})",
            retryable=True,
            unmetered=sent,
        )

    # ------------------------------------------------------------ decoding
    def _decode_response(self, raw: bytes, request: ModelRequest) -> ModelResponse:
        try:
            data = strict_json_loads(raw)
        except ValueError:
            raise InvalidModelResponse("bedrock response was not valid JSON") from None
        if not isinstance(data, dict):
            raise InvalidModelResponse("bedrock response was not a JSON object")
        output = data.get("output")
        wire_message = output.get("message") if isinstance(output, dict) else None
        if not isinstance(wire_message, dict):
            raise InvalidModelResponse("bedrock response had no output message")
        if wire_message.get("role") != "assistant":
            raise InvalidModelResponse("bedrock response message was not from the assistant")
        content = wire_message.get("content")
        if not isinstance(content, list):
            raise InvalidModelResponse("bedrock response content was not a list")

        texts: list[str] = []
        calls: list[ToolCall] = []
        seen_ids: set[str] = set()
        for block in content:
            if not isinstance(block, dict):
                raise InvalidModelResponse(
                    "bedrock response had a content block that was not an object"
                )
            if "text" in block:
                if not isinstance(block["text"], str):
                    raise InvalidModelResponse("bedrock response text was not a string")
                texts.append(block["text"])
            elif "toolUse" in block:
                calls.append(self._decode_tool_use(block["toolUse"], seen_ids))
            elif not block.keys() <= _IGNORED_BLOCKS:
                shown = clip_detail(",".join(sorted(str(k) for k in block)), 60)
                raise InvalidModelResponse(f"bedrock returned an unknown content block ({shown})")

        text = "".join(texts)
        stop_reason = self._decode_stop_reason(data.get("stopReason"), has_calls=bool(calls))
        usage_data = data.get("usage")
        usage = usage_data if isinstance(usage_data, dict) else {}
        try:
            return ModelResponse(
                message=Message.assistant(
                    text=text if text.strip() else None, tool_calls=tuple(calls)
                ),
                stop_reason=stop_reason,
                usage=Usage(
                    input_tokens=_token_count(usage.get("inputTokens")),
                    output_tokens=_token_count(usage.get("outputTokens")),
                ),
                # The model that was asked for: the name selects the price
                # (ADR-0012), and a server must not choose its own price.
                model=request.model,
            )
        except ValidationError:
            raise InvalidModelResponse(
                "bedrock response did not fit the provider-independent response shape"
            ) from None

    def _decode_tool_use(self, wire: object, seen_ids: set[str]) -> ToolCall:
        if not isinstance(wire, dict):
            raise InvalidModelResponse("bedrock tool call was not an object")
        name = wire.get("name")
        if not isinstance(name, str) or not name:
            raise InvalidModelResponse("bedrock tool call had no name")
        call_id = wire.get("toolUseId")
        if (
            not isinstance(call_id, str)
            or not call_id
            or len(call_id) > _MAX_ID_CHARS
            or call_id in seen_ids
        ):
            # The runtime pairs results with calls by ID, so a missing or
            # repeated one is replaced rather than trusted.
            call_id = self._id_factory()
        seen_ids.add(call_id)
        arguments = wire.get("input")
        if arguments is None:
            arguments = {}
        if isinstance(arguments, str):
            try:
                arguments = strict_json_loads(arguments)
            except ValueError:
                raise InvalidModelResponse(
                    "bedrock tool call arguments were not valid JSON"
                ) from None
        if not isinstance(arguments, dict):
            raise InvalidModelResponse("bedrock tool call arguments were not a JSON object")
        try:
            return ToolCall(id=call_id, name=name, arguments=arguments)
        except ValidationError:
            raise InvalidModelResponse("bedrock tool call was malformed") from None

    @staticmethod
    def _decode_stop_reason(stop_reason: object, *, has_calls: bool) -> StopReason:
        if stop_reason in _TRUNCATED:
            return StopReason.MAX_TOKENS
        if stop_reason in _FILTERED:
            # The same request would be blocked the same way.
            raise ProviderError(f"bedrock blocked the response ({stop_reason})", retryable=False)
        if has_calls:
            return StopReason.TOOL_USE
        if stop_reason == "tool_use":
            raise InvalidModelResponse("bedrock stopped for tool use but sent no tool call")
        if stop_reason in _FINISHED:
            return StopReason.END_TURN
        shown = clip_detail(stop_reason, 40) if isinstance(stop_reason, str) else "non-string"
        raise InvalidModelResponse(f"bedrock returned an unknown stopReason ({shown})")


def _token_count(value: object) -> int:
    """A missing or nonsensical count is 0 ("not reported"). An impossible one
    means a broken or hostile server, so the response is rejected."""
    if not isinstance(value, int) or isinstance(value, bool) or value < 0:
        return 0
    if value > MAX_TOKEN_COUNT:
        raise InvalidModelResponse("bedrock reported an impossibly large token count")
    return value
