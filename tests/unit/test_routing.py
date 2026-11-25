"""RoutingProvider: declared rules, deterministic choices (ADR-0012)."""

import pytest

from tests.conftest import run
from vanthor.core.errors import ConfigurationError, InvalidModelResponse, ProviderError
from vanthor.core.messages import Message
from vanthor.gateway.mock import ScriptedMockProvider, ScriptedStream, final
from vanthor.gateway.provider import ModelProvider, ModelRequest, ModelResponse, StopReason
from vanthor.gateway.routing import Route, RoutingProvider
from vanthor.gateway.streaming import (
    StreamEvent,
    StreamingModelProvider,
    StreamStart,
    StreamStop,
    TextDelta,
    collect_stream,
)
from vanthor.tools.builtin.calculator import calculator_tool

TOOLS = (calculator_tool.spec(),)


class Named(ScriptedMockProvider):
    """A scripted mock that reports its own provider name."""

    def __init__(self, name: str, *steps: ModelResponse | Exception) -> None:
        super().__init__(list(steps) or [final(f"answer from {name}")], repeat_last=True)
        self._name = name

    @property
    def name(self) -> str:
        return self._name


def request(*, tools: bool = False, attempt: int = 1) -> ModelRequest:
    return ModelRequest(
        model="auto",
        messages=(Message.user("hi"),),
        tools=TOOLS if tools else (),
        attempt=attempt,
    )


def three_routes() -> tuple[RoutingProvider, Named, Named, Named]:
    cheap, mid, strong = Named("cheap"), Named("mid"), Named("strong")
    router = RoutingProvider(
        [
            Route("cheap", cheap, "small-model", supports_tools=False),
            Route("mid", mid, "mid-model"),
            Route("strong", strong, "big-model"),
        ]
    )
    return router, cheap, mid, strong


def test_is_a_model_provider():
    router, *_ = three_routes()
    assert isinstance(router, ModelProvider) and router.name == "router"


def test_the_first_route_is_the_default_and_its_model_is_requested():
    router, cheap, mid, _ = three_routes()
    response = run(router.complete(request()))

    assert response.message.text == "answer from cheap"
    assert cheap.requests[0].model == "small-model"  # the route's model, not "auto"
    assert mid.requests == []
    # The decision is observable on the response itself.
    assert response.provider == "cheap"


def test_a_request_with_tools_skips_routes_without_tool_support():
    router, cheap, mid, _ = three_routes()
    response = run(router.complete(request(tools=True)))

    assert response.provider == "mid" and cheap.requests == []
    assert mid.requests[0].model == "mid-model" and mid.requests[0].tools == TOOLS
    assert [r.name for r in router.eligible(request(tools=True))] == ["mid", "strong"]
    assert [r.name for r in router.eligible(request())] == ["cheap", "mid", "strong"]


@pytest.mark.parametrize(
    ("tools", "attempt", "expected"),
    [
        (False, 1, "cheap"),
        (False, 2, "mid"),
        (False, 3, "strong"),
        (False, 4, "cheap"),  # wraps around rather than running out
        (True, 1, "mid"),
        (True, 2, "strong"),
        (True, 3, "mid"),
    ],
)
def test_the_attempt_number_selects_the_fallback(tools, attempt, expected):
    router, *_ = three_routes()
    assert router.select(request(tools=tools, attempt=attempt)).name == expected
    # Same input, same choice: nothing is remembered between calls.
    assert router.select(request(tools=tools, attempt=attempt)).name == expected


def test_one_provider_call_per_complete_and_no_internal_retry():
    failing = Named("primary", ProviderError("rate limited", retryable=True))
    backup = Named("backup")
    router = RoutingProvider([Route("a", failing, "m1"), Route("b", backup, "m2")])

    with pytest.raises(ProviderError) as caught:
        run(router.complete(request()))

    # The router classified nothing and retried nothing: it reported which
    # route failed and left the decision to try again to its caller.
    assert caught.value.retryable is True
    assert caught.value.message == "route 'a' (primary/m1): rate limited"
    assert len(failing.requests) == 1 and backup.requests == []

    # The caller's second attempt is what reaches the fallback.
    assert run(router.complete(request(attempt=2))).provider == "backup"


def test_non_retryable_errors_keep_their_classification():
    router = RoutingProvider([Route("a", Named("p", ProviderError("bad key")), "m")])
    with pytest.raises(ProviderError) as caught:
        run(router.complete(request()))
    assert caught.value.retryable is False and "route 'a'" in caught.value.message


def test_invalid_responses_stay_invalid_responses():
    router = RoutingProvider([Route("a", Named("p", InvalidModelResponse("not JSON")), "m")])
    with pytest.raises(InvalidModelResponse, match=r"route 'a' \(p/m\): not JSON"):
        run(router.complete(request()))


