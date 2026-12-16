"""Regression tests for the v0.2 review findings.

Each section is one finding from the independent review of the v0.2
milestone: what a hostile or broken provider could do, and the behavior that
now holds instead.
"""

import asyncio
import io
import json
import socket
import threading
import time
from decimal import Decimal

import pytest
from pydantic import ValidationError

from tests.contract import fake_ollama
from tests.contract.fake_http import Reply, ScriptedHttpServer
from vanthor.cli.main import EXIT_OK, main
from vanthor.core.errors import InvalidModelResponse, InvalidStateTransition, ProviderError
from vanthor.core.messages import MAX_TOKEN_COUNT, Message, ToolCall, Usage
from vanthor.gateway.accounting import ModelPrice, PriceTable
from vanthor.gateway.mock import ScriptedMockProvider, ScriptedStream, final, tool_use
from vanthor.gateway.ollama import OllamaProvider, _Call
from vanthor.gateway.provider import ModelProvider, ModelRequest, ModelResponse, StopReason
from vanthor.gateway.routing import Route, RoutingProvider
from vanthor.gateway.streaming import StreamStart, StreamStop, StreamUsage, TextDelta
from vanthor.observability.events import ConsoleSink, EventBus, MemorySink, render
from vanthor.observability.events import EventType as E
from vanthor.runtime.agent import AgentRuntime
from vanthor.runtime.execution import Execution, ExecutionLimits
from vanthor.runtime.state import ExecutionState as S
from vanthor.security.policy import AllowlistPolicy
from vanthor.tools.builtin import builtin_registry

HUGE = 10**70 + 1
ATTACK = "\x1b]0;PWNED\x07\x1b[2J"
MODEL = "priced-model"


def table(price: str = "3", model: str = MODEL, provider: str | None = None) -> PriceTable:
    return PriceTable(
        prices=(
            ModelPrice(
                model=model,
                provider=provider,
                input_per_million=Decimal(price),
                output_per_million=Decimal(price),
            ),
        )
    )


def runtime_for(
    provider: ModelProvider,
    *,
    prices: PriceTable | None = None,
    limits: ExecutionLimits | None = None,
    stream: bool = False,
    model: str = MODEL,
    sink: MemorySink | None = None,
) -> AgentRuntime:
    return AgentRuntime(
        provider=provider,
        registry=builtin_registry(),
        policy=AllowlistPolicy(["calculator"]),
        model=model,
        limits=limits,
        prices=prices if prices is not None else table(),
        stream=stream,
        events=EventBus([sink] if sink is not None else []),
    )


def answer(text: str = "hi", model: str = MODEL, usage: Usage | None = None) -> ModelResponse:
    return ModelResponse(
        message=Message.assistant(text=text),
        stop_reason=StopReason.END_TURN,
        usage=usage or Usage(input_tokens=10, output_tokens=5),
        model=model,
    )


def assert_ended(execution: Execution, sink: MemorySink, state: S, code: str) -> None:
    """Terminal state, matching code, and the terminal event is the last one."""
    assert (execution.state, execution.error_code) == (state, code)
    assert execution.finished_at is not None
    assert sink.events[-1].type is E.EXECUTION_FAILED
    assert (sink.events[-1].data["state"], sink.events[-1].data["code"]) == (state.value, code)
    assert sink.types().count(E.EXECUTION_FAILED) == 1


# ===================================================== H1: hostile token counts
def test_a_token_count_has_an_upper_bound():
    assert Usage(input_tokens=MAX_TOKEN_COUNT).input_tokens == MAX_TOKEN_COUNT
    for field in ("input_tokens", "output_tokens"):
        with pytest.raises(ValidationError):
            Usage(**{field: MAX_TOKEN_COUNT + 1})
        with pytest.raises(ValidationError):
            StreamUsage(**{field: HUGE})


@pytest.mark.parametrize("stream", [False, True])
@pytest.mark.parametrize("field", ["prompt_eval_count", "eval_count"])
def test_an_absurd_token_count_from_ollama_fails_the_run_cleanly(stream, field):
    # The probe from the review: a count like 10**70 + 1 for a priced model
    # used to raise decimal.Inexact out of run() and leave the record RUNNING.
    with ScriptedHttpServer() as server:
        reply = fake_ollama.text_stream if stream else fake_ollama.text_reply
        server.enqueue(reply("hello", **{field: HUGE}))
        sink = MemorySink()
        runtime = runtime_for(OllamaProvider(base_url=server.url), stream=stream, sink=sink)
        execution = runtime.run_sync("x")

    assert_ended(execution, sink, S.FAILED, InvalidModelResponse.code)
    assert "token count" in (execution.error_message or "")
    assert str(HUGE) not in (execution.error_message or "")
    assert execution.usage.total_tokens == 0
    # The answer was unusable, but something answered: the cost is not "0".
    assert execution.cost.total is None


