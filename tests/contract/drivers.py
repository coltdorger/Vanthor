"""Provider drivers: how the contract suite talks to each provider.

The contract tests in ``test_provider_contract.py`` describe behavior every
:class:`~vanthor.gateway.provider.ModelProvider` must have. They cannot know
how to make a particular provider *produce* that behavior: a mock is scripted
in Python, Ollama is scripted by putting wire-format JSON on a fake server,
and a future SDK-based adapter will be scripted through a fake transport.
A :class:`ProviderDriver` hides that difference.

Adding an adapter to the contract suite
---------------------------------------
1. Subclass :class:`ProviderDriver` and implement the four ``prime_*`` /
   ``tool_results_seen`` methods using a fake backend (for an HTTP API,
   :class:`tests.contract.fake_http.ScriptedHttpServer` plus the provider's
   base-URL option is usually enough).
2. Declare which :class:`Failure` and :class:`Malformation` cases the backend
   can produce, and implement ``prime_failure`` / ``prime_malformed`` for them.
3. Append the class to :data:`DRIVERS`.

Every contract test then runs against the new adapter with no other change.

Streaming (ADR-0013)
--------------------
A driver for a provider that can stream sets ``streams = True``. The streaming
contract (``test_streaming_contract.py``) sets ``driver.streaming = True``
before priming, and from then on the ``prime_*`` methods must script the
*streamed* form of the same answers. For a provider scripted in Python that
changes nothing. For an HTTP backend it changes the wire format of the reply.
"""

from __future__ import annotations

import json
from abc import ABC, abstractmethod
from enum import StrEnum
from types import TracebackType
from typing import ClassVar, Self

from pydantic import SecretStr

from tests.contract import fake_anthropic, fake_bedrock, fake_ollama, fake_openai
from tests.contract.fake_http import Reply, ScriptedHttpServer, json_reply, unused_local_url
from vanthor.core.errors import ProviderError
from vanthor.core.messages import ToolCall
from vanthor.gateway.anthropic import AnthropicProvider
from vanthor.gateway.bedrock import BedrockProvider
from vanthor.gateway.mock import (
    ArithmeticMockProvider,
    ScriptedMockProvider,
    ScriptedStream,
    ScriptStep,
    final,
    tool_use,
)
from vanthor.gateway.ollama import OllamaProvider
from vanthor.gateway.openai_compat import StreamingOpenAICompatProvider
from vanthor.gateway.provider import ModelProvider, ModelRequest, ModelResponse, StopReason
from vanthor.gateway.routing import Route, RoutingProvider
from vanthor.gateway.streaming import (
    StreamEvent,
    StreamStart,
    StreamStop,
    TextDelta,
    ToolCallArgumentsDelta,
    ToolCallEnd,
    ToolCallStart,
)

# The one workflow every provider is asked to perform.
OBJECTIVE = "Calculate 25 multiplied by 17"
TOOL_NAME = "calculator"
TOOL_ARGUMENTS = {"operation": "multiply", "a": 25, "b": 17}
FINAL_ANSWER = "The result is 425."


class Failure(StrEnum):
    """Ways a provider call can fail outright."""

    RATE_LIMITED = "rate_limited"  # HTTP 429
    SERVER_ERROR = "server_error"  # HTTP 5xx
    TIMEOUT = "timeout"
    CONNECTION_REFUSED = "connection_refused"
    UNAUTHORIZED = "unauthorized"  # HTTP 401
    BAD_REQUEST = "bad_request"  # HTTP 400


# The contract (ADR-0011): transient failures are retryable, the rest are not.
EXPECTED_RETRYABLE: dict[Failure, bool] = {
    Failure.RATE_LIMITED: True,
    Failure.SERVER_ERROR: True,
    Failure.TIMEOUT: True,
    Failure.CONNECTION_REFUSED: True,
    Failure.UNAUTHORIZED: False,
    Failure.BAD_REQUEST: False,
}


class Malformation(StrEnum):
    """Ways a provider can answer successfully with something unusable."""

    NOT_JSON = "not_json"
    WRONG_SHAPE = "wrong_shape"  # valid JSON that is not a chat response
    BAD_TOOL_ARGUMENTS = "bad_tool_arguments"  # tool arguments that are not an object


