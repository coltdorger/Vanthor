"""What is asked of both adapters. A case says it once: ``adapters`` turns
it into a command line, and into an in-memory run."""

from __future__ import annotations

from collections.abc import Callable, Mapping
from dataclasses import dataclass, field
from typing import Literal

from tests.parity.recorder import CTRL_C, STOP_FILE
from vanthor.core.errors import ProviderError
from vanthor.core.messages import Message, ToolCall
from vanthor.gateway.mock import (
    ArithmeticMockProvider,
    ScriptedMockProvider,
    final,
    tool_use,
)
from vanthor.gateway.provider import ModelResponse, StopReason, Usage
from vanthor.memory.store import Scope

QUESTION = "Calculate 25 multiplied by 17"
FACT = "The workshop key hangs behind the blue door"
# Made up for these tests. It is set as OPENAI_API_KEY, so it is "known".
CREDENTIAL = "syntheticSecretABCXYZ"

Model = Callable[[], ArithmeticMockProvider | ScriptedMockProvider]


@dataclass(frozen=True)
class Case:
    name: str
    about: str
    command: Literal["run", "chat", "task"]
    # What the person types, and their answers to the questions it leads to.
    lines: tuple[tuple[str, tuple[str, ...]], ...] = ((QUESTION, ()),)
    model: Model = ArithmeticMockProvider
    # What happens while model call N (from 0) is in flight.
    during: Mapping[int, str] = field(default_factory=dict)
    env: Mapping[str, str] = field(default_factory=dict)
    # The switches a person has.
    tools: bool = True  # chat: --no-tools
    denied: tuple[str, ...] = ()  # --deny-tool
    memory: bool = True  # chat: --no-memory, run: --no-knowledge
    save: bool = True  # chat: without --no-save, run: with --save
    # run only: the audit log and the usage ledger. Chat always audits.
    recorded: bool = True
    json: bool = True  # run: --json, or the lines a person watches
    # What is there before the command starts. ``history``: what the person
    # said and was answered earlier, in the session that is continued.
    history: tuple[tuple[str, str], ...] = ()
    pinned: tuple[str, ...] = ()
    knowledge: tuple[tuple[str, str], ...] = ()  # (file name, text)
    stopped: bool = False
    audit_fails: bool = False
    # What the workspace may spend in a day, in the currency of the prices.
    budget_day: str = ""
    # The workspace wants a person's yes for each call of the calculator.
    asks: bool = False
    # task only: what the person wrote for the agent, and whether they
    # approved the calculator for it beforehand.
    instructions: str = ""
    preapproved: bool = False
    # Why the command line does not reach the runtime at all, where that is
    # so. The in-memory run then ends in its own words, which are recorded
    # beside the command's: both refuse, and neither does anything.
    refused_before_the_runtime: str = ""

    @property
    def scope(self) -> Scope:
        return Scope(
            user_id=self.env.get("VANTHOR_USER_ID", "local"),
            workspace_id=self.env.get("VANTHOR_WORKSPACE_ID", "personal"),
        )

    def __str__(self) -> str:
        return self.name


def _calculate(call_id: str, a: int = 25, b: int = 17) -> ToolCall:
    return ToolCall(
        id=call_id, name="calculator", arguments={"operation": "multiply", "a": a, "b": b}
    )


def _calls_then(*steps: ModelResponse | Exception) -> Model:
    return lambda: ScriptedMockProvider(steps)


def _cut_off(*calls: ToolCall, text: str) -> ModelResponse:
    return ModelResponse(
        message=Message.assistant(text=text, tool_calls=calls),
        stop_reason=StopReason.MAX_TOKENS,
        usage=Usage(input_tokens=10, output_tokens=10),
        model="mock-scripted-1",
    )


def _remember(call_id: str) -> ToolCall:
    return ToolCall(id=call_id, name="remember", arguments={"text": FACT})


