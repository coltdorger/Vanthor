"""Routes by purpose through the real runtime and the command line
(ADR-0024, section 13, slice 3)."""

from __future__ import annotations

import asyncio
import io
import json
import os
import sqlite3
from collections.abc import AsyncIterator
from datetime import UTC, datetime
from decimal import Decimal
from pathlib import Path

import pytest

from tests.conftest import Harness
from vanthor.cli.main import EXIT_OK, EXIT_USAGE, main
from vanthor.core.errors import InvalidModelResponse, ProviderError
from vanthor.core.messages import Message, Usage
from vanthor.gateway.accounting import ModelPrice, PriceTable
from vanthor.gateway.mock import ScriptedMockProvider
from vanthor.gateway.provider import ModelRequest, ModelResponse, StopReason
from vanthor.gateway.routing import Route, RoutingProvider
from vanthor.gateway.streaming import StreamEvent, StreamStart
from vanthor.memory import Scope
from vanthor.memory.sqlite_usage import SQLiteUsageStore
from vanthor.observability.events import EventType as E
from vanthor.runtime.execution import ExecutionLimits
from vanthor.runtime.state import ExecutionState as S

SCOPE = Scope(user_id="local", workspace_id="personal")


def answer(text: str, model: str) -> ModelResponse:
    return ModelResponse(
        message=Message.assistant(text=text),
        stop_reason=StopReason.END_TURN,
        usage=Usage(input_tokens=100, output_tokens=20),
        model=model,
    )


class Named(ScriptedMockProvider):
    def __init__(self, name: str, *steps: ModelResponse | Exception) -> None:
        super().__init__(list(steps), repeat_last=True)
        self._name = name

    @property
    def name(self) -> str:
        return self._name


class Silent:
    """A host that took the request and says nothing."""

    name = "hosta"

    def __init__(self) -> None:
        self.started = 0

    async def complete(self, request: ModelRequest) -> ModelResponse:
        await asyncio.Event().wait()
        raise AssertionError("unreachable")

    async def stream(self, request: ModelRequest) -> AsyncIterator[StreamEvent]:
        self.started += 1
        await asyncio.Event().wait()
        yield StreamStart()  # pragma: no cover - never reached


def prices(**per_model: str) -> PriceTable:
    return PriceTable(
        prices=tuple(
            ModelPrice(model=model, input_per_million=Decimal(p), output_per_million=Decimal(p))
            for model, p in per_model.items()
        )
    )


# ================================================================ the runtime
def test_a_chain_s_answer_is_accounted_under_the_route_that_gave_it(tmp_path):
    chain = RoutingProvider(
        [Route("fast", Named("hosta", answer("hi", "small")), "small")], chain="chat"
    )
    for stream in (False, True):
        store = SQLiteUsageStore(tmp_path / f"{stream}.db")
        h = Harness(chain, stream=stream, prices=prices(small="1"), spending=store)
        ex = h.run("hello")
        assert ex.succeeded and ex.provider == "route_chat"
        (entry,) = ex.ledger.by_model()
        assert (entry.provider, entry.model, entry.route) == ("hosta", "small", "chat/fast")
        # The ledger line a budget is computed from carries the label too.
        (row,) = store.report(SCOPE, by="route", since_day="2000-01-01")
        assert (row.route, row.calls, row.known_cost) == ("chat/fast", 1, Decimal("0.00012"))


