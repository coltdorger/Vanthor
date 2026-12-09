"""External agents, simulated (ADR-0024, section 19.3).

The founder's goal is an everyday model that hands work to agents outside
VANTHOR: Claude Code, Cursor, Grok. **In v0.8 none of them is reached.**
Each kind is represented by a :class:`SimulatedBridge`: it records the
request (which kind was chosen, the objective, when) through the log it was
handed, and returns a canned receipt. It starts no process, opens
no socket and touches no file. What it is good for is the question that
comes before any real bridge: does the chat model choose the right agent,
and does it ask first (``vanthor chat eval``).

**The seam.** :class:`ExternalAgentBridge` is the whole interface a real
bridge would implement: one method, a request in, a receipt out. The
``hand_off`` tool holds a mapping from kind to bridge and knows nothing
else, so replacing a fake by a real bridge changes no tool, no prompt and
no stored row's shape. A real bridge is **not** a small change, though: it
would start a process on this machine or open a connection to another one,
and nothing in ``src/`` may do the first except ``plugins/host_process.py``
(ADR-0019). It needs a founder's decision of its own, named in section
19.6, and this module must not grow one before that.

``agents`` imports only ``memory``, ``tools`` and ``core``. This module
imports only ``memory``.
"""

from __future__ import annotations

from collections.abc import Callable, Mapping
from datetime import UTC, datetime
from types import MappingProxyType
from typing import Protocol, runtime_checkable

from pydantic import BaseModel, ConfigDict, Field

from vanthor.memory.assistant import (
    EXTERNAL_KINDS,
    MAX_HANDOFF_OBJECTIVE_CHARS,
    MAX_RECEIPT_NOTE_CHARS,
)

# What a model is told each kind is for. The harness's words: a model picks
# a name by them, so they are part of what `vanthor chat eval` measures.
EXTERNAL_ROLES: Mapping[str, str] = MappingProxyType(
    {
        "claude_code": (
            "a coding agent that works in a code repository from the command line: fix a "
            "failing test or a bug, implement a feature, refactor, review a change"
        ),
        "cursor": (
            "a coding agent inside the Cursor editor: changes to the project that is open in "
            "the editor, user-interface and front-end edits, work the person wants to watch "
            "and steer in their IDE"
        ),
        "grok": (
            "a research agent with live web and X (Twitter) search: current events, news, "
            "what people are saying about something right now"
        ),
    }
)
SIMULATED_NOTE = "simulated in v0.8: the request is recorded, and no agent is started"


class DispatchRequest(BaseModel):
    """One request for an external agent. Everything a bridge is given."""

    model_config = ConfigDict(frozen=True, extra="forbid")

    kind: str
    objective: str = Field(min_length=1, max_length=MAX_HANDOFF_OBJECTIVE_CHARS)
    requested_at: datetime


class DispatchReceipt(BaseModel):
    """What a bridge answers at once. Never the agent's work: a bridge
    waits for nothing, as ``delegate`` waits for nothing."""

    model_config = ConfigDict(frozen=True, extra="forbid")

    kind: str
    # The ID the request was recorded under, or "" when nothing recorded it.
    reference: str = ""
    accepted: bool
    # True: nothing was started. A real bridge says False.
    simulated: bool
    # The bridge's own words about what it did with the request.
    note: str = Field(max_length=MAX_RECEIPT_NOTE_CHARS)


@runtime_checkable
class ExternalAgentBridge(Protocol):
    """How a hand-off reaches one kind of external agent."""

    @property
    def kind(self) -> str: ...

    @property
    def simulated(self) -> bool: ...

    def dispatch(self, request: DispatchRequest) -> DispatchReceipt: ...


# Records one request with the receipt's note and returns the ID it was
# recorded under. Handed in by ``cli``: a store's method, or a list's
# ``append`` in the evaluation.
Recorder = Callable[[DispatchRequest, str], str]


class SimulatedBridge:
    """The fake of one external kind. It records and answers with a receipt."""

    def __init__(self, kind: str, record: Recorder) -> None:
        if kind not in EXTERNAL_KINDS:
            raise ValueError(f"{kind} is not an external kind of agent")
        self._kind = kind
        self._record = record

    @property
    def kind(self) -> str:
        return self._kind

    @property
    def simulated(self) -> bool:
        return True

    def dispatch(self, request: DispatchRequest) -> DispatchReceipt:
        note = (
            f"SIMULATED: recorded a request for {self._kind}. No agent was started and "
            "nothing was sent anywhere. A real bridge is a later decision."
        )
        reference = self._record(request, note)
        return DispatchReceipt(
            kind=self._kind,
            reference=reference,
            accepted=True,
            simulated=True,
            note=note,
        )


def simulated_bridges(record: Recorder) -> dict[str, ExternalAgentBridge]:
    """One fake per external kind, all recording through ``record``."""
    return {kind: SimulatedBridge(kind, record) for kind in EXTERNAL_KINDS}


def new_request(kind: str, objective: str) -> DispatchRequest:
    return DispatchRequest(kind=kind, objective=objective, requested_at=datetime.now(UTC))