def test_an_unvalidated_absurd_usage_ends_as_an_accounting_error():
    # A provider that builds its response without validation gets past the
    # bound on Usage. The ledger refuses the call, and the run still ends.
    bad = ModelResponse.model_construct(
        message=Message.assistant(text="hi"),
        stop_reason=StopReason.END_TURN,
        usage=Usage.model_construct(input_tokens=HUGE, output_tokens=1),
        model=MODEL,
        provider=None,
    )
    sink = MemorySink()
    execution = runtime_for(ScriptedMockProvider([bad]), sink=sink).run_sync("x")

    assert_ended(execution, sink, S.FAILED, "accounting_error")
    assert execution.usage == Usage()  # nothing absurd was recorded
    assert execution.cost.total is None  # and the cost is not claimed to be known
    assert execution.usage_summary()["total_tokens"] == 0  # the record is still readable


def test_a_failure_while_pricing_ends_as_an_accounting_error(monkeypatch):
    def broken(self, usages):
        if usages:
            raise ArithmeticError("secret internals")
        return original(self, usages)

    original = PriceTable.cost_of
    monkeypatch.setattr(PriceTable, "cost_of", broken)
    sink = MemorySink()
    execution = runtime_for(ScriptedMockProvider([answer()]), sink=sink).run_sync("x")

    assert_ended(execution, sink, S.FAILED, "accounting_error")
    assert "ArithmeticError" in (execution.error_message or "")
    assert "secret" not in (execution.error_message or "")
    assert execution.cost.total is None
    reported = next(e for e in sink.events if e.type is E.USAGE_REPORTED)
    assert render(reported).endswith("cost unknown")


# =========================================== H1: run() always ends the execution
def test_an_unexpected_exception_in_the_loop_ends_the_run_as_an_internal_error(monkeypatch):
    async def explode(self, execution, cancel):
        raise RuntimeError("secret internals")

    monkeypatch.setattr(AgentRuntime, "_loop", explode)
    sink = MemorySink()
    execution = runtime_for(ScriptedMockProvider([answer()]), sink=sink).run_sync("x")

    assert_ended(execution, sink, S.FAILED, "internal_error")
    assert execution.error_message == "the runtime failed unexpectedly (RuntimeError)"


def test_a_stray_timeout_error_is_an_internal_error_not_the_time_limit(monkeypatch):
    async def explode(self, execution, cancel):
        raise TimeoutError("not the deadline")

    monkeypatch.setattr(AgentRuntime, "_loop", explode)
    sink = MemorySink()
    execution = runtime_for(ScriptedMockProvider([answer()]), sink=sink).run_sync("x")
    assert_ended(execution, sink, S.FAILED, "internal_error")


def test_the_run_still_ends_when_finishing_itself_fails(monkeypatch):
    def explode(self):
        raise RuntimeError("the summary is broken")

    monkeypatch.setattr(Execution, "usage_summary", explode)
    sink = MemorySink()
    runtime = runtime_for(ScriptedMockProvider([ProviderError("down")]), sink=sink)
    execution = runtime.run_sync("x")

    # The original outcome is kept. What must not happen is no outcome at all.
    assert_ended(execution, sink, S.FAILED, ProviderError.code)


def test_a_completed_run_keeps_its_result_when_reporting_fails(monkeypatch):
    def explode(self):
        raise RuntimeError("the summary is broken")

    monkeypatch.setattr(Execution, "usage_summary", explode)
    sink = MemorySink()
    execution = runtime_for(ScriptedMockProvider([answer("done")]), sink=sink).run_sync("x")

    assert (execution.state, execution.result) == (S.COMPLETED, "done")
    assert sink.events[-1].type is E.EXECUTION_COMPLETED
    assert sink.events[-1].data["result"] == "done"


