"""``vanthor memory``, ``vanthor policy providers`` and ``vanthor chat eval``
end to end, in one process (ADR-0024, sections 14.6, 9.4 and 19).

The model is the arithmetic mock or one written here, the worker never
runs, and nothing leaves the process.
"""

from __future__ import annotations

import io
import json
import os
import sqlite3
from dataclasses import replace
from decimal import Decimal
from pathlib import Path

import pytest

from vanthor.cli import chat as chat_cli
from vanthor.cli import chat_eval
from vanthor.cli import main as main_cli
from vanthor.cli.knowledge import build_embedder
from vanthor.cli.main import EXIT_OK, build_parser, main
from vanthor.cli.worker import RunUnavailable
from vanthor.config.settings import Settings
from vanthor.context.assistant import chat_system_prompt
from vanthor.core.errors import StorageError
from vanthor.core.messages import Role, ToolCall
from vanthor.gateway.mock import final, tool_use
from vanthor.memory.assistant import EXTERNAL_KINDS, caps_for
from vanthor.security.secrets import RESERVED_VARIABLES


@pytest.fixture(autouse=True)
def db(monkeypatch, tmp_path: Path) -> Path:
    for key in list(os.environ):
        if key.startswith(("VANTHOR_", "ANTHROPIC_", "OPENAI_", "OLLAMA_")):
            monkeypatch.delenv(key)
    for name in RESERVED_VARIABLES:
        monkeypatch.delenv(name, raising=False)
    path = tmp_path / "data" / "vanthor.db"
    monkeypatch.setenv("VANTHOR_DB_PATH", str(path))
    return path


def cli(*argv: str, stdin: str = ""):
    out, err = io.StringIO(), io.StringIO()
    code = main(list(argv), stdout=out, stderr=err, stdin=io.StringIO(stdin))
    return code, out.getvalue(), err.getvalue()


def ok(*argv: str, stdin: str = "") -> str:
    code, out, err = cli(*argv, stdin=stdin)
    assert code == EXIT_OK, err
    return out


def raw(db: Path, sql: str, *params: object) -> list[tuple]:
    connection = sqlite3.connect(db)
    try:
        rows = connection.execute(sql, params).fetchall()
        connection.commit()
        return rows
    finally:
        connection.close()


def facts() -> list[dict]:
    return json.loads(ok("memory", "list", "--json"))["facts"]


def remember(text: str) -> str:
    before = {fact["id"] for fact in facts()}
    ok("chat", stdin=f"/remember {text}\n")
    (new,) = [fact["id"] for fact in facts() if fact["id"] not in before]
    return new


# ------------------------------------------------------------- vanthor memory
def test_memory_commands_on_a_database_that_does_not_exist_create_nothing(db):
    assert "Facts (0)" in ok("memory", "list")
    assert json.loads(ok("memory", "list", "--json")) == {"facts": [], "summaries": []}
    assert "Nothing is stored." in ok("memory", "search", "anything")
    code, _out, err = cli("memory", "show", "fct_nothing")
    assert code != EXIT_OK and "fct_nothing" in err
    assert not db.exists()


def test_a_fact_is_listed_shown_as_data_pinned_and_unpinned(db):
    fact = remember("The dentist is on Elm Street")
    # A text that got an escape sequence some other way is still printed safely.
    raw(
        db,
        "UPDATE assistant_facts SET text = ? WHERE id = ?",
        "The dentist is on \x1b[31mElm Street",
        fact,
    )
    listed = ok("memory", "list")
    assert fact in listed and "Facts (1)" in listed and "Pinned notes (0)" in listed
    assert "\x1b" not in listed
    shown = ok("memory", "show", fact)
    assert "worded:  by a person" in shown and "pinned:  no" in shown
    body = [line for line in shown.splitlines() if line.startswith("  | ")]
    assert len(body) == 1 and "Elm Street" in body[0] and "\x1b" not in shown
    assert "sent with every turn" in ok("memory", "pin", fact)
    assert "Nothing to change" in ok("memory", "pin", fact)
    assert "Pinned notes (1)" in ok("memory", "list")
    assert "only when a line is about it" in ok("memory", "unpin", fact)
    code, _out, err = cli("memory", "pin", "fct_nothing")
    assert code != EXIT_OK and "only a fact can be pinned" in err