def test_a_silent_first_route_is_left_at_the_bound_and_the_backup_answers():
    silent = Silent()
    backup = Named("hostb", answer("from the backup", "big"))
    chain = RoutingProvider(
        [Route("fast", silent, "small"), Route("backup", backup, "big")],
        chain="chat",
        first_event_seconds=0.05,
    )
    h = Harness(chain, stream=True)
    ex = h.run("hello")
    assert ex.succeeded and ex.result == "from the backup"
    assert silent.started == 1 and len(backup.requests) == 1
    (retry,) = [e.data for e in h.sink.events if e.type is E.MODEL_RETRY]
    assert retry["error"] == (
        "route 'fast' (hosta/small): sent no first event of its stream within 0.05s"
    )
    # "A call that failed over is two lines" (13.4): the route that never
    # answered, counted as unmetered and not as free, and the one that did.
    assert [
        (m.provider, m.model, m.route, m.calls, m.unmetered_calls) for m in ex.ledger.by_model()
    ] == [("hosta", "small", "chat/fast", 0, 1), ("hostb", "big", "chat/backup", 1, 0)]

    # The chain kept no state: the next turn waits out the bound again.
    assert h.run("again").succeeded and silent.started == 2


def test_a_third_route_needs_the_one_retry_budget_raised():
    silent, also = Silent(), Silent()
    chain = RoutingProvider(
        [
            Route("a", silent, "m"),
            Route("b", also, "m2"),
            Route("c", Named("hostc", answer("third", "m3")), "m3"),
        ],
        chain="chat",
        first_event_seconds=0.05,
    )
    ex = Harness(chain, stream=True).run("x")
    assert ex.state is S.FAILED and ex.error_code == "provider_error"
    ex = Harness(chain, stream=True, limits=ExecutionLimits(max_provider_retries=2)).run("x")
    assert ex.succeeded and ex.result == "third"


def test_a_failure_that_is_not_retryable_does_not_reach_the_second_host():
    refused = Named("hosta", ProviderError("401: invalid API key", retryable=False))
    backup = Named("hostb", answer("must not be asked", "big"))
    chain = RoutingProvider(
        [Route("fast", refused, "small"), Route("backup", backup, "big")], chain="work"
    )
    for stream in (False, True):
        h = Harness(chain, stream=stream)
        ex = h.run("x")
        assert ex.state is S.FAILED and "route 'fast'" in (ex.error_message or "")
        assert backup.requests == [] and E.MODEL_RETRY not in h.sink.types()


def test_under_a_cost_limit_a_silent_paid_route_makes_the_cost_unknown_and_stops_the_run():
    """Stated, not hidden (ADR-0024, decision 24): the silent route's
    request went out, so its call is unmetered and a paid model's cost is
    then unknown. "Unknown is never zero" (ADR-0012), so a run with a cost
    limit ends there instead of going on as if the call had been free. A
    route priced at 0 is free by declaration, and the fallback then
    completes under the same limit."""

    def chain() -> RoutingProvider:
        return RoutingProvider(
            [
                Route("fast", Silent(), "small"),
                Route("backup", Named("hostb", answer("from the backup", "big")), "big"),
            ],
            chain="chat",
            first_event_seconds=0.05,
        )

    limits = ExecutionLimits(max_cost=Decimal("1"))
    paid = Harness(chain(), stream=True, limits=limits, prices=prices(small="1", big="1"))
    ex = paid.run("x")
    assert ex.state is S.BUDGET_EXHAUSTED and ex.error_code == "cost_unknown"
    free = Harness(chain(), stream=True, limits=limits, prices=prices(small="0", big="1"))
    ex = free.run("x")
    assert ex.succeeded and ex.cost.total == Decimal("0.00012")


# ================================================================ review fixes
# What the independent review found (ADR-0024, decisions 26 and 28).
def labelled(text: str, model: str, route: str) -> ModelResponse:
    return answer(text, model).model_copy(update={"route": route})


class CallsItselfAChain(Named):
    """Not a router: a provider that only has a chain's name."""


