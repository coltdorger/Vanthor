"""``vanthor run --save/--session/--resume`` and ``vanthor sessions`` (ADR-0016)."""

from __future__ import annotations

import contextlib
import io
import json
import os
import sqlite3
from pathlib import Path

import pytest

from tests.contract import fake_ollama
from tests.contract.fake_http import ScriptedHttpServer
from vanthor.cli.main import EXIT_EXECUTION_FAILED, EXIT_OK, EXIT_USAGE, main
from vanthor.core.messages import Message
from vanthor.memory import Scope, SQLiteSessionStore
from vanthor.security.secrets import REDACTED

CANARY = "syntheticFrontHalfQZXsyntheticBackHalf"


def cli(*argv: str) -> tuple[int, str, str]:
    out, err = io.StringIO(), io.StringIO()
    code = main(list(argv), stdout=out, stderr=err)
    return code, out.getvalue(), err.getvalue()


@pytest.fixture(autouse=True)
def db(monkeypatch, tmp_path: Path) -> Path:
    """A clean environment whose database is inside the test's own directory."""
    for key in list(os.environ):
        if key.startswith("VANTHOR_") or key == "ANTHROPIC_API_KEY":
            monkeypatch.delenv(key)
    path = tmp_path / "data" / "vanthor.db"
    monkeypatch.setenv("VANTHOR_DB_PATH", str(path))
    return path


def session_ids() -> list[str]:
    code, out, _ = cli("sessions", "list", "--json")
    assert code == EXIT_OK
    return [s["id"] for s in json.loads(out)["sessions"]]


def saved(objective: str = "Calculate 25 multiplied by 17") -> str:
    code, out, _ = cli("run", objective, "--save", "--json")
    assert code == EXIT_OK
    return json.loads(out)["session_id"]


# ---------------------------------------------------------------- opt-in
@pytest.mark.parametrize("flags", [("--save",), ("--no-save", "--stream")])
def test_known_credentials_never_reach_a_provider_or_event_file(db, tmp_path, monkeypatch, flags):
    monkeypatch.setenv("VANTHOR_SANDBOX_TOKEN", CANARY)
    path = tmp_path / "events.jsonl"
    with ScriptedHttpServer() as server:
        server.enqueue(fake_ollama.text_reply("unexpected"))
        monkeypatch.setenv("VANTHOR_OLLAMA_BASE_URL", server.url)
        code, out, err = cli(
            "run",
            "Try " + CANARY,
            "--provider",
            "ollama",
            "--model",
            "local-test",
            "--events-file",
            str(path),
            *flags,
        )
        assert server.requests == []
    assert code != EXIT_OK and "credential" in err and CANARY not in out + err
    assert not path.exists() and session_ids() == []


def test_split_credential_stays_out_of_session_and_retained_events(db, tmp_path, monkeypatch):
    monkeypatch.setenv("OPENAI_API_KEY", CANARY)
    path = tmp_path / "events.jsonl"
    with ScriptedHttpServer() as server:
        server.enqueue(fake_ollama.text_stream("answer " + CANARY[:18], CANARY[18:] + " end"))
        monkeypatch.setenv("VANTHOR_OLLAMA_BASE_URL", server.url)
        code, out, err = cli(
            "run",
            "hello",
            "--provider",
            "ollama",
            "--model",
            "local-test",
            "--stream",
            "--save",
            "--events-file",
            str(path),
        )
    assert code == EXIT_OK, err
    assert CANARY in out
    text = path.read_text(encoding="utf-8")
    events = [json.loads(line) for line in text.splitlines()]
    assert CANARY[:18] not in text and CANARY[18:] not in text
    assert events[-1]["data"]["result"] == f"answer {REDACTED} end"
    monkeypatch.delenv("OPENAI_API_KEY")
    (sid,) = session_ids()
    exported = json.loads(cli("sessions", "show", sid, "--json")[1])
    assert exported["messages"][-1]["text"] == f"answer {REDACTED} end"
    assert CANARY.encode() not in db.read_bytes()