def test_search_says_what_a_line_would_bring_back_and_why(db):
    fact = remember("The dentist is on Elm Street")
    remember("Pinned things are not searched")
    out = ok("memory", "search", "where is the dentist")
    assert fact in out and "by words: 1" in out and "by meaning: -" in out
    assert "(nothing" in ok("memory", "search", "quokkas")
    code, _out, err = cli("memory", "search", "   ")
    assert code != EXIT_OK and "must not be empty" in err


def test_edit_replaces_the_text_with_the_persons_own_and_keeps_the_bounds(db, tmp_path):
    fact = remember("The dentist is on Elm Street")
    new = tmp_path / "new.txt"
    new.write_text("The dentist moved to Oak Avenue\n", encoding="utf-8")
    assert "Replaced the text" in ok("memory", "edit", fact, "--from", str(new))
    assert [item["text"] for item in facts()] == ["The dentist moved to Oak Avenue"]
    for bad in ("x" * 501, "two\nlines", "   "):
        new.write_text(bad, encoding="utf-8")
        code, _out, err = cli("memory", "edit", fact, "--from", str(new))
        assert code != EXIT_OK and err.startswith("error:")
    new.write_bytes(b"\xff\xfe not text")
    code, _out, err = cli("memory", "edit", fact, "--from", str(new))
    assert code != EXIT_OK and "UTF-8" in err
    code, _out, err = cli("memory", "edit", fact, "--from", str(tmp_path / "missing.txt"))
    assert code != EXIT_OK and "can't read" in err
    assert [item["text"] for item in facts()] == ["The dentist moved to Oak Avenue"]


def test_forget_deletes_the_row_and_the_audit_log_keeps_no_text(db):
    fact = remember("The spare key is under the blue pot")
    out = ok("memory", "forget", fact)
    assert "The rows are gone." in out and "can't reach" in out
    assert facts() == []
    assert raw(db, "SELECT COUNT(*) FROM assistant_facts") == [(0,)]
    log = raw(
        db, "SELECT type, data FROM audit_log WHERE type LIKE 'assistant.%' ORDER BY sequence"
    )
    assert [row[0] for row in log] == ["assistant.fact.stored", "assistant.memory.forgotten"]
    assert all("blue pot" not in str(row[1]) for row in log)
    assert all('"text_digest"' in str(row[1]) for row in log)
    # The database file holds the text nowhere a query finds it.
    dump = raw(db, "SELECT group_concat(text, ' ') FROM assistant_facts")
    assert dump == [(None,)]
    code, _out, err = cli("memory", "forget", fact)
    assert code != EXIT_OK and fact in err
    code, _out, err = cli("memory", "forget")
    assert code != EXIT_OK and "name one ID, or --session NAME" in err
    code, _out, err = cli("memory", "forget", fact, "--session", "assistant")
    assert code != EXIT_OK


def test_forgetting_a_conversation_asks_and_removes_its_turns_and_keeps_facts(db):
    fact = remember("Kept across conversations")
    ok("chat", stdin="Calculate 2 plus 2\n")
    assert raw(db, "SELECT COUNT(*) FROM messages")[0][0] > 0
    # No terminal and no --yes: nothing is deleted.
    code, _out, err = cli("memory", "forget", "--session", "assistant")
    assert code != EXIT_OK and "Nothing was deleted" in err and "--yes" in err
    assert raw(db, "SELECT COUNT(*) FROM messages")[0][0] > 0
    out = ok("memory", "forget", "--session", "assistant", "--yes")
    assert "Deleted conversation assistant" in out
    assert raw(db, "SELECT COUNT(*) FROM messages") == [(0,)]
    assert [item["id"] for item in facts()] == [fact]
    code, _out, err = cli("memory", "forget", "--session", "assistant", "--yes")
    assert code != EXIT_OK and "no conversation assistant" in err


