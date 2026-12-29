"""The one policy of a run (ADR-0033): four parties, the strictest wins."""

from __future__ import annotations

import dataclasses
import itertools
from pathlib import Path

import pytest
from pydantic import BaseModel

from tests.conftest import run
from vanthor.security.execution import ExecutionPolicy
from vanthor.security.policy import (
    NON_INTERACTIVE,
    PREAPPROVED,
    ApprovalRequest,
    ApprovalResponse,
    Decision,
    PolicyDecision,
    PolicyRequest,
)
from vanthor.tools.base import Tool
from vanthor.tools.registry import ToolRegistry

# How strict an answer is. A party may move a call up this list, never down.
STRICTNESS = {Decision.ALLOW: 0, Decision.REQUIRE_APPROVAL: 1, Decision.DENY: 2}


class _NoArgs(BaseModel):
    pass


def tool(name: str = "probe", plugin: str | None = None) -> Tool:
    return Tool(
        name=name,
        description="d",
        args_model=_NoArgs,
        handler=lambda args, ctx: None,
        plugin=plugin,
    )


class Workspace:
    """A workspace that gives one answer, and counts how often it is asked."""

    def __init__(self, decision: Decision) -> None:
        self.answer = PolicyDecision(decision, "the workspace said so", frozenset({"network"}))
        self.asked = 0

    def evaluate(self, request: PolicyRequest) -> PolicyDecision:
        self.asked += 1
        return self.answer


# A run in which nobody but the workspace has anything to say.
SILENT = {
    "user_id": "u",
    "workspace_id": "w",
    "agent_tools": None,
    "tools": True,
    "denied_tools": frozenset(),
    "own_tools": frozenset(),
    "person": True,
}


def policy(workspace: Decision | Workspace = Decision.ALLOW, **said: object) -> ExecutionPolicy:
    inner = workspace if isinstance(workspace, Workspace) else Workspace(workspace)
    return ExecutionPolicy(workspace=inner, **(SILENT | said))  # type: ignore[arg-type]


def ask(p: ExecutionPolicy, t: Tool, user: str = "u", workspace: str = "w") -> PolicyDecision:
    return p.evaluate(
        PolicyRequest(
            tool=t, arguments=_NoArgs(), user_id=user, workspace_id=workspace, agent_id="a"
        )
    )


# ------------------------------------------------------- every combination
def test_every_combination_of_what_the_parties_say():
    """The whole table: what the workspace answers, whether the agent has
    the tool, whether the run has tools and this one, whether the tool is
    the interface's own, whose it is, for whom, and whether a person is
    there. Expected answers are written out here and not computed by it."""
    seen: set[Decision] = set()
    for stored, agent, tools, denied, own, plugin, scope, person in itertools.product(
        Decision,
        (None, frozenset(), frozenset({"other"}), frozenset({"probe", "other"})),
        (True, False),
        (frozenset(), frozenset({"other"}), frozenset({"probe"})),
        (frozenset(), frozenset({"probe"})),
        (None, "notes"),
        (("u", "w"), ("x", "w"), ("u", "x")),
        (True, False),
    ):
        inner = Workspace(stored)
        asked = policy(
            inner,
            agent_tools=agent,
            tools=tools,
            denied_tools=denied,
            own_tools=own,
            person=person,
        )
        case = (stored, agent, tools, denied, own, plugin, scope, person)
        t = tool(plugin=plugin)
        has_it = tools and "probe" not in denied and (agent is None or "probe" in agent)
        in_scope = scope == ("u", "w")
        is_own = bool(own) and plugin is None

        decision = ask(asked, t, *scope)
        seen.add(decision.decision)
        if not in_scope or not has_it:
            assert decision.decision is Decision.DENY, case
        elif is_own:
            assert decision.decision is Decision.REQUIRE_APPROVAL, case
        else:
            # Exactly what the workspace said, with its reason and what it
            # lets the tool reach. Nothing is added on the way.
            assert decision is inner.answer, case
        # Only the workspace says yes, and nobody widens what it said: the
        # interface's own tools have no stored rule, and are never "allow".
        if decision.decision is Decision.ALLOW:
            assert stored is Decision.ALLOW and inner.asked == 1, case
        if not is_own:
            assert STRICTNESS[decision.decision] >= STRICTNESS[stored], case
        if decision is not inner.answer:
            assert decision.capabilities == frozenset() and decision.reason, case
        # Shown is a second control, and agrees with the first: what is not
        # shown is denied, and what the workspace refuses is still shown.
        assert asked.offers(t) is has_it, case
        if not asked.offers(t):
            assert decision.decision is Decision.DENY, case
    assert seen == set(Decision)