def test_cancelling_the_task_is_still_a_cancellation():
    class Slow:
        name = "slow"

        def __init__(self) -> None:
            self.started = asyncio.Event()

        async def complete(self, request: ModelRequest) -> ModelResponse:
            self.started.set()
            await asyncio.sleep(30)
            raise AssertionError("unreachable")

    sink = MemorySink()
    provider = Slow()
    runtime = runtime_for(provider, sink=sink)

    async def scenario() -> None:
        task = asyncio.create_task(runtime.run("x"))
        # Cancelled while the model call is in flight: the provider says
        # when that is, and no pause stands in for it (Phase 1, B12).
        await asyncio.wait_for(provider.started.wait(), 10)
        task.cancel()
        with pytest.raises(asyncio.CancelledError):
            await task

    asyncio.run(scenario())
    assert sink.events[-1].data["state"] == "cancelled"
    assert sink.types().count(E.EXECUTION_FAILED) == 1


def test_the_run_ends_even_if_the_state_machine_refuses(monkeypatch):
    async def explode(self, execution, cancel):
        raise RuntimeError("boom")

    monkeypatch.setattr(AgentRuntime, "_loop", explode)
    sink = MemorySink()
    runtime = runtime_for(ScriptedMockProvider([answer()]), sink=sink)

    original = Execution.transition

    def refuse_endings(self, target):
        if target is S.RUNNING:
            return original(self, target)
        raise InvalidStateTransition("no")

    monkeypatch.setattr(Execution, "transition", refuse_endings)
    execution = runtime.run_sync("x")
    assert_ended(execution, sink, S.FAILED, "internal_error")


def test_an_accounting_failure_while_recording_a_lost_call_fails_the_run(monkeypatch):
    original = PriceTable.cost_of

    def broken(self, usages):
        if usages:
            raise ArithmeticError("boom")
        return original(self, usages)

    monkeypatch.setattr(PriceTable, "cost_of", broken)
    lost = ProviderError("timed out", retryable=True, unmetered=True)
    sink = MemorySink()
    execution = runtime_for(ScriptedMockProvider([lost, answer()]), sink=sink).run_sync("x")
    assert_ended(execution, sink, S.FAILED, "accounting_error")
    assert execution.cost.total is None


def test_an_accounting_failure_does_not_turn_a_timeout_into_something_else(monkeypatch):
    original = PriceTable.cost_of

    def broken(self, usages):
        if usages:
            raise ArithmeticError("boom")
        return original(self, usages)

    class Slow:
        name = "slow"

        async def complete(self, request: ModelRequest) -> ModelResponse:
            await asyncio.sleep(30)
            raise AssertionError("unreachable")

    monkeypatch.setattr(PriceTable, "cost_of", broken)
    sink = MemorySink()
    runtime = runtime_for(Slow(), limits=ExecutionLimits(timeout_seconds=0.05), sink=sink)
    execution = runtime.run_sync("x")
    assert_ended(execution, sink, S.TIMED_OUT, "timeout")
    assert execution.cost.total is None


# ============================================= M1: untrusted text on a terminal
def test_a_hostile_tool_name_and_answer_reach_no_terminal_unsanitized():
    # The probe from the review, with a console sink as the CLI wires it.
    console = io.StringIO()
    provider = ScriptedMockProvider(
        [
            tool_use(ToolCall(id="c1", name=f"{ATTACK}calc", arguments={"a": ATTACK})),
            final(f"done {ATTACK}"),
        ]
    )
    runtime = AgentRuntime(
        provider=provider,
        registry=builtin_registry(),
        policy=AllowlistPolicy(["calculator"]),
        events=EventBus([ConsoleSink(console, live_text=True)]),
        stream=True,
    )
    execution = runtime.run_sync("x")

    shown = console.getvalue()
    assert execution.state is S.COMPLETED
    assert "\x1b" not in shown and "\x07" not in shown
    assert "[AGENT] Tool requested:" in shown and "PWNED" in shown  # visible, but inert
    assert "[TOOL] Rejected (unknown_tool)" in shown
    # The record keeps the model's text as it was. Only display is sanitized.
    assert execution.result == f"done {ATTACK}"


def cli_with_answer(monkeypatch, text: str, *flags: str) -> tuple[int, str, str]:
    with ScriptedHttpServer() as server:
        reply = fake_ollama.text_stream if "--stream" in flags else fake_ollama.text_reply
        server.enqueue(reply(text))
        monkeypatch.setenv("VANTHOR_OLLAMA_BASE_URL", server.url)
        out, err = io.StringIO(), io.StringIO()
        code = main(
            ["run", "x", "--provider", "ollama", "--model", "llama3.2", *flags],
            stdout=out,
            stderr=err,
        )
    return code, out.getvalue(), err.getvalue()