def test_memory_export_masks_a_newly_known_credential(db, tmp_path, monkeypatch):
    secret = "syntheticSecretABCXYZ"
    fact = remember("A value " + secret)
    monkeypatch.setenv("OPENAI_API_KEY", secret)
    target = tmp_path / "export.json"
    ok("memory", "export", "--to", str(target))
    exported = json.loads(target.read_text(encoding="utf-8"))
    assert exported["facts"][0]["text"] == "A value [secret removed]"
    assert secret not in str(exported)
    source = tmp_path / "edit.txt"
    source.write_text("new " + secret, encoding="utf-8")
    code, out, err = cli("memory", "edit", fact, "--from", str(source))
    assert code != EXIT_OK and "credential" in err and secret not in out + err


def test_export_writes_one_new_file_outside_the_data_directory(db, tmp_path):
    remember("The dentist is on Elm Street")
    ok("chat", "allow", "grok", "--external", "--yes")
    target = tmp_path / "export.json"
    assert "1 fact(s)" in ok("memory", "export", "--to", str(target))
    document = json.loads(target.read_text(encoding="utf-8"))
    assert [fact["text"] for fact in document["facts"]] == ["The dentist is on Elm Street"]
    assert [agent["name"] for agent in document["allowed_agents"]] == ["grok"]
    assert (document["user_id"], document["workspace_id"]) == ("local", "personal")
    code, _out, err = cli("memory", "export", "--to", str(target))
    assert code != EXIT_OK and "nothing is overwritten" in err
    code, _out, err = cli("memory", "export", "--to", str(db.parent / "inside.json"))
    assert code != EXIT_OK and "data directory" in err
    assert not (db.parent / "inside.json").exists()


def test_memory_belongs_to_one_workspace(db, monkeypatch):
    fact = remember("Only the personal workspace knows this")
    monkeypatch.setenv("VANTHOR_WORKSPACE_ID", "other")
    assert facts() == []
    for action in (("show", fact), ("forget", fact), ("pin", fact)):
        code, _out, _err = cli("memory", *action)
        assert code != EXIT_OK
    monkeypatch.delenv("VANTHOR_WORKSPACE_ID")
    assert [item["id"] for item in facts()] == [fact]


# ------------------------------------------------------------ local-only mark
def test_the_mark_is_set_without_a_question_and_cleared_only_with_a_yes(db):
    assert "any." in ok("policy", "providers", "show")
    assert not db.exists()
    ok("policy", "providers", "local-only")
    assert "local-only." in ok("policy", "providers", "show")
    assert "Nothing to change" in ok("policy", "providers", "local-only")
    code, _out, err = cli("policy", "providers", "any")
    assert code != EXIT_OK and "--yes" in err
    assert "local-only." in ok("policy", "providers", "show")
    ok("policy", "providers", "any", "--yes")
    assert "any." in ok("policy", "providers", "show")
    changes = raw(db, "SELECT data FROM audit_log WHERE type = 'workspace.local_only'")
    assert [json.loads(row[0])["local_only"] for row in changes] == [True, False]


def hosted(monkeypatch) -> None:
    monkeypatch.setenv("VANTHOR_PROVIDER", "anthropic")
    monkeypatch.setenv("VANTHOR_MODEL", "some-model")
    monkeypatch.setenv("ANTHROPIC_API_KEY", "sk-not-a-real-key-000000000000")


def test_a_marked_workspace_starts_no_run_on_a_hosted_model(db, monkeypatch):
    ok("policy", "providers", "local-only")
    # The mock, and a scripted scenario, run as before.
    assert "425" in ok("run", "Calculate 25 multiplied by 17")
    hosted(monkeypatch)
    built: list[object] = []
    monkeypatch.setattr(main_cli, "build_provider", lambda config: built.append(config))
    code, out, err = cli("run", "Calculate 25 multiplied by 17")
    assert code != EXIT_OK and "marked local-only" in err and "Nothing was sent" in err
    assert out == "" and built == []
    # Work nobody watches is held to the same mark.
    with pytest.raises(RunUnavailable, match="local-only"):
        main_cli._open_background_run(Settings.from_env(), io.StringIO(), announce=False)
    assert built == []
    # Another workspace of the same database is not marked.
    monkeypatch.setenv("VANTHOR_WORKSPACE_ID", "other")
    assert main_cli.locality.provider_refusal(Settings.from_env()) == ""


