"""The context budget (ADR-0016 section 11): whole turns, newest first."""

from __future__ import annotations

import pytest

from vanthor.context import ContextBudget, ContextBuilder, fit_to_budget
from vanthor.context.budget import message_chars, split_turns
from vanthor.core.messages import Message, Role, ToolCall, ToolResult

UNLIMITED = ContextBudget(max_messages=None, max_chars=None)


def tool_turn(n: int) -> list[Message]:
    """A four-message turn: question, tool call, tool result, answer."""
    call = ToolCall(id=f"c{n}", name="calculator", arguments={"a": n})
    result = ToolResult(tool_call_id=f"c{n}", tool_name="calculator", content=f'{{"result": {n}}}')
    return [
        Message.user(f"question {n}"),
        Message.assistant(tool_calls=(call,)),
        Message.tool((result,)),
        Message.assistant(f"answer {n}"),
    ]


def conversation(turns: int) -> list[Message]:
    return [message for n in range(1, turns + 1) for message in tool_turn(n)]


def assert_well_formed(messages: tuple[Message, ...]) -> None:
    """What every provider requires of a history."""
    assert messages[0].role is Role.USER
    open_calls: set[str] = set()
    for message in messages:
        for result in message.tool_results:
            assert result.tool_call_id in open_calls, "a tool result without its call"
            open_calls.discard(result.tool_call_id)
        open_calls |= {call.id for call in message.tool_calls}
    assert not open_calls, "a tool call without its result"


def test_defaults():
    budget = ContextBudget()
    assert (budget.max_messages, budget.max_chars) == (200, 200_000)
    with pytest.raises(ValueError):
        ContextBudget(max_messages=0)
    with pytest.raises(ValueError):
        ContextBudget(max_chars=0)


def test_message_size_counts_text_calls_and_results():
    question, call, result, answer = tool_turn(7)
    assert message_chars(question) == len("question 7")
    assert message_chars(call) == len("calculator") + len('{"a": 7}')
    assert message_chars(result) == len('{"result": 7}')
    assert message_chars(answer) == len("answer 7")


def test_turns_start_at_user_messages():
    turns = split_turns(conversation(3))
    assert [len(t) for t in turns] == [4, 4, 4]
    assert all(t[0].role is Role.USER for t in turns)
    assert split_turns([]) == []
    # Messages before the first user message form a turn of their own.
    orphan = Message.assistant("left over")
    assert [len(t) for t in split_turns([orphan, *tool_turn(1)])] == [1, 4]


def test_everything_fits_an_unlimited_budget():
    messages = conversation(50)
    assert fit_to_budget(messages, UNLIMITED) == tuple(messages)
    assert fit_to_budget([], UNLIMITED) == ()


def test_a_short_history_is_untouched_by_the_default_budget():
    messages = conversation(5)
    assert fit_to_budget(messages, ContextBudget()) == tuple(messages)


@pytest.mark.parametrize(
    ("max_messages", "kept_turns"),
    [(4, 1), (5, 1), (7, 1), (8, 2), (11, 2), (12, 3), (19, 4), (20, 5), (1000, 5)],
)
def test_the_message_limit_keeps_the_newest_whole_turns(max_messages, kept_turns):
    messages = conversation(5)
    kept = fit_to_budget(messages, ContextBudget(max_messages=max_messages, max_chars=None))
    # A suffix of the conversation, cut at a turn boundary.
    assert kept == tuple(messages[-4 * kept_turns :])
    assert_well_formed(kept)


def test_the_character_limit_keeps_the_newest_whole_turns():
    messages = conversation(5)
    turn_size = sum(message_chars(m) for m in tool_turn(1))
    for turns in range(1, 6):
        exactly = ContextBudget(max_messages=None, max_chars=turn_size * turns)
        assert fit_to_budget(messages, exactly) == tuple(messages[-4 * turns :])
        one_short = ContextBudget(max_messages=None, max_chars=turn_size * turns - 1)
        kept = fit_to_budget(messages, one_short)
        assert kept == tuple(messages[-4 * max(turns - 1, 1) :])
        assert_well_formed(kept)


def test_both_limits_apply_and_the_tighter_one_wins():
    messages = conversation(5)
    turn_size = sum(message_chars(m) for m in tool_turn(1))
    tight_chars = ContextBudget(max_messages=100, max_chars=turn_size * 2)
    tight_count = ContextBudget(max_messages=12, max_chars=turn_size * 100)
    assert len(fit_to_budget(messages, tight_chars)) == 8
    assert len(fit_to_budget(messages, tight_count)) == 12


def test_the_current_turn_is_sent_even_when_it_is_over_the_budget_alone():
    messages = conversation(3)
    tiny = ContextBudget(max_messages=1, max_chars=1)
    assert fit_to_budget(messages, tiny) == tuple(messages[-4:])


def test_a_turn_in_progress_keeps_its_tool_call_and_result_together():
    # The current turn has asked for a tool and has its result, with no answer yet.
    messages = [*conversation(2), *tool_turn(3)[:3]]
    kept = fit_to_budget(messages, ContextBudget(max_messages=7, max_chars=None))
    assert kept == tuple(messages[-7:])
    assert kept[0].text == "question 2" and kept[-1].role is Role.TOOL


def test_an_oversized_old_turn_ends_the_walk_instead_of_being_skipped():
    """No holes: a turn that doesn't fit hides everything older than it."""
    small_old = [Message.user("old and small"), Message.assistant("ok")]
    huge = [Message.user("x" * 10_000), Message.assistant("ok")]
    recent = [Message.user("recent"), Message.assistant("ok")]
    current = [Message.user("now")]
    messages = [*small_old, *huge, *recent, *current]
    kept = fit_to_budget(messages, ContextBudget(max_messages=None, max_chars=1_000))
    # small_old would fit by size, but sending it would leave a gap where `huge` was.
    assert kept == (*recent, *current)


def test_it_is_deterministic_and_does_not_change_its_input():
    messages = conversation(6)
    before = list(messages)
    budget = ContextBudget(max_messages=10, max_chars=None)
    assert fit_to_budget(messages, budget) == fit_to_budget(messages, budget)
    assert messages == before


def test_the_builder_applies_its_budget():
    messages = conversation(5)
    builder = ContextBuilder(budget=ContextBudget(max_messages=8, max_chars=None))
    request = builder.build(model="m", messages=messages, tools=[])
    assert request.messages == tuple(messages[-8:])
    # The system prompt is the builder's, whatever the history holds.
    assert request.system is not None and "untrusted data" in request.system


def test_the_builder_sends_a_single_turn_whole_by_default():
    messages = [Message.user("q"), *tool_turn(1)[1:3] * 150]  # one long run, 301 messages
    request = ContextBuilder().build(model="m", messages=messages, tools=[])
    assert len(request.messages) == 301
