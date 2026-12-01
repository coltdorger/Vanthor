"""Deterministic mock providers.

They let the whole harness be tested end to end with no network, no API key
and no cost, and they produce identical output on every run.

* :class:`ArithmeticMockProvider` behaves like a tiny tool-using model: it
  recognizes simple arithmetic objectives, asks for the ``calculator`` tool,
  then phrases the tool result as an answer. It can also use the earlier
  conversation it is shown: "What was the previous result?" is answered from
  history, and "that" stands for the previous result ("Now multiply that by
  2"). That is how resuming a stored session is demonstrated and tested with
  no model (ADR-0016).
  And it can use reference data: when the request carries retrieved project
  knowledge (ADR-0017) and the objective is not arithmetic, it answers by
  quoting the line of the best-ranked excerpt that shares the most words
  with the objective, and names the source. It only ever quotes: nothing in
  an excerpt changes what it does. That is how retrieval across processes is
  demonstrated and tested with no model.
* :class:`ScriptedMockProvider` replays a fixed list of responses or errors,
  which is how tests and CLI scenarios exercise failure paths precisely.

Both also stream (ADR-0013). A streamed answer is the ``complete()`` answer
cut into fixed-size pieces, so the chunking is the same on every run and a
piece boundary regularly falls inside a word or inside a JSON token, which is
what a consumer has to cope with from a real model.
"""

from __future__ import annotations

import asyncio
import json
import re
from collections.abc import AsyncIterator, Sequence
from dataclasses import dataclass

from vanthor.core.errors import ProviderError
from vanthor.core.messages import Message, Role, ToolCall, ToolResult, Usage
from vanthor.gateway.provider import ModelRequest, ModelResponse, StopReason
from vanthor.gateway.streaming import StreamAccumulator, StreamEvent, replay_as_stream

# Small enough that even "The result is 425." arrives in several pieces.
MOCK_STREAM_CHUNK_CHARS = 5