class StreamFault(StrEnum):
    """Ways a stream can go wrong after it has started (ADR-0013)."""

    CUT_BEFORE_OUTPUT = "cut_before_output"  # the connection drops before any text
    CUT_AFTER_OUTPUT = "cut_after_output"  # the connection drops part way through the text
    BAD_TOOL_ARGUMENTS = "bad_tool_arguments"  # streamed arguments never form a JSON object


# Text that has arrived before a CUT_AFTER_OUTPUT fault drops the connection.
PARTIAL_TEXT = "The result is "


class ProviderDriver(ABC):
    """Scripts one provider's backend for the contract tests."""

    id: ClassVar[str]
    failures: ClassVar[frozenset[Failure]] = frozenset()
    # True when prime_failure() scripts a ready-made ProviderError instead of
    # producing a real transport failure (a status code, a hung socket, a
    # refused connection). Such a driver chooses the retryable flag itself, so
    # it can't show that anything is *classified* correctly, and the
    # classification test leaves it out. Real adapters keep the default.
    failures_are_scripted: ClassVar[bool] = False
    malformations: ClassVar[frozenset[Malformation]] = frozenset()
    # Whether the provider offers stream(), and which stream faults the
    # backend can simulate.
    streams: ClassVar[bool] = False
    stream_faults: ClassVar[frozenset[StreamFault]] = frozenset()
    # Set by the streaming contract tests before priming: script the answers
    # in their streamed form.
    streaming: bool = False

    def __enter__(self) -> Self:
        return self

    def __exit__(
        self,
        exc_type: type[BaseException] | None,
        exc: BaseException | None,
        tb: TracebackType | None,
    ) -> None:
        return None

    @property
    @abstractmethod
    def provider(self) -> ModelProvider:
        """The provider under test. Read it *after* priming."""

    @abstractmethod
    def prime_text_answer(self) -> str:
        """Make the next completion a plain text answer. Returns the prompt to send."""

    @abstractmethod
    def prime_tool_call(self) -> str:
        """Make the next completion request ``TOOL_NAME(TOOL_ARGUMENTS)``.

        Returns the prompt to send.
        """

    @abstractmethod
    def prime_answer_after_tool(self) -> None:
        """Make the completion that follows a tool result answer ``FINAL_ANSWER``."""

    @abstractmethod
    def tool_results_seen(self) -> list[str]:
        """Tool result contents the backend received in the most recent request."""

    def prime_failure(self, failure: Failure) -> None:
        raise NotImplementedError(f"{self.id} cannot simulate {failure}")

    def prime_malformed(self, malformation: Malformation) -> None:
        raise NotImplementedError(f"{self.id} cannot simulate {malformation}")

    def prime_stream_fault(self, fault: StreamFault) -> None:
        raise NotImplementedError(f"{self.id} cannot simulate {fault}")


# --------------------------------------------------------------- mock drivers
class _RecordingArithmeticMock(ArithmeticMockProvider):
    """The real arithmetic mock, plus a record of what it was sent."""

    def __init__(self) -> None:
        super().__init__()
        self.requests: list[ModelRequest] = []

    async def complete(self, request: ModelRequest) -> ModelResponse:
        self.requests.append(request)
        return await super().complete(request)


def _results_in(request: ModelRequest) -> list[str]:
    return [r.content for m in request.messages for r in m.tool_results]


class ArithmeticMockDriver(ProviderDriver):
    """The arithmetic mock decides from the prompt, so priming is choosing a prompt."""

    id = "mock-arithmetic"
    streams = True

    def __init__(self) -> None:
        self._provider = _RecordingArithmeticMock()

    @property
    def provider(self) -> ModelProvider:
        return self._provider

    def prime_text_answer(self) -> str:
        return "Tell me about yourself."

    def prime_tool_call(self) -> str:
        return OBJECTIVE

    def prime_answer_after_tool(self) -> None:
        return None  # it phrases the tool result itself

    def tool_results_seen(self) -> list[str]:
        return _results_in(self._provider.requests[-1])


