"""Routes by purpose: named chains (ADR-0024, section 13, slice 3).

A chain is the router of ADR-0012 with a name. These tests are about what
the name adds: one provider per chain out of one file, a label on what a
chain returns, and a bound on the wait for the first event of a stream.
"""

from __future__ import annotations

import asyncio
import json
import time
from collections.abc import AsyncIterator
from pathlib import Path

import pytest

from tests.conftest import run
from tests.contract.fake_http import Reply, ScriptedHttpServer
from tests.contract.fake_ollama import text_stream
from vanthor.config.settings import Settings, env_name
from vanthor.core.errors import ConfigurationError, ProviderError
from vanthor.core.messages import Message, Usage
from vanthor.gateway.accounting import MIXED_ROUTE, ModelUsage, UsageLedger, merged_route
from vanthor.gateway.factory import (
    MAX_CHAINS,
    ROUTER_MODEL_LABEL,
    ProviderConfig,
    RouteConfig,
    build_provider,
    is_provider_name,
    load_chain,
    load_routes,
    load_routes_file,
    provider_name,
)
from vanthor.gateway.mock import ScriptedMockProvider, ScriptedStream, final
from vanthor.gateway.ollama import OllamaProvider
from vanthor.gateway.provider import ModelRequest, ModelResponse, StopReason
from vanthor.gateway.routing import (
    CHAIN_PREFIX,
    Route,
    RoutingProvider,
    candidate_models,
    chain_of,
    is_chain_name,
)
from vanthor.gateway.streaming import (
    StreamEvent,
    StreamStart,
    StreamStop,
    TextDelta,
    collect_stream,
)
from vanthor.memory.agents import AgentConfig

BOTH = {
    "routes": [{"name": "plain", "provider": "mock"}],
    "chains": {
        "chat": [
            {"name": "fast", "provider": "mock", "model": "chat-model"},
            {"name": "backup", "provider": "mock", "model": "chat-backup"},
        ],
        "work": [{"name": "ergo", "provider": "mock", "model": "work-model"}],
    },
}


def write(tmp_path: Path, content: object) -> Path:
    path = tmp_path / "routes.json"
    path.write_text(json.dumps(content), encoding="utf-8")
    return path


def request(*, attempt: int = 1) -> ModelRequest:
    return ModelRequest(model="auto", messages=(Message.user("hi"),), attempt=attempt)


class Named(ScriptedMockProvider):
    """A scripted mock that reports its own provider name."""

    def __init__(self, name: str, *steps: ModelResponse | Exception | ScriptedStream) -> None:
        super().__init__(list(steps) or [final(f"answer from {name}")], repeat_last=True)
        self._name = name

    @property
    def name(self) -> str:
        return self._name


class Silent:
    """A provider whose stream is open and says nothing, like a host that
    accepted a request and then went away. ``closed`` says that its stream
    was told to stop, which is what releases a connection."""

    def __init__(self, name: str = "silent") -> None:
        self._name = name
        self.started = 0
        self.closed = 0

    @property
    def name(self) -> str:
        return self._name

    async def complete(self, request: ModelRequest) -> ModelResponse:
        await asyncio.Event().wait()
        raise AssertionError("unreachable")

    async def stream(self, request: ModelRequest) -> AsyncIterator[StreamEvent]:
        self.started += 1
        try:
            await asyncio.Event().wait()
            yield StreamStart()  # pragma: no cover - never reached
        finally:
            self.closed += 1


class SlowAfterStart:
    """Answers at once with a first event, then takes its time."""

    name = "slow"

    def __init__(self, pause: float) -> None:
        self._pause = pause

    async def complete(self, request: ModelRequest) -> ModelResponse:
        return final("whole")

    async def stream(self, request: ModelRequest) -> AsyncIterator[StreamEvent]:
        yield StreamStart(model="slow-model")
        await asyncio.sleep(self._pause)
        yield TextDelta(text="late but whole")
        yield StreamStop(stop_reason=StopReason.END_TURN)


class WholeOnly:
    """A provider that can't stream, and is slow to answer."""

    name = "whole"

    def __init__(self, pause: float) -> None:
        self._pause = pause

    async def complete(self, request: ModelRequest) -> ModelResponse:
        await asyncio.sleep(self._pause)
        return final("arrived whole")