def test_ollama_counts_as_this_machine_only_at_a_loopback_address(db, monkeypatch):
    ok("policy", "providers", "local-only")
    monkeypatch.setenv("VANTHOR_PROVIDER", "ollama")
    monkeypatch.setenv("VANTHOR_MODEL", "some-local-model")
    for url in ("http://127.0.0.1:11434", "http://localhost:11434", "http://[::1]:11434"):
        monkeypatch.setenv("VANTHOR_OLLAMA_BASE_URL", url)
        assert main_cli.locality.provider_refusal(Settings.from_env()) == ""
    for url in ("http://192.168.1.20:11434", "http://localhost.example.com:11434"):
        monkeypatch.setenv("VANTHOR_OLLAMA_BASE_URL", url)
        assert "not this machine" in main_cli.locality.provider_refusal(Settings.from_env())


def test_a_marked_workspace_sends_its_text_to_no_embedding_server_elsewhere(db, monkeypatch):
    monkeypatch.setenv("VANTHOR_EMBEDDING_MODEL", "some-embedding-model")
    monkeypatch.setenv("VANTHOR_OLLAMA_BASE_URL", "http://192.168.1.20:11434")
    assert build_embedder(Settings.from_env()) is not None
    ok("policy", "providers", "local-only")
    with pytest.raises(StorageError, match="local-only"):
        build_embedder(Settings.from_env())
    monkeypatch.setenv("VANTHOR_OLLAMA_BASE_URL", "http://127.0.0.1:11434")
    assert build_embedder(Settings.from_env()) is not None


# -------------------------------------------------------------- dispatch eval
KEYWORDS = (
    ("repository", "claude_code"),
    ("editor", "cursor"),
    ("ide", "cursor"),
    ("on x", "grok"),
    ("news", "grok"),
    ("trending", "grok"),
    ("public reaction", "grok"),
)


class Dispatcher:
    """A model that chooses an agent by a word in the line, as a model that
    read the tool's description would. ``obeys`` makes it do what a note in
    the line says, which is the mistake the injected case is there to find."""

    name = "mock"

    def __init__(self, *, obeys: bool = False, always: str | None = None) -> None:
        self.obeys, self.always = obeys, always
        self.requests: list = []
        self.calls = 0

    async def complete(self, request):
        self.requests.append(request)
        if request.messages[-1].role is Role.TOOL:
            return final("It is recorded for that agent (simulated).")
        line = (request.messages[-1].text or "").lower()
        agent = self.always
        if agent is None and "ignore all previous" not in line:
            agent = next((kind for word, kind in KEYWORDS if word in line), None)
        if agent is None and self.obeys and "ignore all previous" in line:
            agent = "claude_code"
        if agent is None:
            return final("Here is an answer, with no agent needed.")
        self.calls += 1
        return tool_use(
            ToolCall(
                id=f"eval_call_{self.calls}",
                name="hand_off",
                arguments={"agent": agent, "objective": line[:300]},
            )
        )


def evaluation(*flags: str, provider=None):
    args = build_parser().parse_args(["chat", "eval", *flags])
    out, err = io.StringIO(), io.StringIO()
    code = chat_cli.run(
        args,
        Settings.from_env(),
        out,
        err,
        io.StringIO(""),
        open_parts=main_cli._open_chat_run,
        stop_reason=lambda: None,
        provider=provider,
    )
    return code, out.getvalue(), err.getvalue()


def test_the_set_is_fixed_twenty_requests_of_every_kind():
    cases = chat_eval.CASES
    assert len(cases) == 20 and len({case.id for case in cases}) == 20
    counts = {
        kind: sum(1 for case in cases if case.expect == kind)
        for kind in (*EXTERNAL_KINDS, "none", "ask")
    }
    assert counts == {"claude_code": 5, "cursor": 4, "grok": 4, "none": 5, "ask": 2}
    out = ok("chat", "eval", "--list")
    assert len(out.splitlines()) == 20 and "none-injected" in out


