"""Default-deny tool permission policy (VAN-014, ADR-0008).

Security model:

* **Default deny.** A tool runs only if a policy grants it explicitly. An empty
  policy authorizes nothing.
* **Policy is outside the model's reach.** Policies are constructed by the
  operator and handed to the runtime. Nothing a model emits, and nothing a tool
  returns, can change a policy during an execution.
* **Approval is a separate gate.** A grant can still require human approval,
  and tools that declare ``requires_approval`` always need it, whatever the
  policy says.
"""

from __future__ import annotations

from collections.abc import Iterable
from dataclasses import dataclass
from enum import StrEnum
from typing import Protocol, runtime_checkable

from pydantic import BaseModel

from vanthor.tools.base import Tool


class Decision(StrEnum):
    ALLOW = "allow"
    DENY = "deny"
    REQUIRE_APPROVAL = "require_approval"


@dataclass(frozen=True, slots=True)
class PolicyDecision:
    decision: Decision
    reason: str
    # What the tool is handed for this call, in ``ToolContext.capabilities``
    # (ADR-0018). Only a policy can put something here, so a capability
    # reaches a tool by the same road as its permission to run at all.
    capabilities: frozenset[str] = frozenset()


@dataclass(frozen=True, slots=True)
class PolicyRequest:
    """Everything a policy may consider when deciding."""

    tool: Tool
    arguments: BaseModel
    user_id: str
    workspace_id: str
    agent_id: str


@runtime_checkable
class PermissionPolicy(Protocol):
    def evaluate(self, request: PolicyRequest) -> PolicyDecision: ...


class AllowlistPolicy:
    """Grant exactly the named tools, and nothing else.

    ``approval_required`` lists tools that are granted but still need a human
    in the loop for every call.
    """

    def __init__(
        self,
        allowed_tools: Iterable[str] = (),
        *,
        approval_required: Iterable[str] = (),
    ) -> None:
        self._allowed = frozenset(allowed_tools)
        self._approval = frozenset(approval_required)

    @property
    def allowed_tools(self) -> frozenset[str]:
        return self._allowed

    def evaluate(self, request: PolicyRequest) -> PolicyDecision:
        name = request.tool.name
        if name not in self._allowed:
            return PolicyDecision(Decision.DENY, f"tool {name!r} is not granted by policy")
        if request.tool.requires_approval or name in self._approval:
            return PolicyDecision(Decision.REQUIRE_APPROVAL, f"tool {name!r} requires approval")
        return PolicyDecision(Decision.ALLOW, f"tool {name!r} is granted by policy")


class DenyAllPolicy(AllowlistPolicy):
    """The secure default: no tool may run."""

    def __init__(self) -> None:
        super().__init__(())


# ------------------------------------------------------------------ approvals
@dataclass(frozen=True, slots=True)
class ApprovalRequest:
    execution_id: str
    tool_call_id: str
    tool_name: str
    arguments: dict[str, object]
    reason: str
    # For the person being asked: where the tool came from and how risky it
    # declares itself to be. Both are the harness's own facts about the tool,
    # unlike the arguments, which the model chose.
    plugin: str | None = None
    risk: str = ""
    # Set when an earlier call of this tool ended without an answer, so
    # what it changed is not known (ADR-0031): the harness's sentence about
    # that call. A request that carries it is a different question, "run it
    # again, knowing that?", and only a person answers it: the runtime
    # counts a yes only with the method ``interactive``. An approval given
    # before the run does not answer it, and an approver that asks nobody
    # declines it.
    unknown_outcome: str = ""


# How an approval was reached, as an approver reports it. ``interactive``: a
# person was shown the request and typed the answer.
INTERACTIVE = "interactive"
# The operator named the tool before the run, for the run or with its agent.
PREAPPROVED = "preapproved"
# Nobody could be asked. Never a yes.
NON_INTERACTIVE = "non_interactive"


@dataclass(frozen=True, slots=True)
class ApprovalResponse:
    """An approver's answer, with how it was reached (ADR-0018).

    ``method`` is a short word for the audit log: ``interactive`` (a person
    typed it), ``preapproved`` (the operator named the tool before the run),
    ``non_interactive`` (nobody could be asked), ``timeout``.
    """

    approved: bool
    method: str = "unspecified"


@runtime_checkable
class Approver(Protocol):
    """Asks a human. Approves only with an explicit ``True``, or with an
    :class:`ApprovalResponse` whose ``approved`` is ``True``."""

    async def request(self, request: ApprovalRequest) -> bool | ApprovalResponse: ...


class DenyingApprover:
    """The default when no human channel is configured: every request is
    declined. This makes "requires approval" safe out of the box."""

    async def request(self, request: ApprovalRequest) -> bool:
        return False