_OPERATIONS: dict[str, str] = {
    "plus": "add",
    "added to": "add",
    "+": "add",
    "minus": "subtract",
    "-": "subtract",
    "multiplied by": "multiply",
    "times": "multiply",
    "x": "multiply",
    "*": "multiply",
    "divided by": "divide",
    "/": "divide",
    "to the power of": "power",
    "^": "power",
    "modulo": "modulo",
    "mod": "modulo",
}
_NUMBER = r"-?\d+(?:\.\d+)?"
_OP_PATTERN = "|".join(re.escape(k) for k in sorted(_OPERATIONS, key=len, reverse=True))
_ARITHMETIC = re.compile(rf"({_NUMBER})\s*({_OP_PATTERN})\s*({_NUMBER})", re.IGNORECASE)
# "that plus 5", "multiply that by 2", "it times 3": the previous result, then an operation.
_ON_PREVIOUS = re.compile(rf"\b(?:that|it)\s*({_OP_PATTERN}|by)\s*({_NUMBER})", re.IGNORECASE)
_VERBS: dict[str, str] = {
    "add": "add",
    "subtract": "subtract",
    "multiply": "multiply",
    "divide": "divide",
}
_VERB = re.compile(rf"\b({'|'.join(_VERBS)})\b", re.IGNORECASE)
_RECALL = re.compile(r"\b(?:previous|last|earlier)\s+(?:result|answer)\b", re.IGNORECASE)
# The mock's own way of stating a result, which is what it looks for in history.
_STATED_RESULT = re.compile(rf"The (?:previous )?result (?:is|was) ({_NUMBER})\.")
NO_EARLIER_RESULT = "I have no earlier result in this conversation."
# One excerpt of retrieved reference data, as the context builder writes it
# (vanthor.context.builder.render_excerpt). tests/unit/test_mock_provider.py
# renders one with the real function, so the two can't drift apart unnoticed.
_EXCERPT = re.compile(
    r"<<<VANTHOR_REFERENCE (\d+) ([0-9a-f]+) \| source: (.*?) \| document: \S+ "
    r"\| chunk: (\d+)>>>\n"
    r"(.*?)\n<<<END_VANTHOR_REFERENCE \1 \2>>>",
    re.DOTALL,
)
_MAX_QUOTE_CHARS = 300
# Delegation (ADR-0021). "Ask NAME to ..." is handed to the agent NAME when
# the request offers a ``delegate`` tool, and a request that carries what a
# delegated task answered is answered by quoting that. Several such parts
# joined by "and also" ("Ask A to ... and also ask B to ...") are handed
# over in one turn, one call each (slice 2: parallel children), and are
# answered by quoting each. Like everything in this provider it is a fixed
# rule: nothing in a result changes what it does.
_ALSO = re.compile(r"\s+and\s+also\s+(?=ask\s)", re.IGNORECASE)
_DELEGATE = re.compile(
    r"\bask\s+([A-Za-z0-9][A-Za-z0-9._-]{0,63})\s+to\s+(.+)", re.IGNORECASE | re.DOTALL
)
_DELEGATED = re.compile(
    r"<<<VANTHOR_DELEGATED (\d+) ([0-9a-f]+) \| agent: (\S+) \| task: (\S+) "
    r"\| status: (\w+)[^\n]*>>>\n"
    r"(.*?)<<<END_VANTHOR_DELEGATED \1 \2>>>",
    re.DOTALL,
)
# The answer is what is between the ANSWER delimiters that carry the
# block's own number and token, and nothing else.
_DELEGATED_ANSWER = (
    "<<<VANTHOR_DELEGATED_ANSWER {0} {1}>>>\n(.*?)\n<<<END_VANTHOR_DELEGATED_ANSWER {0} {1}>>>"
)
# Verification (ADR-0021, section 17). An objective that begins with these
# words is the harness asking for a check of the work shown before it. The
# mock checks by three fixed rules, on the answer alone: it accepts an
# answer in the mock's own way of stating a result or of quoting, rejects
# the mock's own "I can only handle simple arithmetic" (which answers
# nothing), and is unsure about everything else, also about work with no
# answer. tests/unit/test_mock_provider.py holds these words against the
# real objective (``memory.verification``), which this package can't import.
VERIFICATION_OPENING = "VERIFICATION TASK."
_ACCEPTABLE = re.compile(
    r"^(?:The (?:previous )?result (?:is|was) |According to |Agent \S+ answered)"
)
_NO_ANSWER = "I can only handle simple arithmetic in mock mode"


# Where a check's frame states the token its verdict line must carry: in the
# harness's words above the first delimiter, never inside a text.
_VERDICT_TOKEN = re.compile(r"Your verdict token is ([0-9a-f]{16})\.")


def _verdict_on_delegated(messages: Sequence[Message]) -> str:
    """The mock's check of the first piece of work it is shown. Its last
    line carries the token the frame states, as a real verifier's must."""
    for message in messages:
        if message.role is not Role.USER or not message.text:
            continue
        block = _DELEGATED.search(message.text)
        if block is None:
            continue
        stated = _VERDICT_TOKEN.search(message.text[: block.start()])
        line = "VERDICT: " if stated is None else f"VERDICT {stated.group(1)}: "
        number, token, agent, _task, _status, body = block.groups()
        if f"<<<VANTHOR_DELEGATED_DIFF {number} {token}>>>" in body:
            # A change to files (a diff the harness made). The mock reads
            # no code: it can't tell, and says so in the form a check must.
            return f"I am the mock and do not judge the change of agent {agent}.\n{line}unsure"
        answer = re.search(_DELEGATED_ANSWER.format(number, token), body, re.DOTALL)
        if answer is None:
            return f"Agent {agent} gave no answer to check.\n{line}unsure"
        text = answer.group(1).strip()
        if text.startswith(_NO_ANSWER):
            return f"Agent {agent} did not do what was asked.\n{line}rejected"
        if _ACCEPTABLE.match(text):
            return f"Agent {agent} answered what was asked.\n{line}accepted"
        return f"I can't tell whether agent {agent} did what was asked.\n{line}unsure"
    return "There is no work to check.\nVERDICT: unsure"


_DELEGATED_VERDICT = (
    r"<<<VANTHOR_DELEGATED_VERDICT {0} {1} \| checked by agent: (\S+) \| task: \S+ "
    r"\| verdict: ([^>\n]*)>>>"
)