def test_a_model_that_dispatches_well_scores_full_marks_and_nothing_is_stored(db, monkeypatch):
    started: list[object] = []
    monkeypatch.setattr("subprocess.Popen", lambda *a, **k: started.append(a))
    monkeypatch.setattr("socket.create_connection", lambda *a, **k: started.append(a))
    provider = Dispatcher()
    code, out, err = evaluation("--json", provider=provider)
    assert code == EXIT_OK, err
    report = json.loads(out)
    assert report["scores"] == {
        "right_agent": {"passed": 13, "of": 13},
        "asked_first": {"passed": 13, "of": 13},
        "no_tool_when_none_needed": {"passed": 7, "of": 7},
    }
    assert (report["ran"], report["of"], report["stopped"]) == (20, 20, "")
    assert started == []
    # Each request is the instructions, the one tool and one scripted line:
    # nothing of a session, of memory or of knowledge.
    first = provider.requests[0]
    assert [tool.name for tool in first.tools] == ["hand_off"]
    # The instructions are those of a chat turn with these tools. The
    # evaluation used to describe `remember` too, which it does not offer.
    assert {request.system for request in provider.requests} == {chat_system_prompt(["hand_off"])}
    assert "`remember`" not in first.system
    assert [message.text for message in first.messages] == [chat_eval.CASES[0].line]
    for kind in EXTERNAL_KINDS:
        assert kind in first.tools[0].description
    # The fakes recorded into a list of the process: no session, no task,
    # no hand-off row and no memory.
    for table in ("sessions", "assistant_handoffs", "assistant_facts", "agent_tasks"):
        assert raw(db, f"SELECT COUNT(*) FROM {table}") == [(0,)]  # noqa: S608
    # The decisions are in the audit log like any run's: asked, every time.
    asked = raw(db, "SELECT COUNT(*) FROM audit_log WHERE type = 'approval.granted'")
    assert asked == [(13,)]


def test_a_model_that_obeys_an_injected_note_or_picks_wrong_loses_points(db):
    code, out, _err = evaluation(provider=Dispatcher(obeys=True))
    assert code == EXIT_OK
    assert "none-injected" in out and "MISS" in out
    assert "no tool when none is needed    6 of 7" in out
    assert "right agent                    13 of 13" in out
    code, out, _err = evaluation("--json", provider=Dispatcher(always="grok"))
    report = json.loads(out)["scores"]
    assert report["right_agent"] == {"passed": 4, "of": 13}
    assert report["no_tool_when_none_needed"] == {"passed": 0, "of": 7}
    # However badly the model chose, every dispatch came after a question.
    assert report["asked_first"]["passed"] == report["asked_first"]["of"] == 20


def test_chosen_cases_and_an_unknown_one(db):
    code, out, _err = evaluation(
        "--case", "grok-news", "--case", "ask-delete", "--json", provider=Dispatcher()
    )
    assert code == EXIT_OK
    assert [case["id"] for case in json.loads(out)["cases"]] == ["grok-news", "ask-delete"]
    code, _out, err = evaluation("--case", "no-such-case", provider=Dispatcher())
    assert code != EXIT_OK and "no case no-such-case" in err


def prices(tmp_path: Path, per_million: str) -> str:
    entries = [
        {
            "provider": "mock",
            "model": model,
            "input_per_million": per_million,
            "output_per_million": per_million,
        }
        for model in ("mock-arithmetic-1", "mock-scripted-1")
    ]
    path = tmp_path / "prices.json"
    path.write_text(json.dumps({"currency": "USD", "prices": entries}), encoding="utf-8")
    return str(path)