def test_old_session_is_masked_on_read_and_resume_without_rewriting_it(db, monkeypatch):
    sid = saved("Calculate 2 plus 2 with " + CANARY)
    monkeypatch.setenv("OPENAI_API_KEY", CANARY)
    for args in [("list",), ("show", sid)]:
        code, text, _ = cli("sessions", *args, "--json")
        assert code == EXIT_OK and CANARY not in text and REDACTED in text
    with ScriptedHttpServer() as server:
        server.enqueue(fake_ollama.text_reply("OK"))
        monkeypatch.setenv("VANTHOR_OLLAMA_BASE_URL", server.url)
        code, _, err = cli(
            "run", "continue", "--session", sid, "--provider", "ollama", "--model", "local-test"
        )
        assert code == EXIT_OK, err
        assert CANARY not in str(server.requests[0].json())
    assert cli("sessions", "rename", sid, "new " + CANARY)[0] != EXIT_OK
    monkeypatch.delenv("OPENAI_API_KEY")
    assert CANARY in cli("sessions", "show", sid, "--json")[1]


def test_a_plain_run_stores_nothing_and_creates_no_file(db):
    code, out, err = cli("run", "Calculate 25 multiplied by 17")
    assert code == EXIT_OK and out.strip() == "VANTHOR: The result is 425."
    assert "[SESSION]" not in err
    assert not db.exists() and not db.parent.exists()


def test_save_stores_the_conversation_and_says_where(db):
    code, out, err = cli("run", "Calculate 25 multiplied by 17", "--save")
    assert code == EXIT_OK and out.strip() == "VANTHOR: The result is 425."
    assert db.is_file()
    lines = err.splitlines()
    # Announced before anything runs, with the file and the scope.
    assert (
        lines[0] == f"[SESSION] Saving this conversation to {db} (user=local, workspace=personal)"
    )
    assert any(line.startswith("[SESSION] New session ses_") for line in lines)
    assert any(line.startswith("[SESSION] Saved 4 message(s) to ses_") for line in lines)
    assert len(session_ids()) == 1


def test_the_environment_can_turn_saving_on_and_a_flag_turns_it_off(db, monkeypatch):
    monkeypatch.setenv("VANTHOR_PERSIST_SESSIONS", "true")
    assert cli("run", "Calculate 1 plus 1", "--no-save")[0] == EXIT_OK
    assert not db.exists()
    code, _, err = cli("run", "Calculate 1 plus 1")
    assert code == EXIT_OK and "[SESSION] Saving this conversation to" in err
    assert len(session_ids()) == 1


def test_quiet_and_json_output_are_not_changed_by_saving(db):
    code, out, err = cli("run", "Calculate 2 plus 2", "--save", "--quiet")
    assert (code, out, err) == (EXIT_OK, "VANTHOR: The result is 4.\n", "")
    code, out, err = cli("run", "Calculate 2 plus 2", "--save", "--json")
    summary = json.loads(out)
    assert err == "" and summary["session_saved"] is True and summary["resumed_messages"] == 0
    plain = json.loads(cli("run", "Calculate 2 plus 2", "--json")[1])
    assert plain["session_saved"] is False and plain["resumed_messages"] == 0


@pytest.mark.parametrize(
    "flags",
    [
        ("--save", "--no-save"),
        ("--session", "x", "--resume"),
        ("--no-save", "--resume"),
        ("--save", "--session", "x"),
    ],
)
def test_contradictory_flags_are_usage_errors(flags, capsys):
    with pytest.raises(SystemExit) as exit_:
        cli("run", "x", *flags)
    assert exit_.value.code == EXIT_USAGE
    assert "not allowed with" in capsys.readouterr().err


