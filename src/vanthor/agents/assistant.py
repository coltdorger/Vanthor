"""The assistant's two tools: ``remember`` and ``hand_off`` (ADR-0024,
sections 14.3, 14.5 and 14.8, founder decision 17).

They exist only in ``vanthor chat``: ``cli/chat.py`` builds them for the
conversation that is open, one pair per turn, and no registry of
``vanthor run`` and no worker ever holds one
(``tests/security/test_assistant_gate.py``).

**Each asks a person every time.** Both are declared
``requires_approval``, and the chat's policy answers "ask" for them
whatever a stored rule says, so the runtime shows the whole call at the
terminal and runs the handler only after a yes. There is no "always".

**What was shown is what is stored.** A handler changes no character of
what the person approved. A text it would have to change (a known secret
in it, a character a terminal does not draw) is refused, never repaired:
a repaired text is not the text the person said yes to.

What a model chooses with ``hand_off``, and all it chooses: one name out
of the list a person allowed, and the objective. The agent's tools,
policy, approvals, budget and provider are its own stored ones, and the
conversation does not go with the task.
"""

from __future__ import annotations

from collections.abc import Callable, Mapping
from dataclasses import dataclass

from pydantic import BaseModel, ConfigDict, Field

from vanthor.agents.external import (
    SIMULATED_NOTE,
    ExternalAgentBridge,
    new_request,
)
from vanthor.core.errors import ToolExecutionError
from vanthor.memory.assistant import (
    HAND_OFF_TOOL,
    MAX_FACT_CHARS,
    MAX_HANDOFF_OBJECTIVE_CHARS,
    MAX_HANDOFFS_PER_TURN,
    MAX_OPEN_HANDOFFS,
    REMEMBER_TOOL,
    drawn,
)
from vanthor.memory.store import IDENTIFIER_PATTERN
from vanthor.tools.base import RiskLevel, Tool, ToolContext

_MAX_ROLE_CHARS = 240


class RememberRefused(ToolExecutionError):
    code = "remember_refused"


class HandOffRefused(ToolExecutionError):
    code = "hand_off_refused"


class RememberArguments(BaseModel):
    model_config = ConfigDict(extra="forbid")

    text: str = Field(
        min_length=1,
        max_length=MAX_FACT_CHARS,
        description=(
            "The fact to remember, as one short sentence that can be understood on its own. "
            "It is shown to the person exactly as written, and stored only if they say yes."
        ),
    )


class HandOffArguments(BaseModel):
    model_config = ConfigDict(extra="forbid")

    agent: str = Field(
        pattern=IDENTIFIER_PATTERN,
        max_length=64,
        description="The name of the agent to hand the work to. One of the names listed.",
    )
    objective: str = Field(
        min_length=1,
        max_length=MAX_HANDOFF_OBJECTIVE_CHARS,
        description=(
            "What that agent should do, written so that it can be understood on its own: "
            "the agent sees nothing of this conversation."
        ),
    )


def as_shown(text: str, *, lines: bool = False) -> bool:
    """Whether a terminal draws every character of ``text``: what a person
    approved on a screen is then exactly what is stored. A character that
    is printable and draws nothing (the Braille blank, a Hangul filler, a
    variation selector) is refused like a control character: a run of them
    is text a person said yes to without seeing it (decision 99).
    ``lines``: line feed and tab are allowed, as in an objective."""
    return drawn(text, lines=lines)


@dataclass(frozen=True, slots=True)
class Queued:
    """What queueing a hand-off came to. ``tied`` False: the task is in the
    queue and will run, and the row that ties it to this conversation could
    not be written, so its answer will not be reported here."""

    task_id: str
    tied: bool = True


def remember_tool(store: Callable[[str], str], *, clean: Callable[[str], str]) -> Tool:
    """The ``remember`` tool of one turn. ``store`` keeps a text as a fact
    and returns its ID. ``clean`` is the workspace's redaction: it is used
    to *find* a secret, never to remove one."""

    def handler(arguments: RememberArguments, context: ToolContext) -> dict[str, object]:
        text = arguments.text
        if not text.strip() or not as_shown(text):
            raise RememberRefused(
                "nothing was stored: a fact is one line of plain text. This one is empty, "
                "spans lines or has a character a terminal does not show"
            )
        if clean(text) != text:
            raise RememberRefused(
                "nothing was stored: the text contains a secret of this workspace. "
                "Word it without the secret"
            )
        fact_id = store(text)
        return {"stored": True, "fact": fact_id}

    return Tool(
        name=REMEMBER_TOOL,
        description=(
            "Store one short fact for later conversations, when the person asks you to "
            "remember something. The person is shown the exact text and must say yes."
        ),
        args_model=RememberArguments,
        handler=handler,
        risk=RiskLevel.LOCAL_WRITE,
        requires_approval=True,
    )