# ================================================================ the file
def test_one_file_gives_a_provider_per_chain_and_the_unnamed_router(tmp_path):
    path = write(tmp_path, BOTH)
    file = load_routes_file(path)
    assert sorted(file.chains) == ["chat", "work"] and len(file.routes) == 1
    assert load_routes(path) == file.routes

    built = {}
    for name in ("route_chat", "route_work", "router"):
        settings = Settings(provider=name, routes_file=path)
        config = settings.provider_config()
        assert config.resolved_model() == ROUTER_MODEL_LABEL
        built[name] = build_provider(config)
    for name, provider in built.items():
        assert isinstance(provider, RoutingProvider) and provider.name == name
    chat, work, plain = built["route_chat"], built["route_work"], built["router"]
    assert [(r.name, r.model) for r in chat.routes] == [
        ("fast", "chat-model"),
        ("backup", "chat-backup"),
    ]
    assert [(r.name, r.model) for r in work.routes] == [("ergo", "work-model")]
    assert [r.name for r in plain.routes] == ["plain"]
    assert (chat.chain, work.chain, plain.chain) == ("chat", "work", None)
    # What may answer, for the price check before a run (ADR-0018).
    assert candidate_models(chat, "auto") == (("mock", "chat-model"), ("mock", "chat-backup"))


def test_with_no_chain_in_the_file_nothing_changes(tmp_path):
    """The file of before ADR-0024 reads as before, and its router labels
    nothing and bounds nothing."""
    path = write(tmp_path, {"routes": [{"name": "only", "provider": "mock"}]})
    assert load_routes_file(path).chains == {}
    settings = Settings(provider="router", routes_file=path)
    assert settings.provider_config().first_event_seconds is None
    router = build_provider(settings.provider_config())
    assert isinstance(router, RoutingProvider)
    assert (router.name, router.chain, router.first_event_seconds) == ("router", None, None)
    response = run(router.complete(request()))
    assert response.route is None and response.provider == "mock"
    assert "route" not in ModelUsage(provider="mock", model="m").model_dump()
    events = run(_collected(router.stream(request())))
    assert isinstance(events[0], StreamStart) and events[0].route is None


def test_a_chain_that_is_not_in_the_file_is_named_with_the_ones_that_are(tmp_path):
    path = write(tmp_path, BOTH)
    with pytest.raises(ConfigurationError, match=r"no chain 'caht' \(it has chat, work\)"):
        load_chain(path, "caht")
    with pytest.raises(ConfigurationError, match="no chain 'caht'"):
        Settings(provider="route_caht", routes_file=path).provider_config()
    only_routes = write(tmp_path, {"routes": [{"provider": "mock"}]})
    with pytest.raises(ConfigurationError, match=r"\(it has no chains\)"):
        load_chain(only_routes, "chat")


def test_a_file_with_only_chains_has_no_unnamed_router(tmp_path):
    path = write(tmp_path, {"chains": {"chat": [{"provider": "mock"}]}})
    assert load_routes(path) == ()
    with pytest.raises(ConfigurationError, match="provider 'router' needs routes"):
        build_provider(Settings(provider="router", routes_file=path).provider_config())
    assert isinstance(
        build_provider(Settings(provider="route_chat", routes_file=path).provider_config()),
        RoutingProvider,
    )


@pytest.mark.parametrize(
    "content",
    [
        {},
        {"routes": [], "chains": {}},
        {"chains": {"chat": []}},
        {"chains": {"Chat": [{"provider": "mock"}]}},
        {"chains": {"my-chat": [{"provider": "mock"}]}},
        {"chains": {"": [{"provider": "mock"}]}},
        {"chains": {"a" * 27: [{"provider": "mock"}]}},
        {"chains": {"chat": [{"provider": "mock", "fallback": True}]}},
        {"chains": [{"provider": "mock"}]},
        {"chains": {f"c{n}": [{"provider": "mock"}] for n in range(MAX_CHAINS + 1)}},
    ],
)
def test_a_malformed_routes_file_is_refused_when_it_is_read(tmp_path, content):
    with pytest.raises(ConfigurationError, match="invalid routes file"):
        load_routes_file(write(tmp_path, content))


@pytest.mark.parametrize("inner", ["route_work", "router", "route_chat"])
def test_a_chain_inside_a_chain_is_refused(tmp_path, inner):
    content = {
        "chains": {
            "chat": [{"name": "nested", "provider": inner}],
            "work": [{"provider": "mock"}],
        },
        "routes": [{"provider": "mock"}],
    }
    path = write(tmp_path, content)
    with pytest.raises(ConfigurationError, match="a chain can't contain a chain"):
        build_provider(Settings(provider="route_chat", routes_file=path).provider_config())
    # And the unnamed router can't contain one either.
    nested = write(tmp_path, {"routes": [{"provider": inner}], "chains": content["chains"]})
    with pytest.raises(ConfigurationError, match="a chain can't contain a chain"):
        build_provider(Settings(provider="router", routes_file=nested).provider_config())


