"""A simple, deterministic context budget (ADR-0016 section 11).

A resumed conversation can be longer than a model's context window, and every
model call re-sends, and pays for, whatever is in context. This module decides
which part of a long history is sent.

The unit is the **turn**: a user message and everything up to the next user
message. A tool call and its results are always inside one turn, so keeping or
dropping whole turns can never separate them, and what is kept always starts
with a user message. Providers require both.

The rule: the last turn is always kept, then earlier turns are added from the
newest backwards for as long as everything kept stays within the budget. The
first turn that doesn't fit ends the walk, so the model sees one unbroken
stretch of recent conversation, never a history with a hole in it.

What this deliberately doesn't do: count real tokens (that needs each
provider's tokenizer, so it counts characters, which are exact and the same
everywhere), summarize what it drops, or pick older turns by relevance.
Compaction and retrieval are later work and belong here when they come.
"""

from __future__ import annotations

import json
from collections.abc import Sequence

from pydantic import BaseModel, ConfigDict, Field

from vanthor.core.messages import Message, Role

DEFAULT_MAX_MESSAGES = 200
# Roughly 50,000 tokens of English text, at about four characters per token.
DEFAULT_MAX_CHARS = 200_000
# Roughly 2,000 tokens of retrieved project knowledge per request (ADR-0017).
DEFAULT_MAX_KNOWLEDGE_CHARS = 8_000


class ContextBudget(BaseModel):
    """How much conversation one model request may carry. None means no limit."""

    model_config = ConfigDict(frozen=True, extra="forbid")

    max_messages: int | None = Field(default=DEFAULT_MAX_MESSAGES, ge=1)
    max_chars: int | None = Field(default=DEFAULT_MAX_CHARS, ge=1)
    # The most retrieved reference text one request may carry (ADR-0017). It
    # is a cap inside ``max_chars``, not on top of it: what retrieval uses is
    # taken away from what history may use.
    max_knowledge_chars: int | None = Field(default=DEFAULT_MAX_KNOWLEDGE_CHARS, ge=0)

    def allows(self, *, messages: int, chars: int) -> bool:
        return (self.max_messages is None or messages <= self.max_messages) and (
            self.max_chars is None or chars <= self.max_chars
        )


def message_chars(message: Message) -> int:
    """The size of a message: its text, tool calls and tool results, in characters."""
    size = len(message.text or "")
    size += sum(len(call.name) + len(json.dumps(call.arguments)) for call in message.tool_calls)
    size += sum(len(result.content) for result in message.tool_results)
    return size


def split_turns(messages: Sequence[Message]) -> list[tuple[Message, ...]]:
    """Group messages into turns. Each user message starts a new one."""
    turns: list[list[Message]] = []
    for message in messages:
        if message.role is Role.USER or not turns:
            turns.append([])
        turns[-1].append(message)
    return [tuple(turn) for turn in turns]


def fit_to_budget(
    messages: Sequence[Message],
    budget: ContextBudget,
    *,
    reserved_messages: int = 0,
    reserved_chars: int = 0,
) -> tuple[Message, ...]:
    """The most recent whole turns of ``messages`` that fit ``budget``.

    The last turn is returned even when it is over the budget by itself: it
    is the work in progress, and the execution limits bound it.

    ``reserved_messages`` and ``reserved_chars`` are what the request already
    carries besides the conversation (retrieved reference data, ADR-0017).
    They count against the budget first, so older history gives way to them.
    """
    turns = split_turns(messages)
    if not turns:
        return ()
    kept = [turns[-1]]
    count = reserved_messages + len(turns[-1])
    chars = reserved_chars + sum(message_chars(message) for message in turns[-1])
    for turn in reversed(turns[:-1]):
        count += len(turn)
        chars += sum(message_chars(message) for message in turn)
        if not budget.allows(messages=count, chars=chars):
            break
        kept.append(turn)
    return tuple(message for turn in reversed(kept) for message in turn)
