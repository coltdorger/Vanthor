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
"""

from __future__ import annotations

from abc import ABC, abstractmethod
from enum import StrEnum
from types import TracebackType
from typing import ClassVar, Self

from tests.contract import fake_ollama
from tests.contract.fake_http import Reply, ScriptedHttpServer, json_reply, unused_local_url
from vanthor.core.errors import ProviderError
from vanthor.core.messages import ToolCall
from vanthor.gateway.mock import ArithmeticMockProvider, ScriptedMockProvider, final, tool_use
from vanthor.gateway.ollama import OllamaProvider
from vanthor.gateway.provider import ModelProvider, ModelRequest, ModelResponse
from vanthor.gateway.routing import Route, RoutingProvider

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


class ProviderDriver(ABC):
    """Scripts one provider's backend for the contract tests."""

    id: ClassVar[str]
    failures: ClassVar[frozenset[Failure]] = frozenset()
    malformations: ClassVar[frozenset[Malformation]] = frozenset()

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

    def __init__(self) -> None:
        self._provider: ScriptedMockProvider | None = None
        self._calls = 0

    def _script(self, step: ModelResponse | Exception) -> None:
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


# -------------------------------------------------------------- Ollama driver
class OllamaDriver(ProviderDriver):
    """The Ollama adapter against a fake Ollama server on 127.0.0.1."""

    id = "ollama"
    failures = frozenset(Failure)
    malformations = frozenset(Malformation)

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

    def prime_text_answer(self) -> str:
        self._server.enqueue(fake_ollama.text_reply("Hello from the fake Ollama server."))
        return "Say hello."

    def prime_tool_call(self) -> str:
        self._server.enqueue(
            fake_ollama.tool_call_reply({"name": TOOL_NAME, "arguments": TOOL_ARGUMENTS})
        )
        return OBJECTIVE

    def prime_answer_after_tool(self) -> None:
        self._server.enqueue(fake_ollama.text_reply(FINAL_ANSWER))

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


# -------------------------------------------------------------- router drivers
class _TextOnlyProvider:
    """A route that can't use tools. Every contract request offers the
    calculator, so the router must never send one here."""

    @property
    def name(self) -> str:
        return "text-only"

    async def complete(self, request: ModelRequest) -> ModelResponse:
        raise AssertionError("a request with tools was routed to a route without tool support")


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


# Every provider VANTHOR ships must be listed here.
DRIVERS: tuple[type[ProviderDriver], ...] = (
    ArithmeticMockDriver,
    ScriptedMockDriver,
    OllamaDriver,
    RouterOverMockDriver,
    RouterOverOllamaDriver,
)
