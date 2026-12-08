"""The provider-independent model interface (ADR-0004).

A *provider* turns a :class:`ModelRequest` into a :class:`ModelResponse`.
Anthropic, OpenAI, Ollama and the deterministic mock all implement the same
:class:`ModelProvider` protocol, so the runtime never knows which one it is
talking to.
"""

from __future__ import annotations

from enum import StrEnum
from typing import Any, Protocol, runtime_checkable

from pydantic import BaseModel, ConfigDict, Field, model_validator

from vanthor.core.messages import Message, Role, Usage

# The longest route label a response may carry: a chain's name (26), a slash
# and a route's name (64) fit with room to spare.
MAX_ROUTE_LABEL_CHARS = 96


class ToolSpec(BaseModel):
    """What a model is told about a tool: name, purpose and JSON Schema."""

    model_config = ConfigDict(frozen=True, extra="forbid")

    name: str
    description: str
    input_schema: dict[str, Any]


class StopReason(StrEnum):
    END_TURN = "end_turn"  # the model has produced its final answer
    TOOL_USE = "tool_use"  # the model wants one or more tools executed
    MAX_TOKENS = "max_tokens"  # the model ran out of output budget


class ModelRequest(BaseModel):
    model_config = ConfigDict(frozen=True, extra="forbid")

    model: str
    system: str | None = None
    messages: tuple[Message, ...]
    tools: tuple[ToolSpec, ...] = ()
    max_output_tokens: int = Field(default=1024, gt=0)
    # Which try of this model invocation this is: 1 first, then 2, 3, ... as
    # the runtime retries after a retryable ProviderError. Adapters ignore it.
    # RoutingProvider uses it to pick the fallback route, which is what keeps
    # the runtime's retry budget the only one (ADR-0012).
    attempt: int = Field(default=1, ge=1)


class ModelResponse(BaseModel):
    """A normalized model response.

    The validator enforces the minimum structural contract. Anything a real
    adapter cannot map into this shape must become an
    :class:`~vanthor.core.errors.InvalidModelResponse` inside the adapter.
    """

    model_config = ConfigDict(frozen=True, extra="forbid")

    message: Message
    stop_reason: StopReason
    usage: Usage = Usage()
    model: str = "unknown"
    # The provider that produced this response, when that is not simply the
    # provider the caller invoked. RoutingProvider sets it. Adapters leave it
    # None and the runtime falls back to the name of the provider it called.
    provider: str | None = None
    # Which route of a named chain answered, as ``CHAIN/ROUTE`` (``chat/fast``).
    # Only a chain's RoutingProvider sets it (ADR-0024, section 13.4). None for
    # a provider that was called directly and for the unnamed router. It is a
    # label for the usage ledger: nothing decides anything by it.
    route: str | None = Field(default=None, max_length=MAX_ROUTE_LABEL_CHARS)

    @model_validator(mode="after")
    def _check(self) -> ModelResponse:
        if self.message.role is not Role.ASSISTANT:
            raise ValueError("model responses must be assistant messages")
        return self


@runtime_checkable
class ModelProvider(Protocol):
    """Anything that can complete a :class:`ModelRequest`."""

    @property
    def name(self) -> str: ...

    async def complete(self, request: ModelRequest) -> ModelResponse:
        """Return the model's next message.

        Implementations raise :class:`~vanthor.core.errors.ProviderError` for
        provider failures, with ``retryable=True`` for transient ones.
        """
        ...