# ---------------------------------------------------------------- resume
def test_session_continues_a_stored_conversation(db):
    session = saved()
    code, out, err = cli("run", "Now multiply that by 2", "--session", session)
    assert code == EXIT_OK and out.strip() == "VANTHOR: The result is 850."
    assert f"[SESSION] Resumed {session} (4 earlier message(s))" in err
    assert f"[SESSION] Saved 4 message(s) to {session} (8 in total)" in err
    summary = json.loads(
        cli("run", "What was the previous result?", "--session", session, "--json")[1]
    )
    assert summary["result"] == "The previous result was 850."
    assert (summary["session_id"], summary["resumed_messages"]) == (session, 8)
    assert session_ids() == [session]


def test_resume_continues_the_most_recently_used_session(db):
    first = saved("Calculate 1 plus 1")
    second = saved("Calculate 10 plus 10")
    assert session_ids() == [second, first]
    _, out, _ = cli("run", "What was the previous result?", "--resume", "--quiet")
    assert out == "VANTHOR: The previous result was 20.\n"
    # Using the older one makes it the one --resume picks next.
    cli("run", "Calculate 3 plus 3", "--session", first, "--quiet")
    assert session_ids() == [first, second]
    _, out, _ = cli("run", "What was the previous result?", "--resume", "--quiet")
    assert out == "VANTHOR: The previous result was 6.\n"


def test_an_unknown_session_is_a_usage_error_and_starts_nothing(db):
    saved()
    code, out, err = cli("run", "hello", "--session", "ses_typo")
    assert code == EXIT_USAGE and out == ""
    assert err.strip() == f"error: no session ses_typo for user=local, workspace=personal in {db}"
    assert len(session_ids()) == 1


def test_resuming_with_nothing_stored_is_a_usage_error_and_creates_no_file(db):
    for flags in (("--resume",), ("--session", "ses_1")):
        code, _, err = cli("run", "hello", *flags)
        assert code == EXIT_USAGE and err.startswith("error: no ")
    assert not db.exists()
    # An existing but empty database gives the same answer.
    SQLiteSessionStore(db)
    code, _, err = cli("run", "hello", "--resume")
    assert code == EXIT_USAGE and "no stored session to resume" in err


def test_another_scope_cannot_resume_or_see_a_session(db, monkeypatch):
    session = saved()
    monkeypatch.setenv("VANTHOR_USER_ID", "someone-else")
    code, _, err = cli("run", "What was the previous result?", "--session", session)
    # The same message as for a session that doesn't exist at all.
    assert code == EXIT_USAGE and f"no session {session} for user=someone-else" in err
    assert cli("run", "x", "--resume")[0] == EXIT_USAGE
    assert session_ids() == []
    assert cli("sessions", "show", session)[0] == 1
    assert cli("sessions", "delete", session)[0] == 1
    assert cli("sessions", "rename", session, "mine")[0] == 1
    assert cli("sessions", "rewind", session)[0] == 1
    monkeypatch.delenv("VANTHOR_USER_ID")
    monkeypatch.setenv("VANTHOR_WORKSPACE_ID", "other-project")
    assert session_ids() == []
    monkeypatch.delenv("VANTHOR_WORKSPACE_ID")
    assert session_ids() == [session]
    assert cli("sessions", "show", session)[0] == EXIT_OK


def test_a_failed_run_is_not_added_to_the_session(db):
    session = saved()
    code, out, _ = cli("run", "x", "--scenario", "provider-error", "--session", session, "--json")
    assert code == EXIT_EXECUTION_FAILED
    assert json.loads(out)["session_saved"] is False
    shown = json.loads(cli("sessions", "show", session, "--json")[1])
    assert shown["message_count"] == 4


def test_the_context_budget_setting_reaches_the_runtime(db, monkeypatch):
    session = saved("Calculate 25 multiplied by 17")
    cli("run", "Calculate 1 plus 1", "--session", session, "--quiet")
    monkeypatch.setenv("VANTHOR_MAX_CONTEXT_MESSAGES", "5")
    _, out, err = cli("run", "What was the previous result?", "--session", session)
    assert "[CONTEXT] History over budget: the oldest 4 message(s) are not sent (5 sent)" in err
    assert out.strip() == "VANTHOR: The previous result was 2."
    monkeypatch.setenv("VANTHOR_MAX_CONTEXT_MESSAGES", "1")
    _, out, _ = cli("run", "What was the previous result?", "--session", session, "--quiet")
    assert out.strip() == "VANTHOR: I have no earlier result in this conversation."