def test_one_party_more_never_makes_an_answer_milder():
    """Take any run, and let one party take away one thing more: no tool is
    answered more mildly, and none is shown that was not."""
    names = ("probe", "other", "remember")
    stricter = (
        {"tools": False},
        {"denied_tools": frozenset({"probe"})},
        {"agent_tools": frozenset({"other", "remember"})},
        {"agent_tools": frozenset()},
    )
    base = {"own_tools": frozenset({"remember"})}
    for stored in Decision:
        for count in range(len(stricter)):
            for chosen in itertools.combinations(stricter, count):
                before: dict[str, object] = dict(base)
                for change in chosen:
                    before |= change
                for change in stricter:
                    if set(change) & set(before):
                        continue
                    for name in names:
                        was = policy(stored, **before)
                        now = policy(stored, **(before | change))
                        old, new = ask(was, tool(name)), ask(now, tool(name))
                        assert STRICTNESS[new.decision] >= STRICTNESS[old.decision]
                        assert was.offers(tool(name)) or not now.offers(tool(name))


@pytest.mark.parametrize(
    ("said", "reason"),
    [
        ({"tools": False}, "this run has no tools"),
        ({"denied_tools": frozenset({"probe"})}, "tool 'probe' is denied for this run"),
        ({"agent_tools": frozenset()}, "tool 'probe' is not one of this agent's tools"),
    ],
)
def test_who_took_a_tool_away_is_said_and_the_workspace_is_not_asked(said, reason):
    inner = Workspace(Decision.ALLOW)
    assert ask(policy(inner, **said), tool()).reason == reason
    assert inner.asked == 0


# ---------------------------------------------------------------- what is shown
def test_offered_leaves_out_what_was_taken_away_and_keeps_the_rest_as_it_is():
    everything = [tool("a"), tool("b"), tool("c", plugin="notes"), tool("d")]
    registry = ToolRegistry(everything)
    shown = policy(
        Decision.DENY, denied_tools=frozenset({"b"}), agent_tools=frozenset({"a", "b", "c"})
    ).offered(registry)
    # Refused by the workspace, every one of them, and shown all the same.
    assert shown.names() == ["a", "c"]
    assert shown.get("a") is everything[0] and shown.get("c") is everything[2]
    assert registry.names() == ["a", "b", "c", "d"]  # a copy: the original keeps its tools
    assert policy(tools=False).offered(registry).names() == []


# ---------------------------------------------------------------- who says yes
class Answers:
    def __init__(self, answer: object) -> None:
        self.answer = answer
        self.asked: list[ApprovalRequest] = []

    async def request(self, request: ApprovalRequest) -> object:
        self.asked.append(request)
        return self.answer


REQUEST = ApprovalRequest("exe", "call", "probe", {}, "needs approval")


def test_with_a_person_there_the_approver_is_used_as_it_is():
    approver = Answers(True)
    assert policy(person=True).approver(approver) is approver  # type: ignore[arg-type,comparison-overlap]


@pytest.mark.parametrize(
    "answer",
    [
        ApprovalResponse(approved=True, method="interactive"),
        ApprovalResponse(approved=True, method="unspecified"),
        ApprovalResponse(approved=True, method=NON_INTERACTIVE),
        ApprovalResponse(approved=False, method="interactive"),
        True,
        False,
        "yes",
        None,
    ],
)
def test_with_nobody_there_no_yes_counts_but_one_given_beforehand(answer):
    approver = Answers(answer)
    response = run(policy(person=False).approver(approver).request(REQUEST))  # type: ignore[arg-type]
    assert (response.approved, response.method) == (False, NON_INTERACTIVE)
    assert approver.asked == [REQUEST]


@pytest.mark.parametrize("approved", [True, False])
def test_with_nobody_there_an_answer_given_beforehand_is_passed_on(approved):
    given = ApprovalResponse(approved=approved, method=PREAPPROVED)
    assert run(policy(person=False).approver(Answers(given)).request(REQUEST)) is given  # type: ignore[arg-type]


# ---------------------------------------------------------------- its shape
def test_a_party_that_says_nothing_has_to_say_so():
    """No default: a caller that forgets the agent's tools, or whether a
    person is there, gets an error and not a wider run."""
    for field in dataclasses.fields(ExecutionPolicy):
        assert field.default is dataclasses.MISSING, field.name
        assert field.default_factory is dataclasses.MISSING, field.name
        left_out = {"workspace": Workspace(Decision.ALLOW), **SILENT}
        del left_out[field.name]
        with pytest.raises(TypeError, match=field.name):
            ExecutionPolicy(**left_out)  # type: ignore[arg-type]
    with pytest.raises(dataclasses.FrozenInstanceError):
        policy().tools = False  # type: ignore[misc]


def test_only_the_workspace_can_answer_allow():
    source = Path(__file__).parents[2] / "src/vanthor/security/execution.py"
    assert "Decision.ALLOW" not in source.read_text(encoding="utf-8")