@pytest.mark.parametrize("stream", [False, True])
def test_m1_a_label_from_anything_but_the_run_s_own_chain_is_not_kept(tmp_path, stream):
    """M1. A provider called directly and the unnamed router return a
    response (or a stream's first event) that names a route. The ledger
    files the call under no route: only a chain labels, and only as itself."""
    forged = labelled("hi", "small", "chat/fast")
    cases = {
        "direct": Named("hosta", forged),
        "router": RoutingProvider([Route("fast", Named("hosta", forged), "small")]),
        "named_like_a_chain": CallsItselfAChain("route_chat", forged),
    }
    for case, provider in cases.items():
        store = SQLiteUsageStore(tmp_path / f"{case}.db")
        ex = Harness(provider, stream=stream, prices=prices(small="1"), spending=store).run("hello")
        assert ex.succeeded, case
        (entry,) = ex.ledger.by_model()
        assert (entry.model, entry.route, entry.calls) == ("small", "", 1), case
        assert "route" not in entry.model_dump(), case
        (row,) = store.report(SCOPE, by="route", since_day="2000-01-01")
        assert (row.route, row.calls) == ("", 1), case


class Forging(Named):
    """A route's provider whose lost stream had named another chain."""

    async def stream(self, request: ModelRequest) -> AsyncIterator[StreamEvent]:
        yield StreamStart(model="small", route="work/ergo")
        raise ProviderError("connection lost", retryable=False, unmetered=True)


def test_m1_a_lost_stream_is_filed_under_the_chain_s_label_not_the_provider_s():
    chain = RoutingProvider(
        [Route("fast", Forging("hosta", answer("never", "small")), "small")], chain="chat"
    )
    ex = Harness(chain, stream=True).run("x")
    assert ex.state is S.FAILED
    assert [(m.provider, m.model, m.route, m.unmetered_calls) for m in ex.ledger.by_model()] == [
        ("hosta", "small", "chat/fast", 1)
    ]
    # The same stream with no chain around it: no label at all.
    ex = Harness(Forging("hosta", answer("never", "small")), stream=True).run("x")
    assert [(m.provider, m.route, m.unmetered_calls) for m in ex.ledger.by_model()] == [
        ("hosta", "", 1)
    ]


class Fails:
    """A route's provider that fails every call in one scripted way."""

    name = "hosta"

    def __init__(self, how: object) -> None:
        self._how = how

    async def _fail(self) -> ModelResponse:
        if self._how == "hang":
            await asyncio.Event().wait()
        if isinstance(self._how, Exception):
            raise self._how
        return self._how  # type: ignore[return-value]  # not a ModelResponse, on purpose

    async def complete(self, request: ModelRequest) -> ModelResponse:
        return await self._fail()

    async def stream(self, request: ModelRequest) -> AsyncIterator[StreamEvent]:
        await self._fail()
        yield StreamStart()  # pragma: no cover - never reached


LOST = {
    "an answer that could not be mapped": (InvalidModelResponse("garbage"), S.FAILED),
    "an exception nobody classified": (RuntimeError("bug"), S.FAILED),
    "stopped before the first event": ("hang", S.TIMED_OUT),
}


@pytest.mark.parametrize("stream", [False, True])
@pytest.mark.parametrize("case", sorted(LOST))
def test_l1_a_chain_s_call_that_was_lost_is_filed_under_the_route_it_went_to(
    tmp_path, case, stream
):
    """L1. These three were filed as ``route_chat/auto`` with no label, which
    ``usage --by route`` shows as "-", a call no chain made. That was false:
    the chain made it, and it knows which route it sent it to."""
    how, state = LOST[case]
    limits = ExecutionLimits(timeout_seconds=0.2) if how == "hang" else None
    chain = RoutingProvider(
        [
            Route("fast", Fails(how), "small"),
            Route("backup", Named("hostb", answer("b", "big")), "big"),
        ],
        chain="chat",
    )
    store = SQLiteUsageStore(tmp_path / "usage.db")
    ex = Harness(chain, stream=stream, limits=limits, spending=store).run("x")
    assert ex.state is state
    assert [
        (m.provider, m.model, m.route, m.calls, m.unmetered_calls) for m in ex.ledger.by_model()
    ] == [("hosta", "small", "chat/fast", 0, 1)]
    (row,) = store.report(SCOPE, by="route", since_day="2000-01-01")
    assert row.route == "chat/fast"