class ScriptedMockDriver(ProviderDriver):
    id = "mock-scripted"
    failures = frozenset(Failure)
    failures_are_scripted = True
    streams = True
    stream_faults = frozenset(StreamFault)

    def __init__(self) -> None:
        self._provider: ScriptedMockProvider | None = None
        self._calls = 0

    def _script(self, step: ScriptStep) -> None:
        if self._provider is None:
            self._provider = ScriptedMockProvider([step])
        else:
            self._provider.append(step)

    @property
    def provider(self) -> ModelProvider:
        if self._provider is None:  # nothing primed: any call is a scripting mistake
            self._provider = ScriptedMockProvider([ProviderError("nothing was primed")])
        return self._provider

    def prime_text_answer(self) -> str:
        self._script(final("Hello from the scripted mock."))
        return "Say hello."

    def prime_tool_call(self) -> str:
        self._calls += 1
        call = ToolCall(id=f"scripted_{self._calls}", name=TOOL_NAME, arguments=TOOL_ARGUMENTS)
        self._script(tool_use(call))
        return OBJECTIVE

    def prime_answer_after_tool(self) -> None:
        self._script(final(FINAL_ANSWER))

    def tool_results_seen(self) -> list[str]:
        assert self._provider is not None
        return _results_in(self._provider.requests[-1])

    def prime_failure(self, failure: Failure) -> None:
        self._script(
            ProviderError(f"simulated {failure.value}", retryable=EXPECTED_RETRYABLE[failure])
        )

    def prime_stream_fault(self, fault: StreamFault) -> None:
        dropped = ProviderError("simulated connection drop", retryable=True)
        events: tuple[StreamEvent | Exception, ...]
        if fault is StreamFault.CUT_BEFORE_OUTPUT:
            events = (StreamStart(model="mock-scripted-1"), dropped)
        elif fault is StreamFault.CUT_AFTER_OUTPUT:
            events = (StreamStart(model="mock-scripted-1"), TextDelta(text=PARTIAL_TEXT), dropped)
        else:
            events = (
                StreamStart(model="mock-scripted-1"),
                ToolCallStart(index=0, id="scripted_bad", name=TOOL_NAME),
                ToolCallArgumentsDelta(index=0, fragment='{"operation": "multiply", "a": 25'),
                ToolCallEnd(index=0),
                StreamStop(stop_reason=StopReason.TOOL_USE),
            )
        self._script(ScriptedStream(events))


