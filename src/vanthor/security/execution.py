"""The one policy of a run: what every party has to say about it (ADR-0033).

Four parties decide what a run may do. **The workspace grants**: its policy
is the only thing here that can answer "allow", and no function of this
module does. The other three only take away, or ask for a yes:

* **the agent**: a run of an agent has the tools the agent was given, under
  the ceiling of whoever delegated to it (the caller has applied it);
* **the run**: ``--deny-tool`` and ``--no-tools``;
* **the interface**: whether a person is there to be asked, and the tools
  it brings itself. Those are the assistant's (``remember`` and
  ``hand_off``), which have no stored rule: **each call asks a person**,
  whatever is stored (ADR-0024, section 14.8).

The strictest answer wins.

**Taken away is not shown, not granted is shown and refused.** A tool that
the agent, the run or the interface takes away is not offered to the model
(:meth:`ExecutionPolicy.offers`), and is denied if the model names it all the
same. Exposure and permission are two controls, and losing one does not lose
the other. A tool the *workspace* does not grant is offered and refused: the
model is told why, and the refusal is recorded for a person who may want to
change the rule.

**It belongs to one run.** It is built when the run starts, from what is
stored then, and is not kept. A retry is a run: what was switched off since
the first attempt is off in the second.

Pure, like the policies it is made of: no I/O, no clock, no state.
"""

from __future__ import annotations

from dataclasses import dataclass

from vanthor.security.policy import (
    NON_INTERACTIVE,
    PREAPPROVED,
    ApprovalRequest,
    ApprovalResponse,
    Approver,
    Decision,
    PermissionPolicy,
    PolicyDecision,
    PolicyRequest,
)
from vanthor.tools.base import Tool
from vanthor.tools.registry import ToolRegistry


@dataclass(frozen=True, kw_only=True, slots=True)
class ExecutionPolicy:
    """A :class:`~vanthor.security.policy.PermissionPolicy` for one run.

    No field has a default: a party that has nothing to say says so.
    """

    workspace: PermissionPolicy
    user_id: str
    workspace_id: str
    # The tools of the agent this run is of. None: it is no agent's run.
    agent_tools: frozenset[str] | None
    # False: this run has no tool at all.
    tools: bool
    denied_tools: frozenset[str]
    # The interface's own tools, each call of which asks a person.
    own_tools: frozenset[str]
    # Whether somebody is there who can answer. A worker is an interface
    # with nobody there, also when it was started from a terminal.
    person: bool

    # ------------------------------------------------------------- the tools
    def taken_away(self, tool: Tool) -> str:
        """Why this run does not have ``tool``, whatever the workspace
        grants. Empty: it is not taken away."""
        if not self.tools:
            return "this run has no tools"
        if tool.name in self.denied_tools:
            return f"tool {tool.name!r} is denied for this run"
        if self.agent_tools is not None and tool.name not in self.agent_tools:
            return f"tool {tool.name!r} is not one of this agent's tools"
        return ""

    def offers(self, tool: Tool) -> bool:
        """Whether the model is shown ``tool``. Not a permission to run it."""
        return not self.taken_away(tool)

    def offered(self, registry: ToolRegistry) -> ToolRegistry:
        """The tools of ``registry`` that this run offers."""
        tools = (registry.get(name) for name in registry.names())
        return ToolRegistry(tool for tool in tools if tool is not None and self.offers(tool))

    # ------------------------------------------------------------- one call
    def evaluate(self, request: PolicyRequest) -> PolicyDecision:
        if (request.user_id, request.workspace_id) != (self.user_id, self.workspace_id):
            return PolicyDecision(Decision.DENY, "this policy belongs to another workspace")
        why = self.taken_away(request.tool)
        if why:
            return PolicyDecision(Decision.DENY, why)
        # A plugin's tool that has the name of one of them is not one of
        # them: the workspace's document decides about it.
        if request.tool.name in self.own_tools and request.tool.plugin is None:
            return PolicyDecision(
                Decision.REQUIRE_APPROVAL, f"tool {request.tool.name!r} asks a person every time"
            )
        return self.workspace.evaluate(request)

    # ----------------------------------------------------------- one approval
    def approver(self, approver: Approver) -> Approver:
        """``approver`` as this run may use it. Where nobody is there, the
        only yes that counts is one that was given before the run."""
        return approver if self.person else _NobodyThere(approver)


class _NobodyThere:
    """Passes on an approval given beforehand, and turns every other yes
    into a no: nobody was there to say it, whatever the approver believes."""

    def __init__(self, approver: Approver) -> None:
        self._approver = approver

    async def request(self, request: ApprovalRequest) -> ApprovalResponse:
        answer = await self._approver.request(request)
        if isinstance(answer, ApprovalResponse) and answer.method == PREAPPROVED:
            return answer
        return ApprovalResponse(approved=False, method=NON_INTERACTIVE)