def test_a_chain_without_routes_can_not_be_built():
    with pytest.raises(ConfigurationError, match="needs the chain 'chat'"):
        build_provider(ProviderConfig(provider="route_chat"))
    with pytest.raises(ConfigurationError, match="unknown provider 'route_'"):
        build_provider(ProviderConfig(provider="route_"))


# ================================================================ names
def test_a_chain_is_the_provider_route_and_its_name():
    assert CHAIN_PREFIX == "route_"
    assert chain_of("route_chat") == "chat" and chain_of("route_work_2") == "work_2"
    for name in ("router", "route", "route_", "route_Chat", "route_a-b", "mock", "xroute_chat"):
        assert chain_of(name) is None, name
    assert is_chain_name("a" * 26) and not is_chain_name("a" * 27)
    assert is_provider_name("route_chat") and not is_provider_name("route_" + "a" * 27)
    assert provider_name("route_work") == "route_work" and provider_name("mock") == "mock"
    with pytest.raises(ValueError, match="route_NAME for a chain"):
        provider_name("openai")
    with pytest.raises(ConfigurationError, match="invalid chain name"):
        RoutingProvider([Route("a", Named("a"), "m")], chain="Chat")


def test_every_chain_name_fits_the_provider_an_agent_stores():
    """`agents update coder --provider route_work` needs no migration: the
    longest chain name still fits the pattern of an agent's provider."""
    longest = CHAIN_PREFIX + "z" * 26
    assert chain_of(longest) == "z" * 26
    assert AgentConfig(provider=longest).provider == longest
    assert AgentConfig(provider="route_work").provider == "route_work"


# ================================================================ settings
def test_a_chain_as_the_provider_needs_the_routes_file(tmp_path):
    with pytest.raises(ConfigurationError, match="route_chat needs VANTHOR_ROUTES_FILE"):
        Settings.from_env({"VANTHOR_PROVIDER": "route_chat"})
    with pytest.raises(ConfigurationError, match="route_chat needs VANTHOR_ROUTES_FILE"):
        Settings.from_env({"VANTHOR_CHAT_PROVIDER": "route_chat"})
    with pytest.raises(ConfigurationError, match=r"VANTHOR_PROVIDER: .*route_NAME for a chain"):
        Settings.from_env({"VANTHOR_PROVIDER": "route_Chat"})
    with pytest.raises(ConfigurationError, match="VANTHOR_CHAT_PROVIDER"):
        Settings.from_env({"VANTHOR_CHAT_PROVIDER": "openai"})
    path = write(tmp_path, BOTH)
    settings = Settings.from_env(
        {"VANTHOR_PROVIDER": "route_work", "VANTHOR_ROUTES_FILE": str(path)}
    )
    assert [r.name for r in settings.routes()] == ["ergo"]
    # A provider that is neither reads no file at all.
    assert Settings(provider="mock", routes_file=tmp_path / "missing.json").routes() == ()


def test_the_assistant_s_chain_is_a_setting_and_unset_it_is_what_run_uses(tmp_path):
    assert env_name("chat_provider") == "VANTHOR_CHAT_PROVIDER"
    assert env_name("chat_model") == "VANTHOR_CHAT_MODEL"
    plain = Settings.from_env({"VANTHOR_PROVIDER": "ollama", "VANTHOR_MODEL": "llama3.2"})
    assert plain.chat_provider is None and plain.chat_model is None
    assert plain.for_chat() is plain

    path = write(tmp_path, BOTH)
    env = {
        "VANTHOR_PROVIDER": "ollama",
        "VANTHOR_MODEL": "llama3.2",
        "VANTHOR_ROUTES_FILE": str(path),
        "VANTHOR_CHAT_PROVIDER": "route_chat",
    }
    chat = Settings.from_env(env).for_chat()
    # The chain, and not the other provider's model name.
    assert (chat.provider, chat.model) == ("route_chat", None)
    built = build_provider(chat.provider_config())
    assert isinstance(built, RoutingProvider) and built.name == "route_chat"
    assert [r.name for r in built.routes] == ["fast", "backup"]
    # `vanthor run` is untouched by the assistant's settings.
    assert Settings.from_env(env).provider == "ollama"

    only_model = Settings.from_env(
        {"VANTHOR_PROVIDER": "ollama", "VANTHOR_MODEL": "big", "VANTHOR_CHAT_MODEL": "small"}
    ).for_chat()
    assert (only_model.provider, only_model.model) == ("ollama", "small")
    both = Settings.from_env(
        {"VANTHOR_CHAT_PROVIDER": "ollama", "VANTHOR_CHAT_MODEL": "small"}
    ).for_chat()
    assert (both.provider, both.model) == ("ollama", "small")