def test_l1_a_non_response_from_a_route_is_filed_under_the_route_too(tmp_path):
    chain = RoutingProvider([Route("fast", Fails("not a response"), "small")], chain="chat")
    ex = Harness(chain).run("x")
    assert ex.state is S.FAILED and ex.error_code == "invalid_model_response"
    assert [(m.provider, m.model, m.route, m.unmetered_calls) for m in ex.ledger.by_model()] == [
        ("hosta", "small", "chat/fast", 1)
    ]


def test_l1_the_second_attempt_s_lost_call_is_filed_under_the_second_route():
    down = Named("hosta", ProviderError("refused", retryable=True))
    chain = RoutingProvider(
        [Route("fast", down, "small"), Route("backup", Fails(InvalidModelResponse("x")), "big")],
        chain="chat",
    )
    ex = Harness(chain).run("x")
    assert ex.state is S.FAILED and ex.error_code == "invalid_model_response"
    # The first route refused the connection: nothing can have happened
    # there, and nothing is filed. The second is the one that was lost.
    assert [(m.provider, m.model, m.route, m.unmetered_calls) for m in ex.ledger.by_model()] == [
        ("hosta", "big", "chat/backup", 1)
    ]


def test_l1_the_unnamed_router_files_a_lost_call_as_before_and_an_unclassified_one_as_unknown():
    """With no chain nothing is relabelled. One thing did change for the
    unnamed router, in the cautious direction: an exception nobody
    classified was filed as nothing at all, and is now a call with unknown
    usage, under the route's provider and model (decision 28)."""
    garbage = RoutingProvider([Route("fast", Fails(InvalidModelResponse("garbage")), "small")])
    ex = Harness(garbage).run("x")
    assert [(m.provider, m.model, m.route, m.unmetered_calls) for m in ex.ledger.by_model()] == [
        ("router", "default", "", 1)
    ]
    bug = RoutingProvider([Route("fast", Fails(RuntimeError("bug")), "small")])
    for stream in (False, True):
        ex = Harness(bug, stream=stream, prices=prices(small="1")).run("x")
        assert ex.state is S.FAILED and ex.error_code == "provider_error"
        assert [
            (m.provider, m.model, m.route, m.unmetered_calls) for m in ex.ledger.by_model()
        ] == [("hosta", "small", "", 1)]
        assert ex.cost.total is None  # unknown, never zero


# ================================================================ the command line
def cli(*argv: str):
    out, err = io.StringIO(), io.StringIO()
    code = main(list(argv), stdout=out, stderr=err, stdin=io.StringIO())
    return code, out.getvalue(), err.getvalue()


@pytest.fixture
def routes(monkeypatch, tmp_path: Path) -> Path:
    for key in list(os.environ):
        if key.startswith("VANTHOR_") or key == "ANTHROPIC_API_KEY":
            monkeypatch.delenv(key)
    path = tmp_path / "routes.json"
    path.write_text(
        json.dumps(
            {
                "routes": [{"name": "plain", "provider": "mock"}],
                "chains": {
                    "chat": [
                        {"name": "fast", "provider": "mock"},
                        {"name": "backup", "provider": "mock", "model": "mock-backup"},
                    ],
                    "work": [{"name": "ergo", "provider": "mock"}],
                },
            }
        ),
        encoding="utf-8",
    )
    monkeypatch.setenv("VANTHOR_DB_PATH", str(tmp_path / "data" / "vanthor.db"))
    monkeypatch.setenv("VANTHOR_ROUTES_FILE", str(path))
    monkeypatch.setenv("VANTHOR_RECORD_USAGE", "true")
    return path


RUN = ("run", "Calculate 6 times 7")


