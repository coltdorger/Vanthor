"""The turn service (ADR-0032): what a turn asks, what it is permitted, and
what is said of how it ended."""

from __future__ import annotations

import asyncio
import dataclasses
import inspect
import time
from decimal import Decimal
from typing import Any

import pytest
from pydantic import BaseModel

import vanthor.application.turn as service
from vanthor.agents.assistant import remember_tool
from vanthor.application.turn import (
    ConversationContext,
    Keep,
    ObjectiveContext,
    Source,
    TaskContext,
    Turn,
    TurnParts,
    TurnResult,
    run_turn,
    run_turn_sync,
)
from vanthor.context.assistant import ChatLayers, MemoryItem
from vanthor.context.budget import ContextBudget
from vanthor.context.builder import DEFAULT_SYSTEM_PROMPT
from vanthor.core.messages import ToolCall
from vanthor.gateway.accounting import PriceTable
from vanthor.gateway.mock import ScriptedMockProvider, final, tool_use
from vanthor.memory.assistant import caps_for
from vanthor.memory.delegated import DelegatedResult
from vanthor.memory.sqlite import SQLiteSessionStore
from vanthor.memory.store import NO_REVISION, Scope
from vanthor.observability.events import EventBus, EventType, MemorySink
from vanthor.runtime.agent import AgentRuntime
from vanthor.runtime.execution import CancellationToken, ExecutionLimits, ToolRun
from vanthor.runtime.state import ExecutionState
from vanthor.security.policy import AllowlistPolicy, ApprovalRequest, ApprovalResponse
from vanthor.tools.base import RiskLevel, Tool
from vanthor.tools.builtin import builtin_registry


class Nothing(BaseModel):
    """No arguments."""


SCOPE = Scope(user_id="colt", workspace_id="home")


def call(name: str, arguments: dict[str, Any]) -> Any:
    return tool_use(ToolCall(id="call_1", name=name, arguments=arguments))


SUM = call("calculator", {"operation": "add", "a": 2, "b": 2})


class Person:
    def __init__(self, answer: bool = True) -> None:
        self.answer = answer
        self.asked: list[str] = []

    async def request(self, request: ApprovalRequest) -> ApprovalResponse:
        self.asked.append(request.tool_name)
        return ApprovalResponse(approved=self.answer, method="interactive")


class NothingFound:
    """Knowledge that writes down that it was asked."""

    def __init__(self) -> None:
        self.asked = 0

    def retrieve(self, *_args: Any, **_options: Any) -> Any:
        self.asked += 1
        raise AssertionError("knowledge was asked")


def turn(**changes: Any) -> Turn:
    values: dict[str, Any] = {
        "scope": SCOPE,
        "text": "What is 2+2?",
        "agent_id": "default",
        "session_id": "talk",
        "session_revision": None,
        "keep": Keep.NOTHING,
        "tools": True,
        "denied_tools": frozenset(),
        "agent_tools": None,
        "unknown_outcomes": {},
        "memory": True,
        "stream": False,
        "limits": ExecutionLimits(),
        "context": ObjectiveContext(budget=ContextBudget(), max_output_tokens=500),
        "cancel": CancellationToken(),
    }
    return Turn(**{**values, **changes})


def parts(*steps: Any, **changes: Any) -> TurnParts:
    values: dict[str, Any] = {
        "provider": ScriptedMockProvider(list(steps) or [final("4")]),
        "model": "mock-scripted-1",
        "prices": PriceTable(),
        "registry": builtin_registry(),
        "own_tools": (),
        "policy": AllowlistPolicy(["calculator"]),
        "person": True,
        "approver": Person(),
        "audit": None,
        "audit_key": None,
        "sessions": None,
        "in_memory_sessions": None,
        "knowledge": None,
        "spending": None,
        "stop_check": None,
        "secrets": None,
        "clean": None,
        "effects": None,
        "events": EventBus(),
    }
    return TurnParts(**{**values, **changes})


def conversation(**layers: Any) -> ConversationContext:
    return ConversationContext(
        layers=ChatLayers(**layers),
        caps=caps_for(32_000),
        max_messages=None,
        max_output_tokens=500,
    )