def test_the_first_event_bound_is_a_setting_that_only_a_chain_is_handed(tmp_path):
    assert env_name("first_event_seconds") == "VANTHOR_FIRST_EVENT_SECONDS"
    assert Settings().first_event_seconds == 10.0
    for bad in ("0", "-1", "601", "nan"):
        with pytest.raises(ConfigurationError, match="VANTHOR_FIRST_EVENT_SECONDS"):
            Settings.from_env({"VANTHOR_FIRST_EVENT_SECONDS": bad})
    path = write(tmp_path, BOTH)
    env = {"VANTHOR_ROUTES_FILE": str(path), "VANTHOR_FIRST_EVENT_SECONDS": "3"}
    chain = Settings.from_env({**env, "VANTHOR_PROVIDER": "route_chat"}).provider_config()
    assert chain.first_event_seconds == 3.0
    built = build_provider(chain)
    assert isinstance(built, RoutingProvider) and built.first_event_seconds == 3.0
    for other in ("router", "mock"):
        config = Settings.from_env({**env, "VANTHOR_PROVIDER": other}).provider_config()
        assert config.first_event_seconds is None, other
    router = build_provider(
        Settings.from_env({**env, "VANTHOR_PROVIDER": "router"}).provider_config()
    )
    assert isinstance(router, RoutingProvider) and router.first_event_seconds is None
    with pytest.raises(ConfigurationError, match="more than 0"):
        RoutingProvider([Route("a", Named("a"), "m")], chain="chat", first_event_seconds=0)


def test_a_route_of_a_chain_is_built_like_a_standalone_provider():
    """A route gets the provider's own settings and none of the chain's."""
    config = ProviderConfig(
        provider="route_chat",
        routes=(RouteConfig(provider="mock", name="fast"),),
        first_event_seconds=2.0,
    )
    chain = build_provider(config)
    assert isinstance(chain, RoutingProvider)
    assert chain.routes[0].provider.name == "mock" and chain.first_event_seconds == 2.0


# ================================================================ the label
def chat_chain(*routes: Route, first_event_seconds: float | None = None) -> RoutingProvider:
    return RoutingProvider(routes, chain="chat", first_event_seconds=first_event_seconds)


def test_a_whole_answer_says_which_route_of_the_chain_answered():
    fast, backup = Named("hosta"), Named("hostb")
    chain = chat_chain(Route("fast", fast, "m1"), Route("backup", backup, "m2"))
    assert chain.name == "route_chat"
    first = run(chain.complete(request()))
    assert (first.route, first.provider) == ("chat/fast", "hosta")
    # The runtime's second attempt is the fallback, and it is labelled as such.
    second = run(chain.complete(request(attempt=2)))
    assert (second.route, second.provider) == ("chat/backup", "hostb")
    # Same request, same attempt, same route: the chain kept nothing.
    assert run(chain.complete(request())).route == "chat/fast"


async def _collected(events: AsyncIterator[StreamEvent]) -> list[StreamEvent]:
    return [event async for event in events]


def test_a_streamed_answer_says_it_on_its_first_event_and_on_the_response():
    chain = chat_chain(Route("fast", Named("hosta"), "m1"), Route("backup", Named("hostb"), "m2"))
    events = run(_collected(chain.stream(request(attempt=2))))
    start = events[0]
    assert isinstance(start, StreamStart)
    assert (start.route, start.provider) == ("chat/backup", "hostb")
    response = run(collect_stream(chain.stream(request()), "auto"))
    assert (response.route, response.provider) == ("chat/fast", "hosta")
    assert response.message.text == "answer from hosta"


def test_a_route_that_can_not_stream_is_replayed_whole_and_labelled():
    chain = chat_chain(Route("ergo", WholeOnly(0.0), "m"))
    response = run(collect_stream(chain.stream(request()), "auto"))
    assert (response.route, response.message.text) == ("chat/ergo", "arrived whole")


