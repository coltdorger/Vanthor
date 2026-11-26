"""Security invariants of persistent sessions (ADR-0016).

* One scope (user and workspace) can never read, change or delete another's
  sessions, through any method of the store.
* Every SQL statement names the scope, and none is built from values.
* Stored data can't become instructions: no system messages, in or out.
* Nothing but conversation content reaches the database.
"""

from __future__ import annotations

import ast
import contextlib
import sqlite3
from pathlib import Path

import pytest

import vanthor.memory.sqlite as sqlite_module
from tests.conftest import Harness
from vanthor.core.errors import SessionConflict
from vanthor.core.messages import Message
from vanthor.gateway.mock import ArithmeticMockProvider
from vanthor.memory import Scope, SQLiteSessionStore
from vanthor.runtime.state import ExecutionState
from vanthor.security.policy import AllowlistPolicy

SRC = Path(__file__).resolve().parents[2] / "src" / "vanthor"

ALICE = Scope(user_id="alice", workspace_id="shared")
BOB = Scope(user_id="bob", workspace_id="shared")
ALICE_OTHER_WORKSPACE = Scope(user_id="alice", workspace_id="private")
OUTSIDERS = [BOB, ALICE_OTHER_WORKSPACE]

SECRET = "alice's secret plan"


@pytest.fixture
def store(tmp_path: Path) -> SQLiteSessionStore:
    store = SQLiteSessionStore(tmp_path / "vanthor.db")
    store.append_messages(
        ALICE,
        "ses_1",
        execution_id="exe_a",
        messages=[Message.user(SECRET), Message.assistant("Noted.")],
        expected_count=0,
        title=SECRET,
    )
    return store


def alice_is_untouched(store: SQLiteSessionStore) -> bool:
    record = store.get_session(ALICE, "ses_1")
    texts = [item.message.text for item in store.load_messages(ALICE, "ses_1")]
    return record is not None and record.title == SECRET and texts == [SECRET, "Noted."]


@pytest.mark.parametrize("outsider", OUTSIDERS, ids=["other-user", "other-workspace"])
def test_another_scope_cannot_read_a_session(store, outsider):
    # Not found, exactly as for an ID that doesn't exist anywhere.
    assert store.get_session(outsider, "ses_1") is None
    assert store.load_messages(outsider, "ses_1") == ()
    assert store.list_sessions(outsider) == ()


@pytest.mark.parametrize("outsider", OUTSIDERS, ids=["other-user", "other-workspace"])
def test_another_scope_cannot_change_or_delete_a_session(store, outsider):
    assert store.rename_session(outsider, "ses_1", "mine now") is False
    assert store.rewind_session(outsider, "ses_1", turns=5) == 0
    assert store.delete_session(outsider, "ses_1") is False
    assert alice_is_untouched(store)


@pytest.mark.parametrize("outsider", OUTSIDERS, ids=["other-user", "other-workspace"])
def test_another_scope_cannot_append_to_a_session(store, outsider):
    # Guessing the right message count doesn't help: for the outsider the
    # session doesn't exist, so "it has 2 messages" is simply wrong.
    with pytest.raises(SessionConflict):
        store.append_messages(
            outsider,
            "ses_1",
            execution_id="exe_b",
            messages=[Message.user("injected")],
            expected_count=2,
            title="x",
        )
    assert alice_is_untouched(store)


@pytest.mark.parametrize("outsider", OUTSIDERS, ids=["other-user", "other-workspace"])
def test_the_same_session_id_in_two_scopes_is_two_sessions(store, outsider):
    # The outsider can use the same ID, and gets a session of their own.
    store.append_messages(
        outsider,
        "ses_1",
        execution_id="exe_b",
        messages=[Message.user("my own question"), Message.assistant("My own answer.")],
        expected_count=0,
        title="mine",
    )
    assert [m.message.text for m in store.load_messages(outsider, "ses_1")] == [
        "my own question",
        "My own answer.",
    ]
    assert [r.title for r in store.list_sessions(outsider)] == ["mine"]
    assert alice_is_untouched(store)
    # Deleting one leaves the other.
    assert store.delete_session(outsider, "ses_1") is True
    assert alice_is_untouched(store)
    assert store.delete_session(ALICE, "ses_1") is True
    assert store.list_sessions(ALICE) == ()


