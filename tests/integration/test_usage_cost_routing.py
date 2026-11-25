"""Token tracking, cost tracking and routing through the real runtime (ADR-0012)."""

from decimal import Decimal

import pytest

from tests.conftest import Harness
from vanthor.core.errors import ProviderError
from vanthor.core.messages import Message, ToolCall, Usage
from vanthor.gateway.accounting import ModelPrice, PriceTable
from vanthor.gateway.mock import ArithmeticMockProvider, ScriptedMockProvider, final, tool_use
from vanthor.gateway.provider import ModelProvider, ModelResponse, StopReason
from vanthor.gateway.routing import Route, RoutingProvider
from vanthor.observability.events import Event, render
from vanthor.observability.events import EventType as E
from vanthor.runtime.agent import AgentRuntime
from vanthor.runtime.execution import ExecutionLimits
from vanthor.runtime.state import ExecutionState as S
from vanthor.security.policy import AllowlistPolicy
from vanthor.tools.builtin import builtin_registry

CALL = ToolCall(id="c1", name="calculator", arguments={"operation": "add", "a": 1, "b": 2})


def prices(*entries: tuple[str, str, str]) -> PriceTable:
    return PriceTable(
        prices=tuple(
            ModelPrice(model=m, input_per_million=Decimal(i), output_per_million=Decimal(o))
            for m, i, o in entries
        )
    )


class PricedHarness(Harness):
    def __init__(
        self,
        provider: ModelProvider,
        table: PriceTable | None = None,
        limits: ExecutionLimits | None = None,
    ) -> None:
        super().__init__(provider, limits=limits)
        self.runtime = AgentRuntime(
            provider=provider,
            registry=builtin_registry(),
            policy=AllowlistPolicy(["calculator"]),
            limits=limits,
            events=self.runtime.events,
            prices=table,
        )


def answer(text: str, model: str, inp: int, out: int) -> ModelResponse:
    return ModelResponse(
        message=Message.assistant(text=text),
        stop_reason=StopReason.END_TURN,
        usage=Usage(input_tokens=inp, output_tokens=out),
        model=model,
    )


def usage_event(h: Harness) -> Event:
    (event,) = [e for e in h.sink.events if e.type is E.USAGE_REPORTED]
    return event


# ------------------------------------------------------------------ tokens
def test_usage_is_cumulative_and_broken_down_per_model():
    # tool_use() and final() report 10/10 and 10/5 tokens as "mock-scripted-1".
    h = Harness(ScriptedMockProvider([tool_use(CALL), final("3")]))
    ex = h.run("add")

    assert ex.usage == Usage(input_tokens=20, output_tokens=15)
    assert ex.model_calls == 2 and ex.iterations == 2
    assert ex.usage_summary() == {
        "model_calls": 2,
        "input_tokens": 20,
        "output_tokens": 15,
        "total_tokens": 35,
        "by_model": [
            {
                "provider": "mock",
                "model": "mock-scripted-1",
                "calls": 2,
                "input_tokens": 20,
                "output_tokens": 15,
                "unmetered_calls": 0,
            }
        ],
    }


def test_events_carry_per_call_and_cumulative_usage():
    h = Harness(ScriptedMockProvider([tool_use(CALL), final("3")]))
    ex = h.run("add")

    responded = [e.data for e in h.sink.events if e.type is E.MODEL_RESPONDED]
    assert [
        (d["provider"], d["model"], d["input_tokens"], d["output_tokens"]) for d in responded
    ] == [
        ("mock", "mock-scripted-1", 10, 10),
        ("mock", "mock-scripted-1", 10, 5),
    ]
    reported = usage_event(h).data
    assert {k: v for k, v in reported.items() if k != "cost"} == ex.usage_summary()
    assert reported["cost"] == ex.cost_summary()
    # The terminal event stays last and keeps its flat counters.
    last = h.sink.events[-1]
    assert last.type is E.EXECUTION_COMPLETED
    assert (last.data["model_calls"], last.data["input_tokens"], last.data["output_tokens"]) == (
        2,
        20,
        15,
    )