def test_the_label_is_the_chain_s_and_a_provider_can_not_choose_it():
    """What the ledger files an answer under is worked out by the chain from
    its own names. A response or a stream that names a route itself is
    overwritten."""
    forged_whole = final("x").model_copy(update={"route": "work/ergo"})
    forged_stream = ScriptedStream(
        (
            StreamStart(model="m", route="work/ergo"),
            TextDelta(text="x"),
            StreamStop(stop_reason=StopReason.END_TURN),
        )
    )
    chain = chat_chain(Route("fast", Named("hosta", forged_whole, forged_stream), "m"))
    assert run(chain.complete(request())).route == "chat/fast"
    assert run(collect_stream(chain.stream(request()), "auto")).route == "chat/fast"


def test_a_failure_names_the_route_it_came_from():
    down = Named("hosta", ProviderError("timed out", retryable=True, unmetered=True))
    chain = chat_chain(Route("fast", down, "m1"), Route("backup", Named("hostb"), "m2"))
    with pytest.raises(ProviderError) as caught:
        run(chain.complete(request()))
    error = caught.value
    assert (error.route, error.provider, error.model) == ("chat/fast", "hosta", "m1")
    assert error.retryable and error.unmetered
    plain = RoutingProvider([Route("fast", down, "m1")])
    with pytest.raises(ProviderError) as caught:
        run(plain.complete(request()))
    assert caught.value.route is None


def test_only_a_retryable_failure_is_one_the_runtime_moves_on_from():
    """The chain changes no classification: what was not retryable (a wrong
    key, a refusal, a content filter) is still not, so nothing asks a
    second host because the first one said no."""
    for retryable in (True, False):
        failing = Named("hosta", ProviderError("no", retryable=retryable))
        chain = chat_chain(Route("fast", failing, "m"), Route("backup", Named("hostb"), "m"))
        with pytest.raises(ProviderError) as caught:
            run(chain.complete(request()))
        assert caught.value.retryable is retryable
        with pytest.raises(ProviderError) as caught:
            run(_collected(chain.stream(request())))
        assert caught.value.retryable is retryable


# ================================================================ the first event
def test_a_route_that_says_nothing_is_left_after_the_bound_with_a_retryable_error():
    silent = Silent("hosta")
    chain = chat_chain(
        Route("fast", silent, "m1"), Route("backup", Named("hostb"), "m2"), first_event_seconds=0.05
    )
    began = time.monotonic()
    with pytest.raises(ProviderError) as caught:
        run(_collected(chain.stream(request())))
    assert time.monotonic() - began < 2.0
    error = caught.value
    assert error.retryable is True and error.unmetered is True
    assert error.message == (
        "route 'fast' (hosta/m1): sent no first event of its stream within 0.05s"
    )
    assert (error.route, error.provider, error.model) == ("chat/fast", "hosta", "m1")
    # The silent stream was told to stop: its connection is not left open.
    assert (silent.started, silent.closed) == (1, 1)
    # The runtime's next attempt is the next route, which answers.
    response = run(collect_stream(chain.stream(request(attempt=2)), "auto"))
    assert response.route == "chat/backup"
    # Nothing was remembered: the first route is asked first again, and waited for.
    with pytest.raises(ProviderError):
        run(_collected(chain.stream(request())))
    assert silent.started == 2


def test_the_bound_is_on_the_first_event_only_and_never_cuts_an_answer_that_began():
    chain = chat_chain(Route("slow", SlowAfterStart(0.25), "m"), first_event_seconds=0.05)
    response = run(collect_stream(chain.stream(request()), "auto"))
    assert response.message.text == "late but whole" and response.route == "chat/slow"


def test_the_bound_is_not_put_on_a_route_that_answers_whole():
    """For a route that can't stream, its first event is its whole answer.
    Bounding that would cut a slow answer, not leave a dead host."""
    chain = chat_chain(Route("ergo", WholeOnly(0.25), "m"), first_event_seconds=0.05)
    response = run(collect_stream(chain.stream(request()), "auto"))
    assert response.message.text == "arrived whole"
    # And a request that did not ask for a stream is never bounded.
    assert run(chain.complete(request())).message.text == "arrived whole"