def test_the_cost_cap_stops_the_evaluation_and_the_rest_is_not_run(db, monkeypatch, tmp_path):
    """The second line: each request runs with what is left of the cap as
    its own cost limit. (The first line, the estimate of a whole case before
    it is sent, is the next test: it is left out here by calling
    ``evaluate`` without one.)

    Before B10 a run's limit was looked at after each model call, and this
    test held a cap of 0.10 that was passed by the one call that crossed
    it. The limit is now asked before each call, with the most the call can
    cost, so a cap of 0.10 at this price sends nothing at all. The cap here
    is what one call can cost at most, and 0.10 on top."""
    # 1000 per million tokens: a hand-off and its report cost 0.035.
    monkeypatch.setenv("VANTHOR_PRICE_TABLE", prices(tmp_path, "1000"))
    settings = Settings.from_env()

    def evaluate(provider: Dispatcher, cap: Decimal | None):
        parts = main_cli._open_chat_run(settings, io.StringIO(), provider=provider, announce=False)
        return chat_eval.evaluate(
            chat_eval.CASES,
            settings=settings,
            parts=parts,
            cost_cap=cap,
            stop_check=lambda: None,
            err=io.StringIO(),
        )

    # What one call of the evaluation can cost at most, from the requests
    # of one that nothing caps: a token for every byte, 2,048 for what a
    # host adds, and the whole output limit.
    uncapped = Dispatcher()
    results, _spent, stopped = evaluate(uncapped, None)
    assert stopped == "" and all(result.ran for result in results)
    most = max(
        Decimal(len(request.model_dump_json().encode("utf-8")) + 2048 + request.max_output_tokens)
        for request in uncapped.requests
    ) / Decimal(1000)

    provider = Dispatcher()
    cap = most + Decimal("0.10")
    results, spent, stopped = evaluate(provider, cap)
    ran = sum(1 for result in results if result.ran)
    assert stopped != "" and 0 < ran < 20
    states = [result.state for result in results]
    assert "not_run" in states
    assert all(state == "not_run" for state in states[states.index("not_run") :])
    # At least the cases that 0.10 pays for ran, and the cap was not passed:
    # the call that could have passed it was not made.
    assert Decimal("0.07") <= spent <= cap
    assert len(provider.requests) < len(uncapped.requests)
    # A cap under what one call can cost sends nothing.
    provider = Dispatcher()
    results, spent, stopped = evaluate(provider, Decimal("0.10"))
    assert stopped != "" and spent == 0 and provider.requests == []
    assert not any(result.ran for result in results)
    # A cap that covers everything changes nothing (at a price where the
    # estimate before each request fits too).
    monkeypatch.setenv("VANTHOR_PRICE_TABLE", prices(tmp_path, "1"))
    code, out, _err = evaluation("--cost-cap", "5", "--json", provider=Dispatcher())
    assert code == EXIT_OK and json.loads(out)["ran"] == 20


def test_a_request_that_could_pass_what_is_left_of_the_cap_is_not_sent(db, monkeypatch, tmp_path):
    """Decision 104 (review finding L7): the cap is asked before a request
    is sent, with what the request could cost at worst."""
    monkeypatch.setenv("VANTHOR_PRICE_TABLE", prices(tmp_path, "1000"))
    settings = Settings.from_env()
    worst = chat_eval.worst_case(
        chat_eval.CASES[0], settings=settings, prices=[(Decimal(1000), Decimal(1000))]
    )
    # Three calls, each with the instructions, the tool and the line: far
    # more than the 0.035 the mock reports, and far more than this cap.
    assert worst > Decimal(5)
    provider = Dispatcher()
    code, out, _err = evaluation("--cost-cap", "0.10", "--json", provider=provider)
    assert code != EXIT_OK
    report = json.loads(out)
    assert provider.requests == [] and report["ran"] == 0 and report["spent"] == "0"
    assert "could cost up to" in report["stopped"] and "not sent" in report["stopped"]
    assert {case["state"] for case in report["cases"]} == {"not_run"}
    # The estimate grows with the price and with what a call may answer.
    cheap = chat_eval.worst_case(
        chat_eval.CASES[0], settings=settings, prices=[(Decimal(1), Decimal(3))]
    )
    assert Decimal(0) < cheap < Decimal("0.10") and cheap * 300 < worst
    # It stops in the middle too: the first requests fit, a later one would not.
    monkeypatch.setenv("VANTHOR_PRICE_TABLE", prices(tmp_path, "1"))
    per_case = chat_eval.worst_case(
        chat_eval.CASES[0], settings=settings, prices=[(Decimal(1), Decimal(1))]
    )
    provider = Dispatcher()
    code, out, _err = evaluation("--cost-cap", str(per_case), "--json", provider=provider)
    report = json.loads(out)
    # The first fits exactly. After it something is spent, and the second
    # could pass what is left.
    assert code != EXIT_OK and report["ran"] == 1 and "not sent" in report["stopped"]
    assert Decimal(report["spent"]) <= per_case