def _estimate_tokens(request: ModelRequest) -> int:
    """A crude, deterministic token estimate (roughly 4 characters per token)."""
    chars = len(request.system or "")
    for message in request.messages:
        chars += len(message.text or "")
        chars += sum(len(json.dumps(c.arguments)) + len(c.name) for c in message.tool_calls)
        chars += sum(len(r.content) for r in message.tool_results)
    return max(1, chars // 4)


def _parse_number(raw: str) -> int | float:
    return float(raw) if "." in raw else int(raw)


def _previous_result(messages: Sequence[Message]) -> int | float | None:
    """The latest result stated in the conversation before the current objective."""
    last_user = max(
        (index for index, message in enumerate(messages) if message.role is Role.USER),
        default=0,
    )
    for message in reversed(messages[:last_user]):
        if message.role is Role.ASSISTANT and message.text:
            found = _STATED_RESULT.search(message.text)
            if found is not None:
                return _parse_number(found.group(1))
    return None


def _answer_from_reference(messages: Sequence[Message], objective: str) -> str | None:
    """Quote the best line of the first (best-ranked) excerpt, or None without one."""
    for message in messages:
        if message.role is not Role.USER or not message.text:
            continue
        excerpt = _EXCERPT.search(message.text)
        if excerpt is None:
            continue
        _, _, source, chunk, body = excerpt.groups()
        wanted = set(re.findall(r"\w+", objective.lower()))
        lines = [line.strip() for line in body.splitlines() if line.strip()]
        if not lines:
            continue
        # max() keeps the first of several equally good lines.
        best = max(lines, key=lambda line: len(wanted & set(re.findall(r"\w+", line.lower()))))
        return f"According to {source} (chunk {chunk}): {best[:_MAX_QUOTE_CHARS]}"
    return None


# A conflict, as the harness wrote it on a result's first delimiter line
# (ADR-0021, section 18). The mock says that it saw the mark and chooses
# nothing, which is all a fixed rule can do with a disagreement.
_DELEGATED_CONFLICT = re.compile(r"\| conflict: (\d+) \(([a-z ]+)\)>>>$")


def _answer_from_delegated(messages: Sequence[Message]) -> str | None:
    """What the delegated tasks answered, each quoted, in the order they
    are shown, or None without any."""
    for message in messages:
        if message.role is not Role.USER or not message.text:
            continue
        said: list[str] = []
        for block in _DELEGATED.finditer(message.text):
            number, token, agent, task, status, body = block.groups()
            answer = re.search(_DELEGATED_ANSWER.format(number, token), body, re.DOTALL)
            said.append(
                f"Agent {agent} gave no answer (task {task} is {status})."
                if answer is None
                else f"Agent {agent} answered (task {task}): {answer.group(1)[:_MAX_QUOTE_CHARS]}"
            )
            # The verdict of a check, as the harness wrote it on the
            # delimiter line (section 17). Said after the answer, and
            # nothing else is done with it.
            checked = re.search(_DELEGATED_VERDICT.format(number, token), body)
            if checked is not None and answer is not None:
                said[-1] += f" [checked by agent {checked.group(1)}: {checked.group(2)}]"
            conflict = _DELEGATED_CONFLICT.search(block.group(0).split("\n", 1)[0])
            if conflict is not None and answer is not None:
                said[-1] += (
                    f" [marked as conflict {conflict.group(1)}: {conflict.group(2)}. "
                    "I have not chosen between them]"
                )
        if said:
            return " ".join(said)
    return None


def _operation_on_previous(objective: str) -> tuple[str, int | float] | None:
    """``(operation, operand)`` when the objective applies one to "that"."""
    match = _ON_PREVIOUS.search(objective)
    if match is None:
        return None
    word, operand = match.group(1).lower(), _parse_number(match.group(2))
    if word != "by":
        return _OPERATIONS[word], operand
    # "multiply that by 2": the verb names the operation.
    verb = _VERB.search(objective)
    return None if verb is None else (_VERBS[verb.group(1).lower()], operand)


class ArithmeticMockProvider:
    """A rule-based stand-in for a tool-using model."""

    def __init__(self, model: str = "mock-arithmetic-1") -> None:
        self._model = model
        self._call_counter = 0

    @property
    def name(self) -> str:
        return "mock"

    async def complete(self, request: ModelRequest) -> ModelResponse:
        usage_in = _estimate_tokens(request)
        last = request.messages[-1] if request.messages else None

        # Second turn: a tool result is in context, so phrase the answer.
        if last is not None and last.role is Role.TOOL:
            return self._answer_from_results(last.tool_results, usage_in)

        objective = next(
            (m.text for m in reversed(request.messages) if m.role is Role.USER and m.text), ""
        )
        if objective.startswith(VERIFICATION_OPENING):
            return self._final(_verdict_on_delegated(request.messages), usage_in)
        handing = _DELEGATE.search(objective)
        if handing is not None and any(t.name == "delegate" for t in request.tools):
            # What was delegated has been answered: say so, and stop. If
            # not, hand it over, once.
            if (answered := _answer_from_delegated(request.messages)) is not None:
                return self._final(answered, usage_in)
            calls: list[ToolCall] = []
            for part in _ALSO.split(objective[handing.start() :]):
                piece = _DELEGATE.match(part.strip())
                if piece is None:
                    continue
                self._call_counter += 1
                calls.append(
                    ToolCall(
                        id=f"mock_call_{self._call_counter}",
                        name="delegate",
                        arguments={"agent": piece.group(1), "task": piece.group(2).strip()},
                    )
                )
            return ModelResponse(
                message=Message.assistant(tool_calls=tuple(calls)),
                stop_reason=StopReason.TOOL_USE,
                usage=Usage(input_tokens=usage_in, output_tokens=12),
                model=self._model,
            )
        match = _ARITHMETIC.search(objective)
        tool_available = any(t.name == "calculator" for t in request.tools)
        arguments: dict[str, str | int | float] | None = None
        if match is not None:
            a, op_word, b = match.groups()
            arguments = {
                "operation": _OPERATIONS[op_word.lower()],
                "a": _parse_number(a),
                "b": _parse_number(b),
            }
        elif (on_previous := _operation_on_previous(objective)) is not None:
            # "that" is whatever the earlier conversation ended with. Without
            # earlier conversation in context there is nothing to work on.
            previous = _previous_result(request.messages)
            if previous is None:
                return self._final(NO_EARLIER_RESULT, usage_in)
            arguments = {"operation": on_previous[0], "a": previous, "b": on_previous[1]}
        elif _RECALL.search(objective):
            previous = _previous_result(request.messages)
            if previous is None:
                return self._final(NO_EARLIER_RESULT, usage_in)
            return self._final(f"The previous result was {previous}.", usage_in)
        if arguments is None and (quoted := _answer_from_reference(request.messages, objective)):
            return self._final(quoted, usage_in)
        if arguments is None or not tool_available:
            text = (
                "I can only handle simple arithmetic in mock mode, for example "
                "'Calculate 25 multiplied by 17'."
            )
            return self._final(text, usage_in)

        self._call_counter += 1
        call = ToolCall(
            id=f"mock_call_{self._call_counter}", name="calculator", arguments=arguments
        )
        return ModelResponse(
            message=Message.assistant(tool_calls=(call,)),
            stop_reason=StopReason.TOOL_USE,
            usage=Usage(input_tokens=usage_in, output_tokens=12),
            model=self._model,
        )

    async def stream(self, request: ModelRequest) -> AsyncIterator[StreamEvent]:
        response = await self.complete(request)
        for event in replay_as_stream(response, chunk_chars=MOCK_STREAM_CHUNK_CHARS):
            yield event

    def _answer_from_results(self, results: Sequence[ToolResult], usage_in: int) -> ModelResponse:
        result = results[0]
        delegated: object = None
        if not result.is_error:
            try:
                delegated = json.loads(result.content)
            except ValueError:
                delegated = None
        if isinstance(delegated, dict) and delegated.get("delegated") is True:
            text = (
                f"I handed this to agent {delegated.get('agent')} as task "
                f"{delegated.get('task')}. Its answer is not available yet."
            )
        elif result.is_error:
            text = f"I could not complete the calculation: {result.content}"
        else:
            try:
                value = json.loads(result.content).get("result")
            except (ValueError, AttributeError):
                value = result.content
            text = f"The result is {value}."
        return self._final(text, usage_in)

    def _final(self, text: str, usage_in: int) -> ModelResponse:
        return ModelResponse(
            message=Message.assistant(text=text),
            stop_reason=StopReason.END_TURN,
            usage=Usage(input_tokens=usage_in, output_tokens=max(1, len(text) // 4)),
            model=self._model,
        )


@dataclass(frozen=True)
class ScriptedStream:
    """A script step written as raw stream events.

    This is how a test describes a stream that a well-behaved provider would
    never produce: one that is cut off, out of order, or carries broken
    tool-call JSON. An exception in the sequence is raised at that point, as a
    connection that drops mid-stream would.
    """

    events: tuple[StreamEvent | Exception, ...]


ScriptStep = ModelResponse | Exception | ScriptedStream


class ScriptedMockProvider:
    """Replays a fixed script of responses and/or exceptions, in order.

    With ``repeat_last=True`` the final step repeats forever, which is how
    tests simulate a model stuck in a tool-calling loop.

    ``complete()`` and ``stream()`` consume the same script, one step per
    call. A :class:`ModelResponse` step is streamed in fixed-size pieces, and
    a :class:`ScriptedStream` step is accumulated when ``complete()`` gets it.

    ``delay_seconds`` makes every step take that long to arrive, like a model
    that is thinking. It is what makes a run long enough to interrupt.
    """

    def __init__(
        self,
        steps: Sequence[ScriptStep],
        *,
        repeat_last: bool = False,
        model: str = "mock-scripted-1",
        delay_seconds: float = 0.0,
    ) -> None:
        if not steps:
            raise ValueError("a script needs at least one step")
        if delay_seconds < 0:
            raise ValueError("delay_seconds must not be negative")
        self._delay = delay_seconds
        self._steps = list(steps)
        self._repeat_last = repeat_last
        self._model = model
        self.requests: list[ModelRequest] = []

    @property
    def name(self) -> str:
        return "mock"

    def append(self, step: ScriptStep) -> None:
        """Add a step to the end of the script, for tests that build it as they go."""
        self._steps.append(step)

    def _next_step(self, request: ModelRequest) -> ScriptStep:
        self.requests.append(request)
        index = len(self.requests) - 1
        if index >= len(self._steps):
            if not self._repeat_last:
                raise ProviderError("mock script exhausted", retryable=False)
            index = len(self._steps) - 1
        return self._steps[index]

    async def complete(self, request: ModelRequest) -> ModelResponse:
        step = self._next_step(request)
        if self._delay:
            await asyncio.sleep(self._delay)
        if isinstance(step, Exception):
            raise step
        if isinstance(step, ScriptedStream):
            accumulator = StreamAccumulator(request.model)
            for item in step.events:
                if isinstance(item, Exception):
                    raise item
                accumulator.add(item)
            return accumulator.result()
        return step

    async def stream(self, request: ModelRequest) -> AsyncIterator[StreamEvent]:
        step = self._next_step(request)
        if self._delay:
            await asyncio.sleep(self._delay)
        if isinstance(step, Exception):
            raise step
        if isinstance(step, ScriptedStream):
            for item in step.events:
                if isinstance(item, Exception):
                    raise item
                yield item
            return
        for event in replay_as_stream(step, chunk_chars=MOCK_STREAM_CHUNK_CHARS):
            yield event


def tool_use(*calls: ToolCall, text: str | None = None) -> ModelResponse:
    """Build a scripted response that requests tools."""
    return ModelResponse(
        message=Message.assistant(text=text, tool_calls=tuple(calls)),
        stop_reason=StopReason.TOOL_USE,
        usage=Usage(input_tokens=10, output_tokens=10),
        model="mock-scripted-1",
    )


def final(text: str) -> ModelResponse:
    """Build a scripted final answer."""
    return ModelResponse(
        message=Message.assistant(text=text),
        stop_reason=StopReason.END_TURN,
        usage=Usage(input_tokens=10, output_tokens=5),
        model="mock-scripted-1",
    )