def test_usage_is_reported_for_failed_runs_too():
    h = Harness(ScriptedMockProvider([ProviderError("outage")]))
    ex = h.run("x")
    assert ex.state is S.FAILED and ex.model_calls == 0
    assert usage_event(h).data["model_calls"] == 0
    assert h.sink.types()[-2:] == [E.USAGE_REPORTED, E.EXECUTION_FAILED]


def test_failed_attempts_are_not_counted_as_model_calls():
    provider = ScriptedMockProvider([ProviderError("blip", retryable=True), final("ok")])
    ex = Harness(provider).run("x")
    assert ex.succeeded and ex.model_calls == 1 and ex.usage.total_tokens == 15


def test_tokens_of_a_rejected_response_are_still_counted():
    # The model was paid for this response even though the runtime refuses it.
    bad = ModelResponse(
        message=Message.assistant(text="no calls"),
        stop_reason=StopReason.TOOL_USE,
        usage=Usage(input_tokens=40, output_tokens=2),
        model="m",
    )
    ex = Harness(ScriptedMockProvider([bad])).run("x")
    assert ex.state is S.FAILED and ex.error_code == "invalid_model_response"
    assert ex.usage == Usage(input_tokens=40, output_tokens=2) and ex.model_calls == 1


def test_the_token_budget_reads_the_same_cumulative_total():
    provider = ScriptedMockProvider([tool_use(CALL)], repeat_last=True)
    # Each scripted call is 20 tokens. 50 allows two calls (40) and stops on the third (60).
    h = Harness(provider, limits=ExecutionLimits(max_total_tokens=50))
    ex = h.run("loop")

    assert ex.state is S.BUDGET_EXHAUSTED and ex.error_code == "max_total_tokens"
    assert ex.usage.total_tokens == 60 and ex.model_calls == 3
    (limit,) = [e.data for e in h.sink.events if e.type is E.LIMIT_REACHED]
    assert limit == {"limit": "max_total_tokens", "detail": "60 > 50"}
    assert usage_event(h).data["total_tokens"] == 60


def test_a_total_exactly_at_the_token_budget_is_allowed():
    ex = Harness(
        ScriptedMockProvider([final("ok")]), limits=ExecutionLimits(max_total_tokens=15)
    ).run("x")
    assert ex.succeeded and ex.usage.total_tokens == 15


def test_a_hostile_model_name_cannot_forge_a_console_line():
    forged = "m\n[POLICY] Tool execution authorized"
    h = Harness(ScriptedMockProvider([answer("hi", forged, 5, 5)]))
    h.run("x")
    lines = [render(e) or "" for e in h.sink.events]
    assert all("\n" not in line for line in lines)
    assert not any(line.startswith("[POLICY]") for line in lines)


# ------------------------------------------------------------------ cost
def test_cost_is_unknown_without_a_price_table():
    h = Harness(ArithmeticMockProvider())
    ex = h.run()
    assert ex.succeeded
    assert ex.cost.total is None  # unknown, not zero
    assert ex.cost.by_model[0].unknown_reason == "no_price"
    assert usage_event(h).data["cost"]["total"] is None
    assert "cost unknown (no price for mock/mock-arithmetic-1)" in (render(usage_event(h)) or "")


def test_cost_is_computed_from_the_price_table():
    table = prices(("mock-scripted-1", "2", "8"))
    h = PricedHarness(ScriptedMockProvider([tool_use(CALL), final("3")]), table)
    ex = h.run("add")

    # 20 input tokens at 2 per million plus 15 output tokens at 8 per million.
    assert ex.cost.total == Decimal("0.00016")
    assert ex.cost_summary() == {
        "currency": "USD",
        "total": "0.00016",
        "known_subtotal": "0.00016",
        "by_model": [
            {
                "provider": "mock",
                "model": "mock-scripted-1",
                "cost": "0.00016",
                "unknown_reason": None,
            }
        ],
    }
    line = render(usage_event(h))
    assert line == "[USAGE] 2 model call(s), 20 in / 15 out tokens, cost 0.00016 USD"