_UNAVAILABLE = _calls_then(
    ProviderError("the model service answered 503", retryable=True),
    ProviderError("the model service answered 503 again", retryable=True),
)
_INSISTS_ON_A_TOOL = _calls_then(tool_use(_calculate("call_1")), final("I could not calculate."))
_EARLIER = (
    ("What is 2 plus 2?", "The result is 4."),
    ("What is 3 plus 3?", "The result is 6."),
    ("What is 4 plus 4?", "The result is 8."),
)
_LONG = tuple((f"{said} {'Take your time. ' * 110}", answered) for said, answered in _EARLIER)
# None of these is the default, so a setting that is lost on the way to the
# runtime shows.
_OWN_SETTINGS = {
    "VANTHOR_USER_ID": "ada",
    "VANTHOR_WORKSPACE_ID": "workshop",
    "VANTHOR_MODEL": "mock-scripted-1",
    "VANTHOR_MAX_ITERATIONS": "3",
    "VANTHOR_MAX_TOOL_CALLS": "5",
    "VANTHOR_TIMEOUT_SECONDS": "400",
    "VANTHOR_MAX_TOTAL_TOKENS": "90000",
    "VANTHOR_MAX_PROVIDER_RETRIES": "0",
    "VANTHOR_MAX_COST": "50",
    "VANTHOR_MAX_OUTPUT_TOKENS": "512",
    "VANTHOR_MAX_CONTEXT_CHARS": "4000",
    "VANTHOR_CHAT_CONTEXT_CHARS": "5000",
    "VANTHOR_MAX_KNOWLEDGE_CHARS": "700",
}
_NOTES = (("workshop.md", f"{FACT}. The bench vise is on the north wall."),)


def _both(name: str, about: str, **fields: object) -> tuple[Case, Case]:
    """The same case for ``vanthor run`` and for ``vanthor chat``."""
    return (
        Case(f"run-{name}", about, "run", **fields),  # type: ignore[arg-type]
        Case(f"chat-{name}", about, "chat", **fields),  # type: ignore[arg-type]
    )


def _all(name: str, about: str, **fields: object) -> tuple[Case, Case, Case]:
    """The same case for both, and for a queued task a worker runs."""
    return (*_both(name, about, **fields), Case(f"task-{name}", about, "task", **fields))  # type: ignore[arg-type]