def test_a_route_s_own_timeout_is_not_mistaken_for_the_bound():
    class TimesOut:
        name = "hosta"

        async def complete(self, request: ModelRequest) -> ModelResponse:
            return final("x")

        async def stream(self, request: ModelRequest) -> AsyncIterator[StreamEvent]:
            raise TimeoutError("the adapter's own")
            yield StreamStart()  # pragma: no cover

    chain = chat_chain(Route("fast", TimesOut(), "m"), first_event_seconds=5.0)
    with pytest.raises(ProviderError) as caught:
        run(_collected(chain.stream(request())))
    # An unmapped exception from an adapter is a bug there, and not retryable.
    assert caught.value.retryable is False and "unexpected TimeoutError" in caught.value.message


def test_a_server_that_accepts_and_says_nothing_is_left_at_the_bound_not_at_the_deadline():
    """The case the bound exists for, against a real socket: a host accepts
    the connection and the request and then sends nothing. The request's own
    deadline is 30 seconds here. The chain leaves after a fraction of one,
    and its second route answers."""
    with ScriptedHttpServer() as dead, ScriptedHttpServer() as alive:
        dead.enqueue(Reply(hang=True))
        alive.enqueue(text_stream("hello ", "from the backup"))
        chain = chat_chain(
            Route("fast", OllamaProvider(base_url=dead.url, timeout_seconds=30), "m"),
            Route("backup", OllamaProvider(base_url=alive.url, timeout_seconds=30), "m"),
            first_event_seconds=0.3,
        )
        began = time.monotonic()
        with pytest.raises(ProviderError) as caught:
            run(_collected(chain.stream(request())))
        waited = time.monotonic() - began
        assert 0.25 <= waited < 5.0
        assert caught.value.retryable and caught.value.route == "chat/fast"
        assert "sent no first event of its stream within 0.3s" in caught.value.message
        assert len(dead.requests) == 1
        response = run(collect_stream(chain.stream(request(attempt=2)), "auto"))
        assert response.message.text == "hello from the backup"
        assert (response.route, response.provider) == ("chat/backup", "ollama")


# ================================================================ the ledger's label
def test_a_ledger_line_keeps_the_route_and_its_key_stays_provider_and_model():
    ledger = UsageLedger()
    usage = Usage(input_tokens=10, output_tokens=5)
    ledger.record(provider="hosta", model="m", usage=usage, route="chat/fast")
    entry = ledger.record(provider="hosta", model="m", usage=usage, route="chat/fast")
    assert (entry.route, entry.calls) == ("chat/fast", 2)
    other = ledger.record(provider="hostb", model="m", usage=usage, route="chat/backup")
    assert other.route == "chat/backup"
    direct = ledger.record(provider="mock", model="m", usage=usage)
    assert direct.route == "" and "route" not in direct.model_dump()
    assert entry.model_dump()["route"] == "chat/fast"
    assert [e.route for e in ledger.by_model()] == ["chat/fast", "chat/backup", ""]


def test_two_routes_with_one_provider_and_model_are_one_line_that_names_the_chain():
    """Decision 21: the key is what a price belongs to. Two routes of a
    chain to the same host and model are one line, and the line says the
    chain and "more than one" instead of naming a route it can't be sure of."""
    assert MIXED_ROUTE == "*"
    assert merged_route("chat/fast", "chat/fast") == "chat/fast"
    assert merged_route("chat/fast", "chat/again") == "chat/*"
    assert merged_route("chat/*", "chat/again") == "chat/*"
    assert merged_route("chat/fast", "work/ergo") == "*"
    assert merged_route("chat/fast", "") == "*" and merged_route("", "chat/fast") == "*"
    assert merged_route("*", "chat/fast") == "*" and merged_route("", "") == ""
    ledger = UsageLedger()
    usage = Usage(input_tokens=1, output_tokens=1)
    ledger.record(provider="hosta", model="m", usage=usage, route="chat/first")
    merged = ledger.record(provider="hosta", model="m", usage=usage, route="chat/again")
    assert (merged.route, merged.calls) == ("chat/*", 2)


def test_a_label_is_text_from_a_response_and_is_cut_like_a_name():
    ledger = UsageLedger()
    entry = ledger.record(
        provider="p", model="m", usage=Usage(input_tokens=1, output_tokens=1), route="x" * 500
    )
    assert len(entry.route) <= 128


def test_the_example_file_in_the_docs_is_a_valid_routes_file():
    example = Path(__file__).resolve().parents[2] / "docs" / "examples" / "routes-by-purpose.json"
    file = load_routes_file(example)
    assert sorted(file.chains) == ["chat", "work"] and file.routes
    for chain in file.chains:
        built = build_provider(
            Settings(provider=f"route_{chain}", routes_file=example).provider_config()
        )
        assert isinstance(built, RoutingProvider) and built.chain == chain