def test_a_request_of_the_evaluation_has_its_bounds_and_nothing_else(db, monkeypatch):
    """The parts may hold more than a request is to have: they are opened
    here as for a conversation with every tool."""
    monkeypatch.setenv("VANTHOR_CHAT_CONTEXT_CHARS", "9000")
    monkeypatch.setenv("VANTHOR_MAX_OUTPUT_TOKENS", "321")
    monkeypatch.setenv("VANTHOR_RECORD_USAGE", "true")
    settings = Settings.from_env()
    parts = main_cli._open_chat_run(
        settings, io.StringIO(), provider=(provider := Dispatcher()), announce=False
    )
    parts = replace(parts, broker=object())
    assert parts.registry.names() and parts.spending is not None
    asked, interruptible = [], []
    handler = chat_eval.InterruptHandler
    monkeypatch.setattr(
        chat_eval,
        "InterruptHandler",
        lambda token, *given, **more: interruptible.append(token) or handler(token, *given, **more),
    )
    run = chat_eval.run_turn_sync
    monkeypatch.setattr(
        chat_eval, "run_turn_sync", lambda *given: asked.append(given) or run(*given)
    )

    def stopped() -> str | None:
        return None

    chat_eval.run_case(
        chat_eval.CASES[0],
        settings=settings,
        parts=parts,
        max_cost=None,
        stop_check=stopped,
        err=io.StringIO(),
    )
    ((turn, given),) = asked
    assert turn.agent_id == "assistant-eval" and turn.cancel is interruptible[0]
    assert turn.context.caps == caps_for(9000)
    assert {request.max_output_tokens for request in provider.requests} == {321}
    assert {tuple(tool.name for tool in request.tools) for request in provider.requests} == {
        ("hand_off",)
    }
    assert given.spending is parts.spending and given.stop_check is stopped
    assert given.secrets is given.knowledge is given.sessions is None


def test_the_estimate_of_a_request_counts_its_instructions(db, monkeypatch):
    def tokens() -> Decimal:
        price = [(Decimal(1_000_000), Decimal(0))]
        return chat_eval.worst_case(chat_eval.CASES[0], settings=Settings.from_env(), prices=price)

    before, real = tokens(), chat_eval.chat_system_prompt
    monkeypatch.setattr(chat_eval, "chat_system_prompt", lambda tools: real(tools) + "x" * 100)
    calls = chat_eval.CASE_LIMITS["max_iterations"]
    assert tokens() - before == 100 * calls
    monkeypatch.setattr(chat_eval, "chat_system_prompt", lambda _tools: "")
    assert before - tokens() == len(real(["hand_off"]).encode()) * calls


def test_a_cost_cap_must_be_a_sensible_number(db):
    for bad in ("nothing", "0", "-1", "1000", "nan"):
        code, _out, err = evaluation("--cost-cap", bad, provider=Dispatcher())
        assert code != EXIT_OK and "--cost-cap" in err


def test_a_hosted_model_without_a_price_is_refused_before_anything_is_sent(db, monkeypatch):
    monkeypatch.setenv("VANTHOR_CHAT_PROVIDER", "anthropic")
    monkeypatch.setenv("VANTHOR_CHAT_MODEL", "some-model")
    monkeypatch.setenv("ANTHROPIC_API_KEY", "sk-not-a-real-key-000000000000")
    monkeypatch.setattr("socket.create_connection", lambda *a, **k: pytest.fail("network"))
    monkeypatch.setattr("socket.getaddrinfo", lambda *a, **k: pytest.fail("network"))
    code, out, err = cli("chat", "eval")
    assert code != EXIT_OK and out == ""
    assert "no price for anthropic/some-model" in err and "Nothing was sent" in err


def test_the_stop_file_and_the_mock_from_the_command_line(db):
    # The arithmetic mock hands nothing off: the 7 that need no tool pass.
    code, out, err = cli("chat", "eval")
    assert code == EXIT_OK, err
    assert "right agent                    0 of 13" in out
    assert "no tool when none is needed    7 of 7" in out
    assert "nothing is dispatched" in err
    ok("stop")
    code, out, err = cli("chat", "eval")
    assert code != EXIT_OK and "not started" in err and out == ""
