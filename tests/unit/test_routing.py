"""RoutingProvider: declared rules, deterministic choices (ADR-0012)."""

import pytest

from tests.conftest import run
from vanthor.core.errors import ConfigurationError, InvalidModelResponse, ProviderError
from vanthor.core.messages import Message
from vanthor.gateway.mock import ScriptedMockProvider, final
from vanthor.gateway.provider import ModelProvider, ModelRequest, ModelResponse
from vanthor.gateway.routing import Route, RoutingProvider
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