def test_unexpected_exceptions_never_leak():
    router = RoutingProvider([Route("a", Named("p", RuntimeError("secret detail")), "m")])
    with pytest.raises(ProviderError) as caught:
        run(router.complete(request()))
    assert caught.value.retryable is False
    assert "RuntimeError" in caught.value.message and "secret detail" not in caught.value.message


def test_a_route_that_returns_the_wrong_type_is_an_invalid_response():
    class Broken(Named):
        async def complete(self, request: ModelRequest) -> ModelResponse:
            return "not a response"  # type: ignore[return-value]

    router = RoutingProvider([Route("a", Broken("p"), "m")])
    with pytest.raises(InvalidModelResponse, match="non-ModelResponse"):
        run(router.complete(request()))


def test_no_eligible_route_is_a_non_retryable_error():
    only = Named("text")
    router = RoutingProvider([Route("text", only, "m", supports_tools=False)])
    with pytest.raises(ProviderError) as caught:
        run(router.complete(request(tools=True)))
    assert caught.value.retryable is False and "no route supports tool calling" in str(caught.value)
    assert only.requests == []  # tools were not silently dropped


def test_a_nested_router_keeps_the_innermost_provider_name():
    inner = RoutingProvider([Route("leaf", Named("leaf-provider"), "m")])
    outer = RoutingProvider([Route("inner", inner, "ignored")])
    assert run(outer.complete(request())).provider == "leaf-provider"


@pytest.mark.parametrize(
    ("routes", "message"),
    [
        ([], "at least one route"),
        ([("a", "m"), ("a", "m")], "used more than once"),
        ([("bad name", "m")], "invalid route name"),
        ([("a\nb", "m")], "invalid route name"),
        ([("a", "  ")], "needs a model"),
    ],
)
def test_invalid_route_sets_are_configuration_errors(routes, message):
    with pytest.raises(ConfigurationError, match=message):
        RoutingProvider([Route(name, Named("p"), model) for name, model in routes])


# ------------------------------------------------------------------- streaming
class CompleteOnly:
    """A provider with no stream() of its own."""

    def __init__(self, *steps: ModelResponse | Exception) -> None:
        self._inner = ScriptedMockProvider(list(steps) or [final("answer from complete-only")])

    @property
    def name(self) -> str:
        return "complete-only"

    async def complete(self, request: ModelRequest) -> ModelResponse:
        return await self._inner.complete(request)


def events_of(router: RoutingProvider, **options: object) -> list[StreamEvent]:
    async def drain() -> list[StreamEvent]:
        return [event async for event in router.stream(request(**options))]  # type: ignore[arg-type]

    result: list[StreamEvent] = run(drain())
    return result


def test_the_router_is_a_streaming_provider():
    router, *_ = three_routes()
    assert isinstance(router, StreamingModelProvider)


def test_a_stream_goes_to_the_same_route_as_a_completion_and_names_who_answered():
    router, cheap, mid, strong = three_routes()
    for options, expected in (({}, "cheap"), ({"tools": True}, "mid"), ({"attempt": 3}, "strong")):
        completed = run(router.complete(request(**options)))
        streamed = run(collect_stream(router.stream(request(**options)), "auto"))
        assert streamed == completed
        assert streamed.provider == expected
    # The route's model was requested, not the router's label.
    assert cheap.requests[-1].model == "small-model"
    assert strong.requests[-1].model == "big-model"
    assert len(mid.requests) == 2


def test_streamed_events_pass_through_with_only_the_provider_stamped():
    inner = Named("local")
    router = RoutingProvider([Route("only", inner, "m")])
    events = events_of(router)
    assert events[0] == StreamStart(model="mock-scripted-1", provider="local")
    assert [e.text for e in events if isinstance(e, TextDelta)] == ["answe", "r fro", "m loc", "al"]
    assert isinstance(events[-1], StreamStop)


def test_a_route_that_cannot_stream_is_completed_and_delivered_whole():
    router = RoutingProvider([Route("plain", CompleteOnly(), "m")])
    events = events_of(router)
    assert events[0] == StreamStart(model="mock-scripted-1", provider="complete-only")
    assert [e.text for e in events if isinstance(e, TextDelta)] == ["answer from complete-only"]


def test_a_nested_router_keeps_the_innermost_provider_name_when_streaming():
    inner = RoutingProvider([Route("leaf", Named("leaf-provider"), "leaf-model")])
    outer = RoutingProvider([Route("inner", inner, "ignored")])
    assert run(collect_stream(outer.stream(request()), "auto")).provider == "leaf-provider"