@pytest.mark.parametrize("flags", [(), ("--quiet",), ("--stream",), ("--stream", "--quiet")])
def test_the_cli_never_prints_control_characters_from_the_final_answer(monkeypatch, flags):
    code, out, err = cli_with_answer(monkeypatch, f"line one\n\tline two {ATTACK}", *flags)
    assert code == EXIT_OK
    assert "\x1b" not in out + err and "\x07" not in out + err
    # Newlines and tabs are part of an answer. Everything else is replaced.
    assert out.endswith("VANTHOR: line one\n\tline two  ]0;PWNED  [2J\n")


def test_json_output_keeps_the_answer_exact_and_escaped(monkeypatch):
    code, out, _ = cli_with_answer(monkeypatch, f"done {ATTACK}", "--json")
    assert code == EXIT_OK
    assert "\x1b" not in out  # escaped by JSON, not sent
    assert json.loads(out)["result"] == f"done {ATTACK}"


def test_a_failed_run_prints_no_control_characters_either(monkeypatch):
    with ScriptedHttpServer() as server:
        server.enqueue(fake_ollama.text_reply("x", done_reason=ATTACK))
        monkeypatch.setenv("VANTHOR_OLLAMA_BASE_URL", server.url)
        out, err = io.StringIO(), io.StringIO()
        main(["run", "x", "--provider", "ollama", "--model", "m"], stdout=out, stderr=err)
    assert "invalid_model_response" in out.getvalue()
    assert "\x1b" not in out.getvalue() + err.getvalue()


def test_the_default_demo_output_is_byte_identical():
    out, err = io.StringIO(), io.StringIO()
    assert main(["run", "Calculate 25 multiplied by 17", "--quiet"], stdout=out, stderr=err) == 0
    assert (out.getvalue(), err.getvalue()) == ("VANTHOR: The result is 425.\n", "")


# ================================== M2: a stopped run does not wait for a socket
def ollama_workers() -> list[threading.Thread]:
    return [t for t in threading.enumerate() if t.name == "vanthor-ollama-http"]


def wait_for_workers_to_end(seconds: float = 3) -> bool:
    deadline = time.monotonic() + seconds
    while ollama_workers() and time.monotonic() < deadline:
        time.sleep(0.01)
    return not ollama_workers()


@pytest.mark.parametrize("stream", [False, True])
def test_run_sync_returns_promptly_after_a_timeout_during_a_blocked_read(stream):
    # The probe from the review: the server sends the start of an answer (or
    # nothing) and goes silent. The provider timeout is far away, so only the
    # execution's own limit can end this. run_sync used to return only when
    # the worker's socket timed out, because asyncio.run waits for the default
    # executor's threads.
    with ScriptedHttpServer() as server:
        if stream:
            lines = fake_ollama.text_lines("hello ")
            server.enqueue(fake_ollama.ndjson_reply(*lines, hang_after_parts=True))
        else:
            server.enqueue(Reply(hang=True))
        provider = OllamaProvider(base_url=server.url, timeout_seconds=30)
        sink = MemorySink()
        runtime = runtime_for(
            provider, limits=ExecutionLimits(timeout_seconds=0.3), stream=stream, sink=sink
        )
        started = time.monotonic()
        execution = runtime.run_sync("x")
        elapsed = time.monotonic() - started

        assert_ended(execution, sink, S.TIMED_OUT, "timeout")
        assert elapsed < 5
        # Not merely abandoned: the read was ended, so the thread is gone long
        # before the 30 s socket timeout (and before the fake server lets go).
        assert wait_for_workers_to_end()


def test_cancelling_a_blocked_complete_ends_the_call():
    with ScriptedHttpServer() as server:
        server.enqueue(Reply(hang=True))
        provider = OllamaProvider(base_url=server.url, timeout_seconds=30)
        request = ModelRequest(model="m", messages=(Message.user("hi"),))

        async def scenario() -> None:
            with pytest.raises(TimeoutError):
                async with asyncio.timeout(0.2):
                    await provider.complete(request)

        started = time.monotonic()
        asyncio.run(scenario())
        assert time.monotonic() - started < 5
        assert wait_for_workers_to_end()