def test_listing_never_mixes_scopes(store):
    for scope, name in [(BOB, "ses_b1"), (BOB, "ses_b2"), (ALICE_OTHER_WORKSPACE, "ses_p")]:
        store.append_messages(
            scope,
            name,
            execution_id="exe",
            messages=[Message.user("hi"), Message.assistant("Hello.")],
            expected_count=0,
            title=name,
        )
    assert {r.id for r in store.list_sessions(ALICE)} == {"ses_1"}
    assert {r.id for r in store.list_sessions(BOB)} == {"ses_b1", "ses_b2"}
    assert {r.id for r in store.list_sessions(ALICE_OTHER_WORKSPACE)} == {"ses_p"}
    assert all(r.scope == BOB for r in store.list_sessions(BOB))


def test_a_runtime_in_another_scope_does_not_see_the_conversation(tmp_path):
    """End to end: the model of one scope is never shown another scope's history."""
    store = SQLiteSessionStore(tmp_path / "vanthor.db")

    def run(objective: str, user: str, workspace: str):
        harness = Harness(ArithmeticMockProvider(), sessions=store)
        return harness.run(objective, session_id="ses_1", user_id=user, workspace_id=workspace)

    assert run("Calculate 25 multiplied by 17", "alice", "shared").result == "The result is 425."
    # Same session ID, same database, different user or workspace: no history.
    for user, workspace in [("bob", "shared"), ("alice", "private")]:
        other = run("What was the previous result?", user, workspace)
        assert other.history_length == 0
        assert other.result == "I have no earlier result in this conversation."
    # And alice herself does see it.
    again = run("What was the previous result?", "alice", "shared")
    assert again.history_length == 4 and again.result == "The previous result was 425."


def test_a_scope_that_is_not_a_valid_identifier_fails_the_run(tmp_path):
    store = SQLiteSessionStore(tmp_path / "vanthor.db")
    harness = Harness(ArithmeticMockProvider(), sessions=store)
    execution = harness.run(user_id="alice' OR '1'='1", workspace_id="shared")
    assert execution.state is ExecutionState.FAILED and execution.error_code == "storage_error"
    assert execution.model_calls == 0  # it failed before the model was asked anything


# ---------------------------------------------------------------- the SQL itself
def _statements() -> dict[str, str]:
    return {
        name: value
        for name, value in vars(sqlite_module).items()
        if name.startswith("_SQL_") and name != "_SQL_SESSION_COLUMNS"
    }


def test_every_statement_names_the_scope():
    statements = _statements()
    assert len(statements) >= 10
    for name, sql in statements.items():
        if sql.startswith("INSERT"):
            assert "(user_id, workspace_id, " in sql, name
        else:
            assert "WHERE user_id = ? AND workspace_id = ?" in sql, name


def test_statements_are_constants_with_bound_parameters():
    """No SQL is assembled at run time: every execute() gets a constant."""
    tree = ast.parse((SRC / "memory" / "sqlite.py").read_text(encoding="utf-8"))
    # Transaction control, with nothing in it but keywords and one fixed name:
    # the transaction itself, and the savepoint of one step inside it
    # (``SQLiteDatabase.step``, the review of v0.5 slice 2).
    fixed = {
        "BEGIN",
        "BEGIN IMMEDIATE",
        "COMMIT",
        "ROLLBACK",
        "SAVEPOINT step",
        "ROLLBACK TO step",
        "RELEASE step",
    }
    seen = 0
    for node in ast.walk(tree):
        if not (
            isinstance(node, ast.Call)
            and isinstance(node.func, ast.Attribute)
            and node.func.attr in {"execute", "executemany", "executescript"}
        ):
            continue
        seen += 1
        assert node.func.attr != "executescript"
        sql = node.args[0]
        if isinstance(sql, ast.Name):
            # A module constant, or one statement of a migration.
            assert sql.id.startswith("_SQL_") or sql.id == "statement", ast.dump(sql)
        elif isinstance(sql, ast.Constant):
            assert sql.value in fixed or sql.value.startswith("PRAGMA "), sql.value
        else:
            # BEGIN or BEGIN IMMEDIATE, chosen by a flag.
            assert isinstance(sql, ast.IfExp), ast.dump(sql)
            assert {sql.body.value, sql.orelse.value} <= fixed  # type: ignore[attr-defined]
    assert seen >= 15
    # The module's own constants hold no placeholders other than "?".
    for name, sql in _statements().items():
        assert "{" not in sql and "%s" not in sql, name