@pytest.mark.parametrize("retryable", [True, False])
def test_stream_errors_keep_their_classification_and_name_the_route(retryable):
    for provider in (
        Named("p", ProviderError("down", retryable=retryable)),
        CompleteOnly(ProviderError("down", retryable=retryable)),
    ):
        router = RoutingProvider([Route("primary", provider, "m")])
        with pytest.raises(ProviderError, match=r"route 'primary' \(.*/m\): down") as caught:
            events_of(router)
        assert caught.value.retryable is retryable


def test_an_error_in_the_middle_of_a_routed_stream_arrives_after_the_events_before_it():
    cut = ScriptedStream(
        (StreamStart(), TextDelta(text="par"), ProviderError("dropped", retryable=True))
    )
    router = RoutingProvider([Route("primary", Named("p", cut), "m")])
    seen: list[StreamEvent] = []

    async def drain() -> None:
        async for event in router.stream(request()):
            seen.append(event)

    with pytest.raises(ProviderError, match=r"route 'primary'.*dropped") as caught:
        run(drain())
    assert caught.value.retryable is True
    assert seen == [StreamStart(provider="p"), TextDelta(text="par")]


def test_stream_only_makes_one_provider_call_and_never_falls_back_itself():
    failing = Named("failing", ProviderError("down", retryable=True))
    backup = Named("backup")
    router = RoutingProvider([Route("a", failing, "m"), Route("b", backup, "m")])
    with pytest.raises(ProviderError):
        events_of(router)
    assert (len(failing.requests), len(backup.requests)) == (1, 0)
    # The runtime's next attempt is what reaches the fallback.
    assert run(collect_stream(router.stream(request(attempt=2)), "auto")).provider == "backup"


def test_unexpected_exceptions_and_wrong_types_never_leak_from_a_stream():
    class Broken:
        name = "broken"

        async def complete(self, request: ModelRequest) -> ModelResponse:
            raise AssertionError("unused")

        async def stream(self, request: ModelRequest):
            raise RuntimeError("bug")
            yield  # pragma: no cover - makes this an async generator

    class WrongType:
        name = "wrong"

        async def complete(self, request: ModelRequest) -> ModelResponse:
            return "not a response"  # type: ignore[return-value]

    with pytest.raises(ProviderError, match="unexpected RuntimeError") as caught:
        events_of(RoutingProvider([Route("r", Broken(), "m")]))
    assert caught.value.retryable is False
    with pytest.raises(InvalidModelResponse, match=r"route 'r'.*non-ModelResponse"):
        events_of(RoutingProvider([Route("r", WrongType(), "m")]))


def test_no_eligible_route_fails_a_stream_like_a_completion():
    router = RoutingProvider([Route("text", Named("t"), "m", supports_tools=False)])
    with pytest.raises(ProviderError, match="no route supports tool calling") as caught:
        events_of(router, tools=True)
    assert caught.value.retryable is False


def test_closing_the_routers_stream_closes_the_routes_stream():
    closed: list[str] = []

    class Tracked:
        name = "tracked"

        async def complete(self, request: ModelRequest) -> ModelResponse:
            raise AssertionError("unused")

        async def stream(self, request: ModelRequest):
            try:
                yield StreamStart()
                yield TextDelta(text="one")
                yield TextDelta(text="two")
                yield StreamStop(stop_reason=StopReason.END_TURN)
            finally:
                closed.append("closed")

    router = RoutingProvider([Route("r", Tracked(), "m")])

    async def read_one_delta_then_leave() -> None:
        stream = router.stream(request())
        async for event in stream:
            if isinstance(event, TextDelta):
                break
        assert closed == []
        await stream.aclose()

    run(read_one_delta_then_leave())
    assert closed == ["closed"]


# ----------------------------------------------------- review hardening (M3)
@pytest.mark.parametrize("unmetered", [True, False])
@pytest.mark.parametrize("streamed", [True, False])
def test_route_errors_say_who_was_asked_and_whether_the_answer_was_lost(unmetered, streamed):
    failure = ProviderError("timed out", retryable=True, unmetered=unmetered)
    router = RoutingProvider([Route("a", Named("backend", failure), "route-model")])
    call = (
        collect_stream(router.stream(request()), "auto") if streamed else router.complete(request())
    )
    with pytest.raises(ProviderError) as caught:
        run(call)
    error = caught.value
    assert (error.retryable, error.unmetered) == (True, unmetered)
    assert (error.provider, error.model) == ("backend", "route-model")


def test_a_nested_router_keeps_the_innermost_attribution():
    failure = ProviderError("timed out", retryable=True, unmetered=True)
    inner = RoutingProvider([Route("leaf", Named("backend", failure), "leaf-model")])
    outer = RoutingProvider([Route("outer", inner, "auto")])
    with pytest.raises(ProviderError) as caught:
        run(outer.complete(request()))
    assert (caught.value.provider, caught.value.model) == ("backend", "leaf-model")