def test_usage_by_route_shows_what_each_chain_and_a_direct_call_used(routes):
    today = datetime.now(UTC).strftime("%Y-%m-%d")
    for provider in ("route_chat", "route_chat", "route_work", "router", "mock"):
        code, out, err = cli(*RUN, "--provider", provider)
        assert code == EXIT_OK, err
        assert "42" in out

    code, out, _ = cli("usage", "--by", "route")
    assert code == EXIT_OK
    assert out.splitlines() == [
        # The unnamed router and a provider called directly: no chain made them.
        f"{today}  -  2 run(s), 4 model call(s), 374 in / 32 out tokens, "
        "at least 0 USD (2 with unknown cost)",
        f"{today}  chat/fast  2 run(s), 4 model call(s), 374 in / 32 out tokens, "
        "at least 0 USD (2 with unknown cost)",
        f"{today}  work/ergo  1 run(s), 2 model call(s), 187 in / 16 out tokens, "
        "at least 0 USD (1 with unknown cost)",
    ]
    shown = json.loads(cli("usage", "--by", "route", "--json")[1])
    assert shown["by"] == "route"
    assert [(r["route"], r["runs"], r["model_calls"]) for r in shown["rows"]] == [
        ("", 2, 4),
        ("chat/fast", 2, 4),
        ("work/ergo", 1, 2),
    ]
    # The other reports have no new key.
    for by in ("day", "model"):
        assert all(
            "route" not in r for r in json.loads(cli("usage", "--by", by, "--json")[1])["rows"]
        )
    connection = sqlite3.connect(os.environ["VANTHOR_DB_PATH"])
    try:
        stored = connection.execute(
            "SELECT DISTINCT provider, route FROM usage_models ORDER BY route"
        ).fetchall()
    finally:
        connection.close()
    # The provider of a line is who answered, as before. The route is beside it.
    assert stored == [("mock", ""), ("mock", "chat/fast"), ("mock", "work/ergo")]


def test_a_run_says_which_chain_it_asked_and_a_plain_run_says_nothing_new(routes):
    code, out, _ = cli(*RUN, "--provider", "route_chat", "--json")
    assert code == EXIT_OK
    result = json.loads(out)
    assert result["provider"] == "route_chat"
    assert [m["route"] for m in result["usage"]["by_model"]] == ["chat/fast"]
    code, out, _ = cli(*RUN, "--json")
    assert all("route" not in m for m in json.loads(out)["usage"]["by_model"])


def test_a_provider_that_is_no_provider_is_refused_where_it_is_typed(routes, monkeypatch, capsys):
    # A parser's own refusal, with exit code 2, as for a wrong choice before.
    with pytest.raises(SystemExit) as stopped:
        cli(*RUN, "--provider", "openai")
    assert stopped.value.code == EXIT_USAGE
    # L6: and the refusal names what is allowed, like a wrong choice did.
    refusal = capsys.readouterr().err
    assert "argument --provider: 'openai' is not a provider: expected one of" in refusal
    assert (
        "anthropic, bedrock, mock, ollama, router, compat_NAME for an endpoint, "
        "or route_NAME for a chain" in refusal
    )
    assert "provider_name" not in refusal
    code, _, err = cli(*RUN, "--provider", "route_caht")
    assert code != EXIT_OK and "no chain 'caht' (it has chat, work)" in err
    monkeypatch.delenv("VANTHOR_ROUTES_FILE")
    code, _, err = cli(*RUN, "--provider", "route_chat")
    assert code != EXIT_OK and "route_chat needs VANTHOR_ROUTES_FILE" in err


def test_an_agent_can_be_stored_with_a_chain_as_its_provider(routes, capsys):
    code, _, err = cli("agents", "create", "coder", "--provider", "route_work", "--yes")
    assert code == EXIT_OK, err
    code, out, _ = cli("agents", "show", "coder", "--json")
    assert code == EXIT_OK and '"route_work"' in out
    with pytest.raises(SystemExit) as stopped:
        cli("agents", "create", "other", "--provider", "route_Work", "--yes")
    assert stopped.value.code == EXIT_USAGE
    assert "'route_Work' is not a provider: expected one of" in capsys.readouterr().err