def tool(name: str, handler: Any, *, risk: RiskLevel = RiskLevel.EXTERNAL, **more: Any) -> Tool:
    return Tool(
        name=name,
        description="A tool of a test.",
        args_model=Nothing,
        handler=handler,
        risk=risk,
        **more,
    )


def offered(given: TurnParts) -> list[list[str]]:
    """The tools each request to the model named."""
    assert isinstance(given.provider, ScriptedMockProvider)
    return [[spec.name for spec in request.tools] for request in given.provider.requests]


# ------------------------------------------------------- nothing is left out in silence
@pytest.mark.parametrize(
    "kind", [Turn, TurnParts, ObjectiveContext, ConversationContext, TaskContext]
)
def test_no_field_has_a_default(kind):
    quiet = [
        field.name
        for field in dataclasses.fields(kind)
        if field.default is not dataclasses.MISSING
        or field.default_factory is not dataclasses.MISSING
    ]
    assert quiet == []


def test_the_runtime_is_told_everything_it_can_be_told(monkeypatch):
    """A new argument of the runtime with a harmless default is one the
    service would leave out without a sign. This is the sign."""
    told: dict[str, Any] = {}

    class Told(AgentRuntime):
        def __init__(self, **given: Any) -> None:
            told.update(given)
            super().__init__(**given)

    monkeypatch.setattr(service, "AgentRuntime", Told)
    run_turn_sync(turn(), parts())
    accepts = set(inspect.signature(AgentRuntime.__init__).parameters) - {"self"}
    assert set(told) == accepts


def test_a_run_is_told_everything_it_can_be_told(monkeypatch):
    """The same for what is said of one run."""
    told: dict[str, Any] = {}
    run = AgentRuntime.run

    async def watched(self: AgentRuntime, objective: str, **given: Any) -> Any:
        told.update(given)
        return await run(self, objective, **given)

    monkeypatch.setattr(AgentRuntime, "run", watched)
    run_turn_sync(turn(), parts())
    accepts = set(inspect.signature(run).parameters) - {"self", "objective"}
    # These two can only repeat what the runtime was built with.
    assert set(told) == accepts - {"tools", "limits"}


def test_each_part_is_handed_on_and_not_another(monkeypatch):
    """The runs below use a few of the parts. This is all of them, as the
    same object: ``secrets`` or ``effects`` lost here would show in no turn
    of the command line, which has no plugin's secret in its recordings."""
    names = [field.name for field in dataclasses.fields(TurnParts)]
    own = {"registry", "own_tools", "policy", "person", "sessions", "in_memory_sessions"}
    marked = {name: object() for name in names if name not in own}
    monkeypatch.setattr(service, "AgentRuntime", lambda **given: given)
    given = parts(**marked)
    told: Any = service._runtime(turn(), given, ChatLayers())
    assert told["policy"].workspace is given.policy
    renamed = {"clean": "clean_context"}
    for name, part in marked.items():
        assert told[renamed.get(name, name)] is part, name


# ------------------------------------------------------------------- one turn
def test_a_turn_answers_and_says_what_ran():
    given = parts(SUM, final("The result is 4."))
    result = run_turn_sync(turn(), given)
    assert result.succeeded and result.answer == "The result is 4."
    (ran,) = result.effects
    assert (ran.tool, ran.changes_something, ran.answered, ran.ok, ran.code) == (
        "calculator",
        False,
        True,
        True,
        "",
    )
    assert result.execution.usage.total_tokens > 0
    assert (result.execution.user_id, result.execution.workspace_id) == ("colt", "home")
    assert result.kept is Keep.NOTHING and result.sources == ()


def test_a_turn_can_be_awaited_where_a_loop_is_running():
    async def interface() -> TurnResult:
        return await run_turn(turn(), parts())

    assert asyncio.run(interface()).answer == "4"


def test_a_cancelled_turn_asks_nothing():
    token = CancellationToken()
    token.cancel("changed their mind")
    given = parts()
    result = run_turn_sync(turn(cancel=token), given)
    assert result.execution.state is ExecutionState.CANCELLED
    assert offered(given) == [] and result.kept is Keep.NOTHING


