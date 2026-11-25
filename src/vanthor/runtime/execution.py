"""The execution record: one agent run, from objective to final result."""

from __future__ import annotations

import uuid
from dataclasses import dataclass, field
from datetime import UTC, datetime

from pydantic import BaseModel, ConfigDict, Field

from vanthor.core.messages import Message, Usage
from vanthor.runtime.state import ExecutionState, check_transition


def new_id(prefix: str) -> str:
    return f"{prefix}_{uuid.uuid4().hex[:16]}"


class ExecutionLimits(BaseModel):
    """Hard bounds that guarantee every execution terminates (VAN-018)."""

    model_config = ConfigDict(frozen=True, extra="forbid")

    max_iterations: int = Field(default=8, ge=1, le=100, description="Model invocations.")
    max_tool_calls: int = Field(default=16, ge=0, le=500)
    timeout_seconds: float = Field(default=60.0, gt=0, le=3600)
    max_total_tokens: int | None = Field(default=None, gt=0)
    max_provider_retries: int = Field(default=1, ge=0, le=5)


class CancellationToken:
    """Cooperative cancellation. The runtime checks it between steps."""

    def __init__(self) -> None:
        self._cancelled = False
        self.reason: str | None = None

    def cancel(self, reason: str = "cancelled by caller") -> None:
        self._cancelled = True
        self.reason = reason

    @property
    def cancelled(self) -> bool:
        return self._cancelled


@dataclass
class Execution:
    """Mutable execution state, owned and mutated only by the runtime."""

    objective: str
    agent_id: str
    session_id: str
    user_id: str
    workspace_id: str
    model: str
    provider: str
    available_tools: frozenset[str]
    limits: ExecutionLimits
    id: str = field(default_factory=lambda: new_id("exe"))
    state: ExecutionState = ExecutionState.CREATED
    messages: list[Message] = field(default_factory=list)
    iterations: int = 0
    tool_calls: int = 0
    usage: Usage = field(default_factory=Usage)
    seen_tool_call_ids: set[str] = field(default_factory=set)
    result: str | None = None
    error_code: str | None = None
    error_message: str | None = None
    created_at: datetime = field(default_factory=lambda: datetime.now(UTC))
    finished_at: datetime | None = None

    def transition(self, target: ExecutionState) -> ExecutionState:
        """Move to ``target`` and return the previous state."""
        check_transition(self.state, target)
        previous, self.state = self.state, target
        if target.is_terminal:
            self.finished_at = datetime.now(UTC)
        return previous

    @property
    def succeeded(self) -> bool:
        return self.state is ExecutionState.COMPLETED