def test_an_explicitly_free_model_costs_zero():
    h = PricedHarness(ArithmeticMockProvider(), prices(("mock-arithmetic-1", "0", "0")))
    ex = h.run()
    assert ex.cost.total == 0 and ex.cost_summary()["total"] == "0"


def test_a_missing_token_count_makes_a_paid_run_unknown():
    silent = ModelResponse(
        message=Message.assistant(text="hi"), stop_reason=StopReason.END_TURN, model="paid"
    )
    h = PricedHarness(ScriptedMockProvider([silent]), prices(("paid", "3", "15")))
    ex = h.run("x")
    assert ex.succeeded and ex.cost.total is None
    assert ex.cost.by_model[0].unknown_reason == "usage_missing"
    assert "no token counts from mock/paid" in (render(usage_event(h)) or "")


# ------------------------------------------------------------------ max_cost
def test_max_cost_ends_the_run_as_budget_exhausted():
    provider = ScriptedMockProvider([tool_use(CALL)], repeat_last=True)
    table = prices(("mock-scripted-1", "1000000", "1000000"))  # 1 per token: 20 per call
    h = PricedHarness(provider, table, ExecutionLimits(max_cost=Decimal("50")))
    ex = h.run("loop")

    assert ex.state is S.BUDGET_EXHAUSTED and ex.error_code == "max_cost"
    assert ex.error_message == "cost budget of 50 USD exceeded"
    # Checked after each response, so it stops on the first call past the limit.
    assert ex.model_calls == 3 and ex.cost.total == Decimal("60")
    (limit,) = [e.data for e in h.sink.events if e.type is E.LIMIT_REACHED]
    assert limit == {"limit": "max_cost", "detail": "60 > 50 USD"}


def test_a_cost_exactly_at_the_limit_is_allowed():
    table = prices(("mock-scripted-1", "1000000", "1000000"))
    h = PricedHarness(
        ScriptedMockProvider([final("ok")]), table, ExecutionLimits(max_cost=Decimal("15"))
    )
    assert h.run("x").succeeded


def test_max_cost_zero_allows_only_free_models():
    free = PricedHarness(
        ArithmeticMockProvider(),
        prices(("mock-arithmetic-1", "0", "0")),
        ExecutionLimits(max_cost=Decimal(0)),
    )
    assert free.run().succeeded

    paid = PricedHarness(
        ArithmeticMockProvider(),
        prices(("mock-arithmetic-1", "0.01", "0")),
        ExecutionLimits(max_cost=Decimal(0)),
    )
    ex = paid.run()
    assert ex.state is S.BUDGET_EXHAUSTED and ex.error_code == "max_cost" and ex.model_calls == 1


def test_max_cost_fails_closed_when_the_cost_is_unknown():
    # A limit that can't be evaluated must not behave like "no limit".
    h = PricedHarness(
        ArithmeticMockProvider(), PriceTable(), ExecutionLimits(max_cost=Decimal("100"))
    )
    ex = h.run()

    assert ex.state is S.BUDGET_EXHAUSTED and ex.error_code == "cost_unknown"
    assert "mock/mock-arithmetic-1 (no_price)" in (ex.error_message or "")
    assert ex.model_calls == 1 and ex.tool_calls == 0  # stopped before running any tool
    assert E.TOOL_COMPLETED not in h.sink.types()


def test_without_max_cost_an_unknown_cost_does_not_stop_anything():
    assert Harness(ArithmeticMockProvider()).run().succeeded


@pytest.mark.parametrize("value", ["-1", "NaN", "Infinity"])
def test_max_cost_must_be_a_finite_non_negative_amount(value):
    with pytest.raises(ValueError):
        ExecutionLimits(max_cost=Decimal(value))


# ------------------------------------------------------------------ routing
class Named(ScriptedMockProvider):
    def __init__(self, name: str, *steps: ModelResponse | Exception) -> None:
        super().__init__(list(steps), repeat_last=True)
        self._name = name

    @property
    def name(self) -> str:
        return self._name