# ------------------------------------------------------- what is switched off is off
def test_tools_off_offers_none_whatever_the_parts_hold():
    own = tool("hand_off", lambda *_: "done")
    given = parts(SUM, final("I can't."), own_tools=(own,))
    result = run_turn_sync(turn(tools=False), given)
    assert offered(given) == [[], []]
    assert result.effects == ()


def test_a_denied_tool_is_not_offered_and_not_run_when_asked_for_anyway():
    given = parts(SUM, final("I can't."))
    result = run_turn_sync(turn(denied_tools=frozenset({"calculator"})), given)
    assert "calculator" not in offered(given)[0]
    assert result.effects == () and result.succeeded


def test_the_policy_is_told_what_is_denied_too(monkeypatch):
    """Two controls: a registry that was opened too wide is not enough."""
    monkeypatch.setattr(service, "_tools", lambda _turn, held, _policy: held.registry)
    given = parts(SUM, final("I can't."))
    result = run_turn_sync(turn(denied_tools=frozenset({"calculator"})), given)
    assert "calculator" in offered(given)[0]
    assert result.effects == ()


def test_an_own_tool_can_be_denied():
    own = tool("hand_off", lambda *_: "done")
    given = parts(own_tools=(own,))
    run_turn_sync(turn(denied_tools=frozenset({"hand_off"})), given)
    assert "hand_off" not in offered(given)[0]


def test_an_own_tool_asks_a_person_though_the_policy_allows_it():
    person, ran = Person(answer=False), []
    own = tool("hand_off", lambda *_: ran.append(1) or "done")
    given = parts(
        call("hand_off", {}),
        final("Not done."),
        own_tools=(own,),
        policy=AllowlistPolicy(["hand_off"]),
        approver=person,
    )
    result = run_turn_sync(turn(), given)
    assert person.asked == ["hand_off"]
    assert ran == [] and result.effects == ()


@pytest.mark.parametrize("person", [True, False])
def test_a_yes_counts_only_where_the_interface_says_a_person_is(person):
    """The approver says "interactive" either way (ADR-0033, section 4)."""
    policy = AllowlistPolicy(["calculator"], approval_required=["calculator"])
    approver = Person()
    result = run_turn_sync(
        turn(), parts(SUM, final("done"), policy=policy, approver=approver, person=person)
    )
    assert approver.asked == ["calculator"]
    assert [ran.tool for ran in result.effects] == (["calculator"] if person else [])


def test_memory_off_sends_nothing_remembered_and_remembers_nothing():
    stored: list[str] = []
    remember = remember_tool(lambda text: stored.append(text) or "fct_1", clean=lambda text: text)
    knowledge = NothingFound()
    given = parts(
        call("remember", {"text": "the door is blue"}),
        final("Noted?"),
        own_tools=(remember,),
        knowledge=knowledge,
    )
    context = conversation(pinned=(MemoryItem("pinned", "fct_9", "a note", "SECRET PLAN"),))
    result = run_turn_sync(turn(memory=False, context=context), given)
    assert isinstance(given.provider, ScriptedMockProvider)
    assert "SECRET PLAN" not in repr(given.provider.requests)
    assert "remember" not in offered(given)[0]
    assert knowledge.asked == 0 and stored == [] and result.sources == ()


# ------------------------------------------------------------------ a queued task
def task(**changes: Any) -> Turn:
    context = {"instructions": "", "delegated": (), **changes.pop("context", {})}
    return turn(
        context=TaskContext(budget=ContextBudget(), max_output_tokens=500, **context),
        agent_id="helper",
        session_id=None,
        **{"agent_tools": frozenset({"calculator"}), **changes},
    )


@pytest.mark.parametrize("shown", [False, True])
def test_a_task_has_the_tools_of_its_agent_and_no_other(shown, monkeypatch):
    """Two controls, as for a tool that is denied: not shown, and refused."""
    if shown:
        monkeypatch.setattr(service, "_tools", lambda _turn, held, _policy: held.registry)
    given = parts(SUM, final("I can't."))
    result = run_turn_sync(task(agent_tools=frozenset({"knowledge_search"})), given)
    assert ("calculator" in offered(given)[0]) is shown
    assert result.effects == () and result.execution.agent_id == "helper"