CASES: tuple[Case, ...] = (
    # ------------------------------------------------------------ tool success
    *_all("tool-success", "the calculator answers, once, and the turn is stored"),
    Case(
        "run-watched",
        "the same run as a person watches it: the event lines and the answer",
        "run",
        json=False,
    ),
    Case(
        "chat-two-turns",
        "the second line is answered from the first",
        "chat",
        lines=((QUESTION, ()), ("Now multiply that by 2", ())),
    ),
    Case(
        "chat-approved",
        "a tool that writes runs after the person's yes",
        "chat",
        lines=(("Remember where the key hangs", ("y",)),),
        model=_calls_then(tool_use(_remember("call_1")), final("I will remember it.")),
    ),
    # ------------------------------------------------------------------ denial
    *_all(
        "denied",
        "the tool is taken away with --deny-tool, and the model asks for it anyway",
        denied=("calculator",),
        model=_INSISTS_ON_A_TOOL,
    ),
    Case(
        "chat-declined",
        "a tool that writes does not run after the person's no",
        "chat",
        lines=(("Remember where the key hangs", ("n",)),),
        model=_calls_then(tool_use(_remember("call_1")), final("I did not store it.")),
    ),
    Case(
        "chat-tools-off",
        "--no-tools: no tool is offered, and one the model asks for anyway does not run",
        "chat",
        tools=False,
        model=_INSISTS_ON_A_TOOL,
    ),
    *_both(
        "asked-yes",
        "the workspace wants a yes for the calculator, and the person gives it",
        lines=((QUESTION, ("y",)),),
        asks=True,
    ),
    Case(
        "task-nobody-to-ask",
        "the same workspace, and nobody is there: the tool does not run",
        "task",
        asks=True,
        model=_INSISTS_ON_A_TOOL,
    ),
    Case(
        "task-preapproved",
        "the same workspace, and the person approved the tool for this agent beforehand",
        "task",
        asks=True,
        preapproved=True,
    ),
    # ------------------------------------------------------------------ budget
    *_all(
        "budget-has-no-room",
        "what is left of the day would not pay for the first model call",
        budget_day="0.01",
    ),
    # -------------------------------------------------------------------- stop
    *_all(
        "stopped-before",
        "the stop file is there before the command starts",
        stopped=True,
        refused_before_the_runtime="the command looks for the stop file before it opens anything",
    ),
    *_all(
        "stopped-during",
        "the stop file appears during the first model call, which asks for a tool",
        during={0: STOP_FILE},
    ),
    *_all(
        "interrupted",
        "Ctrl-C during the second model call, after the tool ran",
        during={1: CTRL_C},
    ),
    # ----------------------------------------------------- unavailable provider
    *_all("provider-unavailable", "the model's service answers neither time", model=_UNAVAILABLE),
    # -------------------------------------------------------------- truncation
    *_all(
        "output-truncated",
        "the model hits its output limit in an answer that also asks for a tool",
        model=lambda: ScriptedMockProvider([_cut_off(_calculate("call_1"), text="Let me calc")]),
    ),
    *_both(
        "resumed",
        "a stored session is continued: the model sees its turns, and the new one is added",
        history=_EARLIER,
    ),
    *_both(
        "context-trimmed",
        "the same session, longer than a request may carry: its oldest turns are left out",
        history=_EARLIER,
        env={"VANTHOR_MAX_CONTEXT_MESSAGES": "4"},
    ),
    # ---------------------------------------------------------------- settings
    *_both(
        "own-settings",
        "another user and workspace, and every limit set: a model that never stops calling",
        env=_OWN_SETTINGS,
        history=_LONG,
        model=lambda: ScriptedMockProvider([tool_use(_calculate("call_1"))], repeat_last=True),
    ),
    Case(
        "task-own-settings",
        "the same for a task: the limits are the agent's, set when it was registered",
        "task",
        env=_OWN_SETTINGS,
        model=lambda: ScriptedMockProvider([tool_use(_calculate("call_1"))], repeat_last=True),
        instructions="Answer in one sentence.",
    ),
    # ------------------------------------------------------------------ memory
    *_all(
        "memory-on",
        "a stored note is found and shown to the model as reference data",
        lines=(("Where does the workshop key hang?", ()),),
        knowledge=_NOTES,
    ),
    *_both(
        "memory-off",
        "the same question and the same stored note, with memory switched off",
        lines=(("Where does the workshop key hang?", ()),),
        knowledge=_NOTES,
        memory=False,
        save=False,
    ),
    Case(
        "chat-pinned",
        "a pinned fact is sent with every turn",
        "chat",
        pinned=(FACT,),
    ),
    Case(
        "chat-pinned-memory-off",
        "the same pinned fact with --no-memory",
        "chat",
        pinned=(FACT,),
        memory=False,
    ),
    Case(
        "run-nothing-stored",
        "a run nobody asked to store: no database is made",
        "run",
        save=False,
        recorded=False,
    ),
    # ------------------------------------- what must refuse before any effect
    *_all(
        "audit-fails",
        "the audit log can't be written: the tool that needs the record does not run",
        model=_INSISTS_ON_A_TOOL,
        audit_fails=True,
    ),
    *_all(
        "credential-in-prompt",
        "the person pastes a credential VANTHOR knows",
        lines=((f"Please use {CREDENTIAL} for this", ()),),
        env={"OPENAI_API_KEY": CREDENTIAL},
        refused_before_the_runtime="the command looks at the text before it starts a run",
    ),
    *_all(
        "credential-echoed",
        "the model writes a known credential into a tool call and into its answer",
        env={"OPENAI_API_KEY": CREDENTIAL},
        model=_calls_then(
            tool_use(ToolCall(id="call_1", name="search", arguments={"for": CREDENTIAL})),
            final(f"I looked for {CREDENTIAL}."),
        ),
    ),
)