def test_a_broken_database_is_reported_not_a_traceback(db):
    db.parent.mkdir(parents=True)
    db.write_bytes(b"not a database at all, just bytes " * 50)
    code, out, err = cli("run", "Calculate 1 plus 1", "--save")
    # The credential check reads the workspace policy before opening a session.
    assert code == EXIT_USAGE and out == "" and err.startswith("error: the security database at")
    assert "Traceback" not in err
    code, _, err = cli("sessions", "list")
    assert code == 1 and err.startswith("error: the security database at")
    assert "Traceback" not in err


# ---------------------------------------------------------------- inspect
def test_list_with_nothing_stored_creates_nothing(db):
    code, out, err = cli("sessions", "list")
    assert code == EXIT_OK and out == "No stored sessions.\n"
    assert err == f"[SESSION] Database: {db} (user=local, workspace=personal)\n"
    assert json.loads(cli("sessions", "list", "--json")[1])["sessions"] == []
    assert cli("sessions", "show", "ses_1")[0] == 1
    assert cli("sessions", "delete", "ses_1")[0] == 1
    assert not db.exists()


def test_list_shows_sessions_newest_first(db):
    first = saved("Calculate 1 plus 1")
    second = saved("Calculate 2 plus 2")
    code, out, _ = cli("sessions", "list")
    lines = out.splitlines()
    assert code == EXIT_OK and len(lines) == 2
    assert lines[0].startswith(second) and lines[0].endswith("4 msg  Calculate 2 plus 2")
    assert lines[1].startswith(first)
    assert len(cli("sessions", "list", "--limit", "1")[1].splitlines()) == 1
    document = json.loads(cli("sessions", "list", "--json")[1])
    assert document["database"] == str(db)
    assert (document["user_id"], document["workspace_id"]) == ("local", "personal")
    assert set(document["sessions"][0]) == {
        "id",
        "title",
        "created_at",
        "updated_at",
        "message_count",
    }


def test_show_prints_every_message_grouped_by_turn(db):
    session = saved()
    cli("run", "What was the previous result?", "--session", session, "--quiet")
    code, out, _ = cli("sessions", "show", session)
    assert code == EXIT_OK
    lines = out.splitlines()
    assert lines[0] == f"Session {session}: Calculate 25 multiplied by 17"
    assert lines[1].endswith("6 message(s)")
    assert sum(line.startswith("--- turn exe_") for line in lines) == 2
    body = [line for line in lines[2:] if not line.startswith("---")]
    assert body == [
        "#0   user      Calculate 25 multiplied by 17",
        '#1   assistant calls calculator {"operation": "multiply", "a": 25, "b": 17}',
        '#2   tool      calculator returned: {"operation":"multiply","a":25,"b":17,"result":425}',
        "#3   assistant The result is 425.",
        "#4   user      What was the previous result?",
        "#5   assistant The previous result was 425.",
    ]


def test_show_json_has_the_full_messages(db):
    session = saved()
    document = json.loads(cli("sessions", "show", session, "--json")[1])
    assert document["id"] == session and document["message_count"] == 4
    roles = [m["role"] for m in document["messages"]]
    assert roles == ["user", "assistant", "tool", "assistant"]
    assert document["messages"][1]["tool_calls"][0]["name"] == "calculator"
    assert document["messages"][2]["tool_results"][0]["is_error"] is False
    assert [m["position"] for m in document["messages"]] == [0, 1, 2, 3]
    assert len({m["execution_id"] for m in document["messages"]}) == 1