def test_an_agent_does_not_grant_what_the_workspace_denies():
    given = parts(SUM, final("I can't."), policy=AllowlistPolicy([]))
    assert run_turn_sync(task(), given).effects == ()


def test_standing_instructions_come_after_the_rules_and_do_not_replace_them():
    given = parts()
    run_turn_sync(task(context={"instructions": "Answer in French."}), given)
    assert isinstance(given.provider, ScriptedMockProvider)
    system = given.provider.requests[0].system or ""
    assert system.startswith(DEFAULT_SYSTEM_PROMPT) and system.endswith("Answer in French.")


def test_a_task_is_cut_to_the_request_it_was_given():
    budget = ContextBudget(max_messages=7)
    asked = turn(
        context=TaskContext(budget=budget, max_output_tokens=321, instructions="", delegated=())
    )
    given = parts()
    assert service._context(asked, ChatLayers(), builtin_registry())._budget is budget
    run_turn_sync(asked, given)
    assert isinstance(given.provider, ScriptedMockProvider)
    assert given.provider.requests[0].max_output_tokens == 321


def test_a_delegated_answer_is_shown_as_data_and_is_a_source():
    answered = DelegatedResult(
        task_id="tsk_1", agent_id="researcher", parent_run=1, status="completed", result="BLUE"
    )
    given = parts()
    result = run_turn_sync(task(context={"delegated": (answered,)}), given)
    assert isinstance(given.provider, ScriptedMockProvider)
    (request,) = given.provider.requests
    assert "BLUE" in repr(request.messages) and "BLUE" not in (request.system or "")
    assert result.sources == (Source("report", "tsk_1", "researcher"),)


@pytest.mark.parametrize("person", [True, False])
def test_a_tool_whose_last_call_has_no_known_outcome_needs_a_person(person):
    """Allowed by the workspace and approved beforehand: neither is a yes to
    doing it a second time (ADR-0031)."""
    ran: list[int] = []
    registry = builtin_registry()
    registry.register(tool("send", lambda *_: ran.append(1) or "sent"))
    approver = Person()
    given = parts(
        call("send", {}),
        final("Perhaps."),
        registry=registry,
        policy=AllowlistPolicy(["send"]),
        approver=approver,
        person=person,
    )
    asked = task(agent_tools=frozenset({"send"}), unknown_outcomes={"send": "a call of send"})
    run_turn_sync(asked, given)
    assert approver.asked == ["send"] and ran == ([1] if person else [])


# ------------------------------------------------------------- sources and effects
def test_the_sources_are_what_the_model_was_shown():
    context = conversation(
        pinned=(MemoryItem("pinned", "fct_9", "a note", "the door is blue"),),
        reports=(
            DelegatedResult(
                task_id="tsk_1",
                agent_id="researcher",
                parent_run=1,
                status="completed",
                result="ok",
            ),
        ),
    )
    given = parts()
    result = run_turn_sync(turn(context=context), given)
    assert isinstance(given.provider, ScriptedMockProvider)
    assert "the door is blue" in repr(given.provider.requests[0])
    assert result.sources == (
        Source("pinned", "fct_9", "a note"),
        Source("report", "tsk_1", "researcher"),
    )


@pytest.mark.parametrize(
    ("handler", "code"),
    [
        (lambda *_: time.sleep(0.4), "tool_timeout"),
        (lambda *_: 1 / 0, "tool_crashed"),
    ],
)
def test_a_tool_without_an_answer_is_said_to_be_unknown(handler, code):
    own = tool("send", handler, timeout_seconds=0.05)
    given = parts(call("send", {}), final("Perhaps."), own_tools=(own,))
    (ran,) = run_turn_sync(turn(), given).effects
    assert (ran.tool, ran.changes_something, ran.answered, ran.ok) == ("send", True, False, False)
    assert ran.code == code


def test_a_turn_stopped_inside_a_tool_leaves_it_unknown():
    token = CancellationToken()

    async def send(*_: Any) -> str:
        token.interrupt()
        await asyncio.sleep(5)
        return "sent"

    given = parts(call("send", {}), own_tools=(tool("send", send),))
    result = run_turn_sync(turn(cancel=token), given)
    assert result.execution.state is ExecutionState.CANCELLED
    (ran,) = result.effects
    assert ran == ToolRun(call_id=ran.call_id, tool="send", changes_something=True)
    assert not ran.answered


