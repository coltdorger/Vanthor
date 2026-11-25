"""Provider-independent conversation primitives.

These types are the *lingua franca* of VANTHOR. The runtime, the context
engine, the tool layer and every model provider adapter speak in these types.
Provider adapters translate to and from them; nothing outside an adapter may
depend on a provider SDK's own message or response structures (ADR-0004).

All models are immutable (``frozen=True``) so a message recorded in an
execution's history can never be mutated after the fact, which keeps execution
histories trustworthy for auditing and replay.
"""

from __future__ import annotations

from enum import StrEnum
from typing import Any

from pydantic import BaseModel, ConfigDict, Field, model_validator


class Role(StrEnum):
    """Who produced a message."""

    SYSTEM = "system"
    USER = "user"
    ASSISTANT = "assistant"
    TOOL = "tool"


class _Frozen(BaseModel):
    model_config = ConfigDict(frozen=True, extra="forbid")


# No real call, and no real execution, comes anywhere near this many tokens.
# Token counts are numbers a provider's server sends, so they are untrusted,
# and Python integers have no upper limit: without a bound a hostile count
# flows into the budgets and the cost arithmetic as a 70-digit number.
MAX_TOKEN_COUNT = 10**15


class ToolCall(_Frozen):
    """A model's request to invoke a tool.

    ``arguments`` is whatever the model produced. It is *untrusted* until the
    tool layer validates it against the tool's schema.
    """

    id: str = Field(min_length=1, max_length=128)
    name: str = Field(min_length=1, max_length=128)
    arguments: dict[str, Any] = Field(default_factory=dict)


class ToolResult(_Frozen):
    """The outcome of a tool call, returned to the model.

    ``content`` is a JSON string. ``is_error`` tells the model that the call was
    rejected or failed, so it can recover instead of hallucinating a result.
    """

    tool_call_id: str = Field(min_length=1, max_length=128)
    tool_name: str
    content: str
    is_error: bool = False


class Usage(_Frozen):
    """Token accounting for a single model invocation."""

    input_tokens: int = Field(default=0, ge=0, le=MAX_TOKEN_COUNT)
    output_tokens: int = Field(default=0, ge=0, le=MAX_TOKEN_COUNT)

    @property
    def total_tokens(self) -> int:
        return self.input_tokens + self.output_tokens

    def __add__(self, other: Usage) -> Usage:
        return Usage(
            input_tokens=self.input_tokens + other.input_tokens,
            output_tokens=self.output_tokens + other.output_tokens,
        )


class Message(_Frozen):
    """One entry in a conversation.

    Shape rules (enforced):

    * ``tool_calls`` may only appear on assistant messages.
    * ``tool_results`` may only appear on tool messages, and a tool message
      must carry at least one result.
    """

    role: Role
    text: str | None = None
    tool_calls: tuple[ToolCall, ...] = ()
    tool_results: tuple[ToolResult, ...] = ()

    @model_validator(mode="after")
    def _check_shape(self) -> Message:
        if self.tool_calls and self.role is not Role.ASSISTANT:
            raise ValueError("only assistant messages may contain tool calls")
        if self.tool_results and self.role is not Role.TOOL:
            raise ValueError("only tool messages may contain tool results")
        if self.role is Role.TOOL and not self.tool_results:
            raise ValueError("tool messages must contain at least one tool result")
        if self.role in (Role.SYSTEM, Role.USER) and not self.text:
            raise ValueError(f"{self.role.value} messages must contain text")
        return self

    # Convenience constructors keep call sites readable.
    @classmethod
    def system(cls, text: str) -> Message:
        return cls(role=Role.SYSTEM, text=text)

    @classmethod
    def user(cls, text: str) -> Message:
        return cls(role=Role.USER, text=text)

    @classmethod
    def assistant(cls, text: str | None = None, tool_calls: tuple[ToolCall, ...] = ()) -> Message:
        return cls(role=Role.ASSISTANT, text=text, tool_calls=tool_calls)

    @classmethod
    def tool(cls, results: tuple[ToolResult, ...]) -> Message:
        return cls(role=Role.TOOL, tool_results=results)