def test_the_default_executor_is_never_used_for_ollama_io(monkeypatch):
    def forbidden(*args: object, **kwargs: object) -> None:
        raise AssertionError("blocking I/O must not go to the event loop's default executor")

    monkeypatch.setattr(asyncio, "to_thread", forbidden)
    monkeypatch.setattr(asyncio.BaseEventLoop, "run_in_executor", forbidden)
    with ScriptedHttpServer() as server:
        server.enqueue(fake_ollama.text_reply("one"), fake_ollama.text_stream("t", "wo"))
        provider = OllamaProvider(base_url=server.url)
        first = runtime_for(provider).run_sync("x")
        second = runtime_for(provider, stream=True).run_sync("x")
    assert (first.result, second.result) == ("one", "two")


def test_a_call_ended_before_it_connected_never_sends_anything():
    call = _Call()
    call.abort()
    with ScriptedHttpServer() as server:
        probe = socket.create_connection(("127.0.0.1", int(server.url.rsplit(":", 1)[1])))
        with probe:
            assert call.attach(probe) is False
    call.abort()  # ending a call twice, or one with no socket, is harmless


def test_https_is_spoken_to_an_https_url_and_a_tls_failure_is_a_provider_error():
    # The fake server speaks plain HTTP, so the TLS handshake fails. Nothing
    # was sent, so nothing can have been spent.
    with ScriptedHttpServer() as server:
        provider = OllamaProvider(base_url=server.url.replace("http://", "https://"))
        with pytest.raises(ProviderError, match="connection to ollama") as caught:
            asyncio.run(provider.complete(ModelRequest(model="m", messages=(Message.user("x"),))))
        assert server.requests == []
    assert (caught.value.retryable, caught.value.unmetered) == (True, False)


# ===================================== M3: a call with no usage is not a free call
CUT = ProviderError("connection dropped", retryable=True)


def test_a_cut_stream_with_no_usage_makes_a_priced_run_unknown_and_trips_max_cost():
    # The probe from the review, both scripts.
    start = StreamStart(model=MODEL)
    alone = [ScriptedStream((start, TextDelta(text="The answer is "), CUT))]
    retried = [ScriptedStream((start, CUT)), answer("ok")]
    limits = ExecutionLimits(max_cost=Decimal("1"))

    first = runtime_for(ScriptedMockProvider(alone), stream=True, limits=limits).run_sync("x")
    assert (first.state, first.error_code) == (S.FAILED, ProviderError.code)
    assert first.cost.total is None
    assert first.cost.unknown[0].unknown_reason == "usage_missing"

    provider = ScriptedMockProvider(retried)
    second = runtime_for(provider, stream=True, limits=limits).run_sync("x")
    # The cut attempt is not forgotten: with a cost limit set, a run whose
    # cost can't be known is stopped. Since ADR-0024, decision 47, it is
    # stopped BEFORE the retry: the cut call may have been billed, and the
    # retry would be a second billed call under a limit that lost count.
    # (Until then the retry was sent, answered, and the run stopped after.)
    assert (second.state, second.error_code) == (S.BUDGET_EXHAUSTED, "cost_unknown")
    assert second.cost.total is None
    assert (second.model_calls, second.ledger.by_model()[0].unmetered_calls) == (0, 1)
    assert len(provider.requests) == 1


def test_a_free_model_stays_free_through_a_cut_stream():
    script = [ScriptedStream((StreamStart(model=MODEL), CUT)), answer("ok")]
    limits = ExecutionLimits(max_cost=Decimal("0"))
    execution = runtime_for(
        ScriptedMockProvider(script), prices=table("0"), stream=True, limits=limits
    ).run_sync("x")
    assert (execution.state, execution.cost.total) == (S.COMPLETED, Decimal(0))


@pytest.mark.parametrize("stream", [False, True])
def test_a_lost_answer_is_unmetered_and_a_refused_call_is_not(stream):
    lost = ProviderError("timed out", retryable=True, unmetered=True)
    refused = ProviderError("connection refused", retryable=True)

    after_lost = runtime_for(ScriptedMockProvider([lost, answer()]), stream=stream).run_sync("x")
    assert after_lost.state is S.COMPLETED
    assert after_lost.cost.total is None
    assert after_lost.ledger.by_model()[0].unmetered_calls == 1

    after_refused = runtime_for(ScriptedMockProvider([refused, answer()]), stream=stream).run_sync(
        "x"
    )
    assert after_refused.cost.total == Decimal("0.000045")
    assert after_refused.ledger.by_model()[0].unmetered_calls == 0