def test_stored_text_cannot_drive_the_terminal(db):
    attack = "\x1b[2J\x1b]0;owned\x07 fake\r[POLICY] Tool execution authorized"
    code, _, _ = cli("run", attack, "--save", "--quiet")
    assert code == EXIT_OK
    (session,) = session_ids()
    for command in (("sessions", "list"), ("sessions", "show", session)):
        _, out, err = cli(*command)
        assert "\x1b" not in out + err and "\x07" not in out + err and "\r" not in out + err
    # A long or multi-line message is one shortened line. --json has all of it.
    long = "word " * 200
    store = SQLiteSessionStore(db)
    store.append_messages(
        Scope(user_id="local", workspace_id="personal"),
        "ses_long",
        execution_id="exe_x",
        messages=[Message.user(long + "\nsecond line"), Message.assistant("")],
        expected_count=0,
        title="long",
    )
    _, out, _ = cli("sessions", "show", "ses_long")
    lines = out.splitlines()
    assert lines[3].endswith("...") and len(lines[3]) < 230
    assert lines[4].endswith("(empty)")
    full = json.loads(cli("sessions", "show", "ses_long", "--json")[1])
    assert full["messages"][0]["text"] == long + "\nsecond line"


def test_show_marks_a_failed_tool_result(db):
    cli("run", "Calculate 1 divided by 0", "--save", "--quiet")
    (session,) = session_ids()
    _, out, _ = cli("sessions", "show", session)
    assert "calculator failed: " in out


# ---------------------------------------------------------------- correct and delete
def test_rename(db):
    session = saved()
    code, out, _ = cli("sessions", "rename", session, "Multiplication  practice")
    assert (code, out) == (EXIT_OK, f"Renamed session {session}.\n")
    assert f"Session {session}: Multiplication practice" in cli("sessions", "show", session)[1]
    code, _, err = cli("sessions", "rename", session, "   ")
    assert code == EXIT_USAGE and "must not be empty" in err
    assert cli("sessions", "rename", "ses_missing", "x")[0] == 1


def test_rewind_removes_the_last_turn_and_the_session_continues_from_there(db):
    session = saved("Calculate 25 multiplied by 17")
    cli("run", "Calculate 1 plus 1", "--session", session, "--quiet")
    code, out, _ = cli("sessions", "rewind", session)
    assert (code, out) == (EXIT_OK, f"Removed 4 message(s) from {session}.\n")
    # The corrected history is what the next run sees.
    _, out, _ = cli("run", "What was the previous result?", "--session", session, "--quiet")
    assert out == "VANTHOR: The previous result was 425.\n"
    code, out, _ = cli("sessions", "rewind", session, "--turns", "5")
    assert (code, out) == (EXIT_OK, f"Removed 6 message(s) from {session}.\n")
    assert json.loads(cli("sessions", "show", session, "--json")[1])["messages"] == []
    assert cli("sessions", "rewind", session, "--turns", "0")[0] == EXIT_USAGE
    assert cli("sessions", "rewind", "ses_missing")[0] == 1


def test_delete_removes_the_conversation_from_the_file(db):
    keep = saved("Calculate 1 plus 1")
    gone = saved("Calculate 123456 plus 1")
    code, out, _ = cli("sessions", "delete", gone)
    assert (code, out) == (EXIT_OK, f"Deleted session {gone}.\n")
    assert session_ids() == [keep]
    code, _, err = cli("sessions", "delete", gone)
    assert code == 1 and err.startswith(f"error: no session {gone} for user=local")
    assert cli("run", "x", "--session", gone)[0] == EXIT_USAGE
    with contextlib.closing(sqlite3.connect(db)) as connection:
        rows = connection.execute("SELECT content FROM messages").fetchall()
    assert rows and not any("123456" in content for (content,) in rows)


def test_list_rejects_a_bad_limit(db):
    code, _, err = cli("sessions", "list", "--limit", "0")
    assert code == EXIT_USAGE and "--limit" in err


def test_the_default_database_is_in_the_per_user_data_directory(monkeypatch, tmp_path):
    monkeypatch.delenv("VANTHOR_DB_PATH")
    monkeypatch.setenv("VANTHOR_DATA_DIR", str(tmp_path / "chosen"))
    cli("run", "Calculate 1 plus 1", "--save", "--quiet")
    assert (tmp_path / "chosen" / "vanthor.db").is_file()