@dataclass(frozen=True, slots=True)
class HandOffTarget:
    """One name the tool may hand to. ``role`` is what the model is told
    it is for: an agent's description, written by its operator."""

    name: str
    external: bool = False
    role: str = ""


def _description(targets: Mapping[str, HandOffTarget]) -> str:
    listed = "; ".join(
        f"{name}: "
        + (" ".join(target.role.split())[:_MAX_ROLE_CHARS] or "no description")
        + (f" ({SIMULATED_NOTE})" if target.external else "")
        for name, target in sorted(targets.items())
    )
    return (
        "Hand a piece of work to another agent, when the person asks for work one of the "
        "agents below is for. The person is shown the agent and the whole objective and "
        "must say yes. It returns at once: the work is done later and its answer is "
        f"reported in a later turn. At most {MAX_HANDOFFS_PER_TURN} per message. Do not use "
        "it for a request you can answer yourself, that fits none of the agents, or that "
        f"is destructive or unclear: ask the person instead. Agents: {listed}"
    )


def hand_off_tool(
    targets: Mapping[str, HandOffTarget],
    *,
    enqueue: Callable[[str, str], Queued],
    bridges: Mapping[str, ExternalAgentBridge],
    open_count: Callable[[], int],
    clean: Callable[[str], str],
) -> Tool:
    """The ``hand_off`` tool of one turn.

    ``targets`` is the list a person allowed, as it is stored now.
    ``enqueue`` queues one ordinary task for a stored agent (the function
    ``agents enqueue`` uses, with the account of the person at the
    terminal) and returns its ID, and whether it is tied to the
    conversation. ``bridges`` is how an external kind is
    reached: in v0.8, fakes. ``open_count`` is how many handed-off tasks of
    this session are not over.
    """
    handed = 0

    def handler(arguments: HandOffArguments, context: ToolContext) -> dict[str, object]:
        nonlocal handed
        target = targets.get(arguments.agent)
        if target is None:
            raise HandOffRefused(
                f"nothing was handed off: {arguments.agent} is not one of the agents the "
                f"person allowed ({', '.join(sorted(targets)) or 'none'})"
            )
        if handed >= MAX_HANDOFFS_PER_TURN:
            raise HandOffRefused(
                f"nothing was handed off: at most {MAX_HANDOFFS_PER_TURN} hand-off per message"
            )
        objective = arguments.objective
        if not objective.strip() or not as_shown(objective, lines=True):
            raise HandOffRefused(
                "nothing was handed off: the objective is empty or has a character a "
                "terminal does not show"
            )
        if clean(objective) != objective:
            raise HandOffRefused(
                "nothing was handed off: the objective contains a secret of this workspace. "
                "Write it without the secret"
            )
        if target.external:
            bridge = bridges.get(target.name)
            if bridge is None:
                raise HandOffRefused(
                    f"nothing was handed off: there is no bridge to {target.name} here"
                )
            handed += 1
            receipt = bridge.dispatch(new_request(target.name, objective))
            return {
                "handed_off": receipt.accepted,
                "agent": receipt.kind,
                "simulated": receipt.simulated,
                "reference": receipt.reference,
                "note": receipt.note,
            }
        if open_count() >= MAX_OPEN_HANDOFFS:
            raise HandOffRefused(
                f"nothing was handed off: {MAX_OPEN_HANDOFFS} handed-off tasks of this "
                "conversation are not over yet"
            )
        handed += 1
        queued = enqueue(target.name, objective)
        if not queued.tied:
            # The truth, whichever half failed: a model told "nothing was
            # handed off" would hand the same work off a second time.
            return {
                "handed_off": True,
                "agent": target.name,
                "task": queued.task_id,
                "reported_here": False,
                "note": (
                    f"The task is queued as {queued.task_id} and will run, but it could "
                    "not be tied to this conversation: its answer will NOT be reported "
                    "here. Do not hand it off again. Tell the person the task's ID and "
                    "that `vanthor agents task ID` shows how it stands."
                ),
            }
        return {
            "handed_off": True,
            "agent": target.name,
            "task": queued.task_id,
            "note": (
                "The task is queued. The worker runs it later, and its answer is reported "
                "in a later turn of this conversation: it is not available now."
            ),
        }

    return Tool(
        name=HAND_OFF_TOOL,
        description=_description(targets),
        args_model=HandOffArguments,
        handler=handler,
        risk=RiskLevel.LOCAL_WRITE,
        requires_approval=True,
    )