# -------------------------------------------------------------- Ollama driver
class OllamaDriver(ProviderDriver):
    """The Ollama adapter against a fake Ollama server on 127.0.0.1."""

    id = "ollama"
    failures = frozenset(Failure)
    malformations = frozenset(Malformation)
    streams = True
    stream_faults = frozenset(StreamFault)

    _STATUS: ClassVar[dict[Failure, int]] = {
        Failure.RATE_LIMITED: 429,
        Failure.SERVER_ERROR: 503,
        Failure.UNAUTHORIZED: 401,
        Failure.BAD_REQUEST: 400,
    }

    def __init__(self) -> None:
        self._server = ScriptedHttpServer()
        self._provider: OllamaProvider | None = None

    def __enter__(self) -> Self:
        self._server.__enter__()
        self._provider = OllamaProvider(base_url=self._server.url, timeout_seconds=5)
        return self

    def __exit__(
        self,
        exc_type: type[BaseException] | None,
        exc: BaseException | None,
        tb: TracebackType | None,
    ) -> None:
        self._server.__exit__(exc_type, exc, tb)

    @property
    def provider(self) -> ModelProvider:
        assert self._provider is not None, "use the driver as a context manager"
        return self._provider

    def _enqueue_text(self, text: str) -> None:
        if self.streaming:
            # Three pieces, cut at fixed places, the last one inside a word.
            cuts = (len(text) // 3, 2 * len(text) // 3)
            pieces = (text[: cuts[0]], text[cuts[0] : cuts[1]], text[cuts[1] :])
            self._server.enqueue(fake_ollama.text_stream(*pieces))
        else:
            self._server.enqueue(fake_ollama.text_reply(text))

    def prime_text_answer(self) -> str:
        self._enqueue_text("Hello from the fake Ollama server.")
        return "Say hello."

    def prime_tool_call(self) -> str:
        call = {"name": TOOL_NAME, "arguments": TOOL_ARGUMENTS}
        if self.streaming:
            self._server.enqueue(fake_ollama.tool_call_stream(call))
        else:
            self._server.enqueue(fake_ollama.tool_call_reply(call))
        return OBJECTIVE

    def prime_answer_after_tool(self) -> None:
        self._enqueue_text(FINAL_ANSWER)

    def tool_results_seen(self) -> list[str]:
        messages = self._server.last_request.json()["messages"]
        return [m["content"] for m in messages if m["role"] == "tool"]

    def prime_failure(self, failure: Failure) -> None:
        if failure is Failure.CONNECTION_REFUSED:
            self._provider = OllamaProvider(base_url=unused_local_url(), timeout_seconds=5)
        elif failure is Failure.TIMEOUT:
            self._provider = OllamaProvider(base_url=self._server.url, timeout_seconds=0.3)
            self._server.enqueue(Reply(hang=True))
        else:
            self._server.enqueue(fake_ollama.error_reply(self._STATUS[failure]))

    def prime_malformed(self, malformation: Malformation) -> None:
        if malformation is Malformation.NOT_JSON:
            self._server.enqueue(Reply(body=b"<html>not json</html>"))
        elif malformation is Malformation.WRONG_SHAPE:
            self._server.enqueue(json_reply({"unexpected": ["shape"]}))
        else:
            self._server.enqueue(
                fake_ollama.tool_call_reply({"name": TOOL_NAME, "arguments": [1, 2, 3]})
            )

    def prime_stream_fault(self, fault: StreamFault) -> None:
        if fault is StreamFault.CUT_BEFORE_OUTPUT:
            # Headers and an empty first line arrive, then the connection drops.
            reply = fake_ollama.ndjson_reply(fake_ollama.stream_line(), cut_after_parts=True)
        elif fault is StreamFault.CUT_AFTER_OUTPUT:
            reply = fake_ollama.ndjson_reply(
                *fake_ollama.text_lines(PARTIAL_TEXT), cut_after_parts=True
            )
        else:
            # A string that is not a complete JSON object, as a compatibility
            # layer that streams argument text might leave it.
            reply = fake_ollama.tool_call_stream(
                {"name": TOOL_NAME, "arguments": '{"operation": "multiply", "a": 25'}
            )
        self._server.enqueue(reply)


# ----------------------------------------------------------- Anthropic driver
class AnthropicDriver(ProviderDriver):
    """The Anthropic adapter and the real SDK against a fake Messages API on 127.0.0.1.

    Only the server is fake. The SDK builds the request, speaks HTTP over a
    real socket, and parses the JSON or server-sent events that come back.
    """

    id = "anthropic"
    failures = frozenset(Failure)
    malformations = frozenset(Malformation)
    streams = True
    stream_faults = frozenset(StreamFault)

    _STATUS: ClassVar[dict[Failure, int]] = {
        Failure.RATE_LIMITED: 429,
        Failure.SERVER_ERROR: 529,  # "overloaded", the API's own transient status
        Failure.UNAUTHORIZED: 401,
        Failure.BAD_REQUEST: 400,
    }

    def __init__(self) -> None:
        self._server = ScriptedHttpServer()
        self._provider: AnthropicProvider | None = None
        self._calls = 0

    def _build(self, base_url: str, timeout_seconds: float = 5) -> AnthropicProvider:
        return AnthropicProvider(
            api_key=fake_anthropic.FAKE_API_KEY, base_url=base_url, timeout_seconds=timeout_seconds
        )

    def __enter__(self) -> Self:
        self._server.__enter__()
        self._provider = self._build(self._server.url)
        return self

    def __exit__(
        self,
        exc_type: type[BaseException] | None,
        exc: BaseException | None,
        tb: TracebackType | None,
    ) -> None:
        self._server.__exit__(exc_type, exc, tb)

    @property
    def provider(self) -> ModelProvider:
        assert self._provider is not None, "use the driver as a context manager"
        return self._provider

    def _enqueue_text(self, text: str) -> None:
        if self.streaming:
            cuts = (len(text) // 3, 2 * len(text) // 3)
            pieces = (text[: cuts[0]], text[cuts[0] : cuts[1]], text[cuts[1] :])
            self._server.enqueue(fake_anthropic.text_stream(*pieces))
        else:
            self._server.enqueue(fake_anthropic.text_reply(text))

    def prime_text_answer(self) -> str:
        self._enqueue_text("Hello from the fake Messages API.")
        return "Say hello."

    def prime_tool_call(self) -> str:
        # The API gives every call its own ID, and the adapter keeps it.
        self._calls += 1
        call_id = f"toolu_test_{self._calls:04d}"
        if self.streaming:
            # The arguments arrive as JSON text cut at arbitrary places.
            text = json.dumps(TOOL_ARGUMENTS)
            fragments = ("", text[:9], text[9:23], text[23:])
            reply = fake_anthropic.tool_call_stream(TOOL_NAME, *fragments, call_id=call_id)
        else:
            reply = fake_anthropic.tool_call_reply(
                fake_anthropic.tool_use_block(TOOL_NAME, TOOL_ARGUMENTS, call_id)
            )
        self._server.enqueue(reply)
        return OBJECTIVE

    def prime_answer_after_tool(self) -> None:
        self._enqueue_text(FINAL_ANSWER)

    def tool_results_seen(self) -> list[str]:
        # Tool results travel as tool_result blocks inside a user message.
        return [
            block["content"]
            for message in self._server.last_request.json()["messages"]
            if isinstance(message["content"], list)
            for block in message["content"]
            if block["type"] == "tool_result"
        ]

    def prime_failure(self, failure: Failure) -> None:
        if failure is Failure.CONNECTION_REFUSED:
            self._provider = self._build(unused_local_url())
        elif failure is Failure.TIMEOUT:
            self._provider = self._build(self._server.url, timeout_seconds=0.3)
            self._server.enqueue(Reply(hang=True))
        else:
            self._server.enqueue(fake_anthropic.error_reply(self._STATUS[failure]))

    def prime_malformed(self, malformation: Malformation) -> None:
        if malformation is Malformation.NOT_JSON:
            self._server.enqueue(Reply(body=b"<html>not json</html>"))
        elif malformation is Malformation.WRONG_SHAPE:
            self._server.enqueue(json_reply({"unexpected": ["shape"]}))
        elif self.streaming:
            self.prime_stream_fault(StreamFault.BAD_TOOL_ARGUMENTS)
        else:
            self._server.enqueue(
                fake_anthropic.tool_call_reply(fake_anthropic.tool_use_block(TOOL_NAME, [1, 2, 3]))
            )

    def prime_stream_fault(self, fault: StreamFault) -> None:
        if fault is StreamFault.CUT_BEFORE_OUTPUT:
            reply = fake_anthropic.sse_reply(
                fake_anthropic.message_start(), fake_anthropic.ping(), cut_after_parts=True
            )
        elif fault is StreamFault.CUT_AFTER_OUTPUT:
            reply = fake_anthropic.sse_reply(
                fake_anthropic.message_start(),
                *fake_anthropic.text_block_events(0, PARTIAL_TEXT, stop=False),
                cut_after_parts=True,
            )
        else:
            # The block ends, but its JSON text never closed.
            reply = fake_anthropic.tool_call_stream(TOOL_NAME, '{"operation": "multiply", "a": 25')
        self._server.enqueue(reply)


# ------------------------------------------------- OpenAI-compatible driver
class OpenAICompatDriver(ProviderDriver):
    """The OpenAI-compatible adapter against a fake ``/chat/completions`` on
    127.0.0.1 (ADR-0024, section 4). Only the server is fake: the adapter
    speaks HTTP over a real socket and reads real server-sent events."""

    id = "openai-compat"
    failures = frozenset(Failure)
    malformations = frozenset(Malformation)
    streams = True
    stream_faults = frozenset(StreamFault)

    _STATUS: ClassVar[dict[Failure, int]] = {
        Failure.RATE_LIMITED: 429,
        Failure.SERVER_ERROR: 503,
        Failure.UNAUTHORIZED: 401,
        Failure.BAD_REQUEST: 400,
    }

    def __init__(self) -> None:
        self._server = ScriptedHttpServer()
        self._provider: StreamingOpenAICompatProvider | None = None
        self._calls = 0

    def _build(self, base_url: str, timeout_seconds: float = 5) -> StreamingOpenAICompatProvider:
        return StreamingOpenAICompatProvider(
            name="contract",
            base_url=f"{base_url}/v1",
            api_key=SecretStr(fake_openai.FAKE_API_KEY),
            timeout_seconds=timeout_seconds,
        )

    def __enter__(self) -> Self:
        self._server.__enter__()
        self._provider = self._build(self._server.url)
        return self

    def __exit__(
        self,
        exc_type: type[BaseException] | None,
        exc: BaseException | None,
        tb: TracebackType | None,
    ) -> None:
        self._server.__exit__(exc_type, exc, tb)

    @property
    def provider(self) -> ModelProvider:
        assert self._provider is not None, "use the driver as a context manager"
        return self._provider

    def _enqueue_text(self, text: str) -> None:
        if self.streaming:
            cuts = (len(text) // 3, 2 * len(text) // 3)
            pieces = (text[: cuts[0]], text[cuts[0] : cuts[1]], text[cuts[1] :])
            self._server.enqueue(fake_openai.text_stream(*pieces))
        else:
            self._server.enqueue(fake_openai.text_reply(text))

    def prime_text_answer(self) -> str:
        self._enqueue_text("Hello from the fake OpenAI-compatible server.")
        return "Say hello."

    def prime_tool_call(self) -> str:
        self._calls += 1
        call_id = f"call_test_{self._calls:04d}"
        if self.streaming:
            # The arguments arrive as JSON text cut at arbitrary places.
            text = json.dumps(TOOL_ARGUMENTS)
            reply = fake_openai.tool_call_stream(
                TOOL_NAME, text[:9], text[9:23], text[23:], call_id=call_id
            )
        else:
            reply = fake_openai.tool_call_reply(
                fake_openai.tool_call(TOOL_NAME, TOOL_ARGUMENTS, call_id)
            )
        self._server.enqueue(reply)
        return OBJECTIVE

    def prime_answer_after_tool(self) -> None:
        self._enqueue_text(FINAL_ANSWER)

    def tool_results_seen(self) -> list[str]:
        messages = self._server.last_request.json()["messages"]
        return [m["content"] for m in messages if m["role"] == "tool"]

    def prime_failure(self, failure: Failure) -> None:
        if failure is Failure.CONNECTION_REFUSED:
            self._provider = self._build(unused_local_url())
        elif failure is Failure.TIMEOUT:
            self._provider = self._build(self._server.url, timeout_seconds=0.3)
            self._server.enqueue(Reply(hang=True))
        else:
            self._server.enqueue(fake_openai.error_reply(self._STATUS[failure]))

    def prime_malformed(self, malformation: Malformation) -> None:
        if malformation is Malformation.NOT_JSON:
            self._server.enqueue(Reply(body=b"<html>not json</html>"))
        elif malformation is Malformation.WRONG_SHAPE:
            self._server.enqueue(json_reply({"unexpected": ["shape"]}))
        elif self.streaming:
            self.prime_stream_fault(StreamFault.BAD_TOOL_ARGUMENTS)
        else:
            self._server.enqueue(
                fake_openai.tool_call_reply(fake_openai.tool_call(TOOL_NAME, [1, 2, 3]))
            )

    def prime_stream_fault(self, fault: StreamFault) -> None:
        if fault is StreamFault.CUT_BEFORE_OUTPUT:
            # Headers and the role arrive, then the connection drops.
            reply = fake_openai.sse_reply(
                fake_openai.chunk({"role": "assistant", "content": ""}), cut_after_parts=True
            )
        elif fault is StreamFault.CUT_AFTER_OUTPUT:
            reply = fake_openai.sse_reply(
                *fake_openai.text_events(PARTIAL_TEXT), cut_after_parts=True
            )
        else:
            # The stream finishes, but the call's JSON text never closed.
            reply = fake_openai.tool_call_stream(TOOL_NAME, '{"operation": "multiply", "a": 25')
        self._server.enqueue(reply)


# -------------------------------------------------------------- router drivers
class _TextOnlyProvider:
    """A route that can't use tools. Every contract request offers the
    calculator, so the router must never send one here."""

    @property
    def name(self) -> str:
        return "text-only"

    async def complete(self, request: ModelRequest) -> ModelResponse:
        raise AssertionError("a request with tools was routed to a route without tool support")


# ------------------------------------------------------------- Bedrock driver
class BedrockDriver(ProviderDriver):
    """The Bedrock adapter against a fake Converse API on 127.0.0.1."""

    id = "bedrock"
    failures = frozenset(Failure)
    malformations = frozenset(Malformation)

    _STATUS: ClassVar[dict[Failure, tuple[int, str]]] = {
        Failure.RATE_LIMITED: (429, "ThrottlingException"),
        Failure.SERVER_ERROR: (503, "ServiceUnavailableException"),
        Failure.UNAUTHORIZED: (403, "AccessDeniedException"),
        Failure.BAD_REQUEST: (400, "ValidationException"),
    }

    def __init__(self) -> None:
        self._server = ScriptedHttpServer()
        self._provider: BedrockProvider | None = None
        self._calls = 0

    def _build(self, base_url: str, timeout_seconds: float = 5) -> BedrockProvider:
        return BedrockProvider(
            api_key=SecretStr(fake_bedrock.FAKE_API_KEY),
            base_url=base_url,
            timeout_seconds=timeout_seconds,
        )

    def __enter__(self) -> Self:
        self._server.__enter__()
        self._provider = self._build(self._server.url)
        return self

    def __exit__(
        self,
        exc_type: type[BaseException] | None,
        exc: BaseException | None,
        tb: TracebackType | None,
    ) -> None:
        self._server.__exit__(exc_type, exc, tb)

    @property
    def provider(self) -> ModelProvider:
        assert self._provider is not None, "use the driver as a context manager"
        return self._provider

    def prime_text_answer(self) -> str:
        self._server.enqueue(fake_bedrock.text_reply("Hello from the fake Converse API."))
        return "Say hello."

    def prime_tool_call(self) -> str:
        self._calls += 1
        call_id = f"tooluse_test_{self._calls:04d}"
        self._server.enqueue(
            fake_bedrock.tool_call_reply(
                fake_bedrock.tool_use_block(TOOL_NAME, TOOL_ARGUMENTS, call_id)
            )
        )
        return OBJECTIVE

    def prime_answer_after_tool(self) -> None:
        self._server.enqueue(fake_bedrock.text_reply(FINAL_ANSWER))

    def tool_results_seen(self) -> list[str]:
        # Tool results travel as toolResult blocks inside a user message.
        return [
            text["text"]
            for message in self._server.last_request.json()["messages"]
            for block in message["content"]
            if "toolResult" in block
            for text in block["toolResult"]["content"]
        ]

    def prime_failure(self, failure: Failure) -> None:
        if failure is Failure.CONNECTION_REFUSED:
            self._provider = self._build(unused_local_url())
        elif failure is Failure.TIMEOUT:
            self._provider = self._build(self._server.url, timeout_seconds=0.3)
            self._server.enqueue(Reply(hang=True))
        else:
            status, error_type = self._STATUS[failure]
            self._server.enqueue(fake_bedrock.error_reply(status, error_type))

    def prime_malformed(self, malformation: Malformation) -> None:
        if malformation is Malformation.NOT_JSON:
            self._server.enqueue(Reply(body=b"<html>not json</html>"))
        elif malformation is Malformation.WRONG_SHAPE:
            self._server.enqueue(json_reply({"unexpected": ["shape"]}))
        else:
            self._server.enqueue(
                fake_bedrock.tool_call_reply(
                    fake_bedrock.tool_use_block(TOOL_NAME, [1, 2, 3], "tooluse_bad")
                )
            )


class RouterOverMockDriver(ScriptedMockDriver):
    """The router with a preferred text-only route and a tool-capable one.

    The scripting is inherited from the scripted mock: only the provider the
    tests talk to changes. Passing the contract here shows that capability
    routing picks the second route and that the router is itself a provider.
    """

    id = "router-mock"

    @property
    def provider(self) -> ModelProvider:
        return RoutingProvider(
            [
                Route("text-only", _TextOnlyProvider(), "text-model", supports_tools=False),
                Route("tools", super().provider, "mock-scripted-1"),
            ]
        )


class RouterOverOllamaDriver(OllamaDriver):
    """The router in front of the real Ollama adapter and the fake server, so
    every HTTP failure and malformed body is also checked *through* a router."""

    id = "router-ollama"

    @property
    def provider(self) -> ModelProvider:
        return RoutingProvider([Route("local", super().provider, "routed-model")])


class RouterOverAnthropicDriver(AnthropicDriver):
    """The router in front of the Anthropic adapter: a routes file may name it."""

    id = "router-anthropic"

    @property
    def provider(self) -> ModelProvider:
        return RoutingProvider([Route("hosted", super().provider, "routed-model")])


class RouterOverOpenAICompatDriver(OpenAICompatDriver):
    """The router in front of the OpenAI-compatible adapter: a route names an
    endpoint as its provider (ADR-0024, section 4.8)."""

    id = "router-openai-compat"

    @property
    def provider(self) -> ModelProvider:
        return RoutingProvider([Route("hosted", super().provider, "routed-model")])


# Every provider VANTHOR ships must be listed here.
DRIVERS: tuple[type[ProviderDriver], ...] = (
    ArithmeticMockDriver,
    ScriptedMockDriver,
    OllamaDriver,
    AnthropicDriver,
    OpenAICompatDriver,
    BedrockDriver,
    RouterOverMockDriver,
    RouterOverOllamaDriver,
    RouterOverAnthropicDriver,
    RouterOverOpenAICompatDriver,
)
