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


@runtime_checkable
class Approver(Protocol):
    """Asks a human. Returns True only on an explicit approval."""

    async def request(self, request: ApprovalRequest) -> bool: ...


class DenyingApprover:
    """The default when no human channel is configured: every request is
    declined. This makes "requires approval" safe out of the box."""

    async def request(self, request: ApprovalRequest) -> bool:
        return False