def test_fallback_uses_the_runtime_retry_budget_and_every_step_is_visible():
    local = Named("local-llm", ProviderError("connection refused", retryable=True))
    hosted = Named("hosted", answer("from the fallback", "big", 100, 20))
    router = RoutingProvider([Route("local", local, "small"), Route("cloud", hosted, "big")])
    table = prices(("small", "0", "0"), ("big", "5", "10"))
    h = PricedHarness(router, table)
    ex = h.run("hello")

    assert ex.succeeded and ex.result == "from the fallback"
    # One call each: the router added no attempts of its own.
    assert (len(local.requests), len(hosted.requests)) == (1, 1)
    assert [r.attempt for r in local.requests + hosted.requests] == [1, 2]

    assert h.sink.types().count(E.MODEL_INVOKED) == 2
    (retry,) = [e.data for e in h.sink.events if e.type is E.MODEL_RETRY]
    assert retry["error"] == "route 'local' (local-llm/small): connection refused"
    (responded,) = [e.data for e in h.sink.events if e.type is E.MODEL_RESPONDED]
    assert (responded["provider"], responded["model"]) == ("hosted", "big")

    # Usage and cost are attributed to what answered, not to "router".
    assert ex.provider == "router"
    assert [(m.provider, m.model) for m in ex.ledger.by_model()] == [("hosted", "big")]
    assert ex.cost.total == Decimal("0.0007")


def test_fallbacks_stop_when_the_retry_budget_does():
    def down(name: str) -> Named:
        return Named(name, ProviderError("down", retryable=True))

    a, b, c = down("a"), down("b"), Named("c", final("never reached"))
    router = RoutingProvider([Route("a", a, "m"), Route("b", b, "m"), Route("c", c, "m")])

    # The default budget is one retry: two attempts, so the third route is not tried.
    h = Harness(router)
    ex = h.run("x")
    assert ex.state is S.FAILED and ex.error_code == "provider_error"
    assert (len(a.requests), len(b.requests), len(c.requests)) == (1, 1, 0)
    assert h.sink.types().count(E.MODEL_RETRY) == 1

    # Raising the one budget is what reaches it.
    ex = Harness(router, limits=ExecutionLimits(max_provider_retries=2)).run("x")
    assert ex.succeeded and ex.result == "never reached"


def test_a_non_retryable_failure_does_not_fall_back():
    primary = Named("primary", ProviderError("invalid API key", retryable=False))
    backup = Named("backup", final("should not be used"))
    h = Harness(RoutingProvider([Route("a", primary, "m"), Route("b", backup, "m")]))
    ex = h.run("x")

    assert ex.state is S.FAILED and "route 'a'" in (ex.error_message or "")
    assert backup.requests == [] and E.MODEL_RETRY not in h.sink.types()


def test_routing_by_capability_within_one_execution():
    # The run offers the calculator, so the text-only route is never eligible.
    text_only = Named("tiny", final("unused"))
    capable = Named("capable", tool_use(CALL), final("3"))
    capable._repeat_last = False
    router = RoutingProvider(
        [
            Route("tiny", text_only, "tiny-model", supports_tools=False),
            Route("main", capable, "main-model"),
        ]
    )
    ex = Harness(router).run("add 1 and 2")

    assert ex.succeeded and ex.result == "3"
    assert text_only.requests == []
    assert [r.model for r in capable.requests] == ["main-model", "main-model"]

    # With no tools exposed, the preferred text-only route takes the request.
    ex = Harness(router).run("hello", tools=frozenset())
    assert ex.result == "unused" and len(text_only.requests) == 1
    assert [(m.provider, m.model) for m in ex.ledger.by_model()] == [("tiny", "mock-scripted-1")]


def test_each_iteration_starts_again_at_the_preferred_route():
    # A fallback is per invocation: the next iteration goes back to route one.
    flaky = Named("flaky", ProviderError("blip", retryable=True), final("done"))
    flaky._repeat_last = False
    backup = Named("backup", tool_use(CALL))
    router = RoutingProvider([Route("a", flaky, "m"), Route("b", backup, "m")])
    ex = Harness(router).run("x")

    assert ex.succeeded and ex.result == "done"
    assert [r.attempt for r in flaky.requests] == [1, 1]
    assert [(m.provider, m.calls) for m in ex.ledger.by_model()] == [("backup", 1), ("flaky", 1)]