# ---------------------------------------------------------------- what is kept
def test_a_turn_goes_to_the_store_it_asks_for_and_no_other(tmp_path):
    durable = SQLiteSessionStore(tmp_path / "durable.db")
    passing = SQLiteSessionStore(tmp_path / "passing.db")
    both = {"sessions": durable, "in_memory_sessions": passing}
    cases = [(Keep.STORED, 2, 0), (Keep.IN_MEMORY, 2, 2), (Keep.NOTHING, 2, 2)]
    for keep, in_durable, in_passing in cases:
        result = run_turn_sync(turn(keep=keep), parts(**both))
        assert result.kept is keep
        assert len(durable.load_messages(SCOPE, "talk")) == in_durable
        assert len(passing.load_messages(SCOPE, "talk")) == in_passing


@pytest.mark.parametrize("keep", [Keep.STORED, Keep.IN_MEMORY])
def test_a_turn_to_be_kept_with_nowhere_to_keep_it_is_not_run(keep, tmp_path):
    store = SQLiteSessionStore(tmp_path / "v.db")
    other = "in_memory_sessions" if keep is Keep.STORED else "sessions"
    given = parts(**{other: store})
    with pytest.raises(ValueError, match="no store for that"):
        run_turn_sync(turn(keep=keep), given)
    assert offered(given) == []


# --------------------------------------------------------- the session last seen
def test_a_session_that_changed_since_is_not_answered(tmp_path):
    store = SQLiteSessionStore(tmp_path / "v.db")
    stored = turn(keep=Keep.STORED)
    run_turn_sync(stored, parts(sessions=store))
    seen = store.load_session(SCOPE, "talk").revision
    run_turn_sync(stored, parts(sessions=store))  # somebody else, meanwhile

    sink = MemorySink()
    given = parts(sessions=store, events=EventBus([sink]))
    result = run_turn_sync(turn(keep=Keep.STORED, session_revision=seen), given)
    assert result.execution.state is ExecutionState.FAILED
    assert result.execution.error_code == "session_conflict"
    assert offered(given) == [] and result.kept is Keep.NOTHING
    assert EventType.SESSION_LOADED not in [event.type for event in sink.events]
    assert len(store.load_messages(SCOPE, "talk")) == 4

    now = store.load_session(SCOPE, "talk").revision
    again = parts(sessions=store)
    result = run_turn_sync(turn(keep=Keep.STORED, session_revision=now), again)
    assert result.succeeded and result.kept is Keep.STORED


def test_a_session_nobody_had_seen_is_named_by_no_revision(tmp_path):
    store = SQLiteSessionStore(tmp_path / "v.db")
    new = turn(keep=Keep.STORED, session_revision=NO_REVISION)
    assert run_turn_sync(new, parts(sessions=store)).succeeded
    # The second one believes it is the first.
    result = run_turn_sync(new, parts(sessions=store))
    assert result.execution.error_code == "session_conflict"


def test_a_revision_with_no_store_to_compare_it_with_is_refused():
    given = parts()
    with pytest.raises(ValueError, match="session revision"):
        run_turn_sync(turn(session_revision="abc"), given)
    assert offered(given) == []


# ------------------------------------------------------------------- the parts
def test_the_parts_reach_the_run(tmp_path):
    """One turn, with the parts whose loss would be quiet."""
    stopped: list[int] = []

    def stop_check() -> str | None:
        stopped.append(1)
        return None

    given = parts(
        SUM,
        final("4"),
        stop_check=stop_check,
        clean=lambda text: text.replace("sk-123", "[removed]"),
        sessions=SQLiteSessionStore(tmp_path / "v.db"),
        prices=PriceTable(),
    )
    refused = run_turn_sync(turn(text="use sk-123"), given)
    assert refused.execution.error_code == "credential_in_prompt"
    assert offered(given) == []
    assert run_turn_sync(turn(), given).succeeded and stopped
    limited = turn(limits=ExecutionLimits(max_cost=Decimal("0.01")))
    assert run_turn_sync(limited, parts()).execution.error_code == "cost_unknown"