def test_only_the_adapter_touches_sqlite():
    offenders = []
    for path in sorted(SRC.rglob("*.py")):
        for node in ast.walk(ast.parse(path.read_text(encoding="utf-8"))):
            names: list[str] = []
            if isinstance(node, ast.Import):
                names = [alias.name for alias in node.names]
            elif isinstance(node, ast.ImportFrom):
                names = [node.module or ""]
            if any(name.split(".")[0] == "sqlite3" for name in names):
                offenders.append(path.relative_to(SRC).as_posix())
    assert offenders == ["memory/sqlite.py"]


def test_memory_depends_only_on_core():
    for path in sorted((SRC / "memory").rglob("*.py")):
        for node in ast.walk(ast.parse(path.read_text(encoding="utf-8"))):
            if isinstance(node, ast.ImportFrom) and (node.module or "").startswith("vanthor"):
                assert node.module.startswith(("vanthor.core", "vanthor.memory")), (
                    path.name,
                    node.module,
                )
            if isinstance(node, ast.Import):
                assert not any(alias.name.startswith("vanthor") for alias in node.names)


# ---------------------------------------------------------------- what is stored
def test_credentials_and_settings_never_reach_the_database(tmp_path, monkeypatch):
    key = "sk-ant-not-a-real-key-0123456789"
    monkeypatch.setenv("ANTHROPIC_API_KEY", key)
    monkeypatch.setenv("VANTHOR_PRICE_TABLE", str(tmp_path / "prices.json"))
    db = tmp_path / "vanthor.db"
    harness = Harness(ArithmeticMockProvider(), sessions=SQLiteSessionStore(db))
    assert harness.run(session_id="ses_1").succeeded
    content = db.read_bytes()
    assert b"Calculate 25 multiplied by 17" in content  # the conversation is there
    for absent in (key.encode(), b"ANTHROPIC", b"prices.json", b"VANTHOR_"):
        assert absent not in content
    # And the only columns are the documented ones.
    with contextlib.closing(sqlite3.connect(db)) as connection:
        columns = {row[1] for row in connection.execute("PRAGMA table_info(messages)")}
    assert columns == {
        "user_id",
        "workspace_id",
        "session_id",
        "position",
        "execution_id",
        "created_at",
        "role",
        "content",
    }


def test_the_system_prompt_is_not_stored(tmp_path):
    db = tmp_path / "vanthor.db"
    store = SQLiteSessionStore(db)
    harness = Harness(ArithmeticMockProvider(), sessions=store)
    harness.run(session_id="ses_1")
    roles = {
        item.message.role.value
        for item in store.load_messages(Scope(user_id="local", workspace_id="personal"), "ses_1")
    }
    assert roles == {"user", "assistant", "tool"}
    assert b"permissioned harness" not in db.read_bytes()


def test_replayed_history_cannot_grant_a_tool(tmp_path):
    """A stored conversation full of calculator calls doesn't authorize one."""
    store = SQLiteSessionStore(tmp_path / "vanthor.db")
    allowed = Harness(ArithmeticMockProvider(), sessions=store)
    assert allowed.run(session_id="ses_1").result == "The result is 425."

    denied = Harness(ArithmeticMockProvider(), policy=AllowlistPolicy([]), sessions=store)
    execution = denied.run("Now multiply that by 2", session_id="ses_1")
    assert execution.history_length == 4
    result = execution.messages[-2].tool_results[0]
    assert result.is_error and "permission_denied" in result.content
