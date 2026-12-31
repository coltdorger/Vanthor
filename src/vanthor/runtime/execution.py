"""The execution record: one agent run, from objective to final result."""

from __future__ import annotations

import uuid
from collections.abc import Callable
from dataclasses import dataclass, field
from datetime import UTC, datetime
from decimal import Decimal
from typing import Any

from pydantic import BaseModel, ConfigDict, Field

from vanthor.core.messages import Message, Usage
from vanthor.gateway.accounting import CostReport, PriceTable, UsageLedger
from vanthor.memory.delegated import DelegatedResult
from vanthor.memory.retrieval import RetrievedChunk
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
    # In the price table's currency. 0 means "free models only". Enforced only
    # when the cost is known: a run whose cost can't be computed is stopped
    # rather than allowed to spend an unknown amount (ADR-0012).
    max_cost: Decimal | None = Field(default=None, ge=0, allow_inf_nan=False)


class CancellationToken:
    """How a run is told to stop from outside.

    Two strengths, for two situations:

    * :meth:`cancel` is cooperative. The runtime looks at the token between
      steps (before each model call, between stream events, before each tool
      call) and ends the run as ``cancelled`` at the next one. Whatever is in
      flight is allowed to finish.
    * :meth:`interrupt` also wakes the run up: the model call or tool it is
      waiting for is abandoned. It is what Ctrl-C does. It may be called from
      another thread or from a signal handler.

    The first call wins: a token that is cancelled keeps its reason. ``source``
    is a short word for records (``caller``, ``interrupt``, ``stop_file``),
    chosen by the harness, never free text.
    """

    def __init__(self) -> None:
        self._cancelled = False
        self.reason: str | None = None
        self.source: str | None = None
        self._listeners: list[Callable[[], None]] = []

    def cancel(self, reason: str = "cancelled by caller", *, source: str = "caller") -> None:
        if self._cancelled:
            return
        self._cancelled = True
        self.reason = reason
        self.source = source

    def interrupt(
        self, reason: str = "interrupted by caller", *, source: str = "interrupt"
    ) -> None:
        self.cancel(reason, source=source)
        for listener in list(self._listeners):
            listener()

    def subscribe(self, listener: Callable[[], None]) -> Callable[[], None]:
        """Call ``listener`` on every :meth:`interrupt`. Returns the function
        that removes it again. A listener must be safe to call from any
        thread and must not raise."""
        self._listeners.append(listener)

        def unsubscribe() -> None:
            if listener in self._listeners:
                self._listeners.remove(listener)

        return unsubscribe

    @property
    def cancelled(self) -> bool:
        return self._cancelled


@dataclass(frozen=True, slots=True)
class ToolRun:
    """One tool that was started in a run, and what is known of its end.

    Only for a call that policy (and a person, where one was asked) let
    through: a refused call ran nothing and is not here.
    """

    call_id: str
    tool: str
    # Every risk but ``read_only``, as the tool declares of itself.
    changes_something: bool
    # False: it was stopped, timed out or crashed, so what it did, or how
    # much of it, is not known (ADR-0031).
    answered: bool = False
    ok: bool = False
    # The error code of a call that did not succeed. Empty for one that did,
    # and for one the run ended inside of.
    code: str = ""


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
    # How many of ``messages`` were loaded from a stored session (ADR-0016).
    # They come first, and everything after them belongs to this run.
    history_length: int = 0
    # The revision the stored session had when it was loaded. The save is
    # refused if the session has a different one by then: it was changed.
    history_revision: str = ""
    # True once this run's messages have been written to the session store.
    session_saved: bool = False
    # The retrieved project knowledge every model call of this run is shown as
    # reference data (ADR-0017). Chosen once, before the first call. It is
    # context, not conversation: it is never part of ``messages`` and so is
    # never saved to the session.
    knowledge: tuple[RetrievedChunk, ...] = ()
    # What the children of this run's task answered (ADR-0021), shown to
    # every model call of the run as delimited, untrusted data. Handed in by
    # whoever starts the run, already cleaned and cut. Like ``knowledge`` it
    # is context, not conversation.
    delegated: tuple[DelegatedResult, ...] = ()
    # How many of the oldest messages the context budget last left out.
    context_dropped: int = 0
    iterations: int = 0
    tool_calls: int = 0
    # The tools that were really started, in order. ``tool_calls`` also
    # counts the calls that were refused.
    tool_runs: list[ToolRun] = field(default_factory=list)
    # Every model response is recorded here once, by the runtime. Token totals
    # and cost are both derived from it, so they can't disagree.
    ledger: UsageLedger = field(default_factory=UsageLedger)
    cost: CostReport = field(default_factory=lambda: PriceTable().cost_of(()))
    seen_tool_call_ids: set[str] = field(default_factory=set)
    # True once this run has a row in the spending ledger, which it must
    # settle when it ends (ADR-0018, slice 2).
    spending_reserved: bool = False
    # What the workspace's budget let this run reserve. When set, it is also
    # the run's ``limits.max_cost``. None: no ledger, or no budget.
    budget_cap: Decimal | None = None
    # Why the run was cancelled, as a short word: ``caller``, ``interrupt``
    # (Ctrl-C), ``stop_file``, ``task``. None for a run that was not.
    cancel_source: str | None = None
    result: str | None = None
    error_code: str | None = None
    error_message: str | None = None
    # For a run that an *agent's* budget refused (``agent_budget``): which
    # agent's, as the reservation said. None otherwise.
    refused_agent: str | None = None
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
    def new_messages(self) -> list[Message]:
        """The messages this run added: its objective and everything after."""
        return self.messages[self.history_length :]

    @property
    def succeeded(self) -> bool:
        return self.state is ExecutionState.COMPLETED

    @property
    def usage(self) -> Usage:
        """Cumulative tokens across every model response in this execution."""
        return self.ledger.total

    @property
    def model_calls(self) -> int:
        """Model responses received (failed attempts are not counted)."""
        return self.ledger.calls

    def usage_summary(self) -> dict[str, Any]:
        """JSON-safe usage: totals plus the per-model breakdown."""
        total = self.usage
        return {
            "model_calls": self.model_calls,
            "input_tokens": total.input_tokens,
            "output_tokens": total.output_tokens,
            "total_tokens": total.total_tokens,
            "by_model": [entry.model_dump(mode="json") for entry in self.ledger.by_model()],
        }

    def cost_summary(self) -> dict[str, Any]:
        """JSON-safe cost. Amounts are strings, and unknown amounts are null."""
        return self.cost.model_dump(mode="json")