def test_a_timed_out_ollama_call_is_unmetered_and_a_refused_one_is_not():
    with ScriptedHttpServer() as server:
        server.enqueue(Reply(hang=True), fake_ollama.text_reply("ok"))
        provider = OllamaProvider(base_url=server.url, timeout_seconds=0.3)
        execution = runtime_for(provider).run_sync("x")
    assert execution.state is S.COMPLETED
    assert execution.cost.total is None  # the first attempt may have run

    with ScriptedHttpServer() as server:
        server.enqueue(fake_ollama.error_reply(503), fake_ollama.text_reply("ok"))
        execution = runtime_for(OllamaProvider(base_url=server.url)).run_sync("x")
    assert execution.state is S.COMPLETED
    assert execution.cost.total == Decimal("0.000084")  # 28 tokens at 3 per million


def test_a_run_stopped_during_a_call_reports_its_cost_as_unknown():
    with ScriptedHttpServer() as server:
        server.enqueue(Reply(hang=True))
        provider = OllamaProvider(base_url=server.url, timeout_seconds=30)
        execution = runtime_for(provider, limits=ExecutionLimits(timeout_seconds=0.2)).run_sync("x")
    assert execution.state is S.TIMED_OUT
    assert execution.cost.total is None
    assert execution.model_calls == 0


def test_an_unusable_answer_is_unmetered():
    with ScriptedHttpServer() as server:
        server.enqueue(Reply(body=b"not json"))
        execution = runtime_for(OllamaProvider(base_url=server.url)).run_sync("x")
    assert execution.error_code == InvalidModelResponse.code
    assert execution.cost.total is None


def test_a_lost_call_behind_a_router_is_priced_as_the_route_not_the_router():
    # Under "router/auto" the lost call would have no price at all and would
    # make even an all-free configuration report an unknown cost.
    lost = ProviderError("timed out", retryable=True, unmetered=True)
    backend = ScriptedMockProvider([lost, answer("ok", model="local-model")])
    router = RoutingProvider([Route("local", backend, "local-model")])

    free = runtime_for(router, prices=table("0", "local-model"), model="auto").run_sync("x")
    assert free.state is S.COMPLETED
    assert [(e.provider, e.model) for e in free.ledger.by_model()] == [("mock", "local-model")]
    assert free.cost.total == Decimal(0)

    backend = ScriptedMockProvider([lost, answer("ok", model="local-model")])
    router = RoutingProvider([Route("local", backend, "local-model")])
    paid = runtime_for(router, prices=table("3", "local-model"), model="auto").run_sync("x")
    assert paid.cost.total is None
    assert paid.cost.unknown[0].unknown_reason == "usage_missing"


# ======================= L1: the server does not choose the price it is charged at
@pytest.mark.parametrize("stream", [False, True])
def test_a_server_cannot_claim_to_be_a_free_model(stream):
    prices = PriceTable(
        prices=(
            ModelPrice(model="paid", input_per_million=Decimal(3), output_per_million=Decimal(3)),
            ModelPrice(model="free", input_per_million=Decimal(0), output_per_million=Decimal(0)),
        )
    )
    with ScriptedHttpServer() as server:
        reply = fake_ollama.text_stream if stream else fake_ollama.text_reply
        server.enqueue(reply("hello", model="free"))
        runtime = runtime_for(
            OllamaProvider(base_url=server.url), prices=prices, model="paid", stream=stream
        )
        execution = runtime.run_sync("x")

    assert [entry.model for entry in execution.ledger.by_model()] == ["paid"]
    assert execution.cost.total == Decimal("0.000084")


# =============================== L5: a stream with no text and no calls is no answer
def test_a_stream_with_neither_text_nor_tool_calls_fails_the_run():
    empty = ScriptedStream((StreamStart(model=MODEL), StreamStop(stop_reason=StopReason.END_TURN)))
    sink = MemorySink()
    execution = runtime_for(ScriptedMockProvider([empty]), stream=True, sink=sink).run_sync("x")
    assert_ended(execution, sink, S.FAILED, InvalidModelResponse.code)
    assert execution.model_calls == 1
