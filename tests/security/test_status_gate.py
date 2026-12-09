"""The operator view only looks (ADR-0024, section 7, and decisions 53 to
71): ``vanthor status`` and ``vanthor inbox`` open nothing that writes or
migrates, decide nothing, listen to nothing and send nothing.

Most of these read the source. One watches every connection the commands
open and tries to write through each (decision 63). That the database's
bytes stay as they were, for the current schema and every older one, and
beside a journal or a log a writer left, is in ``tests/unit/test_status.py``.
"""

from __future__ import annotations

import ast
import inspect
import io
import sqlite3
from pathlib import Path

import pytest

from vanthor.cli import forge as forge_cli
from vanthor.cli import proposals as proposals_cli
from vanthor.cli.main import build_parser, main
from vanthor.memory import sqlite_agents, sqlite_forge, sqlite_overview, sqlite_usage
from vanthor.memory.sqlite_agents import SQLiteAgentStore
from vanthor.memory.sqlite_forge import SQLiteForgeStore

SRC = Path(__file__).resolve().parents[2] / "src" / "vanthor"
SOURCE = (SRC / "cli" / "status.py").read_text(encoding="utf-8")
TREE = ast.parse(SOURCE)


def _imports(tree: ast.AST) -> set[str]:
    found: set[str] = set()
    for node in ast.walk(tree):
        if isinstance(node, ast.Import):
            found.update(alias.name for alias in node.names)
        elif isinstance(node, ast.ImportFrom) and node.module:
            found.add(node.module)
            found.update(f"{node.module}.{alias.name}" for alias in node.names)
    return found


def _called(tree: ast.AST) -> set[str]:
    """Every name something is called by: ``f(...)`` and ``x.f(...)``."""
    found: set[str] = set()
    for node in ast.walk(tree):
        if isinstance(node, ast.Call):
            if isinstance(node.func, ast.Attribute):
                found.add(node.func.attr)
            elif isinstance(node.func, ast.Name):
                found.add(node.func.id)
    return found


def test_the_view_imports_no_store_that_decides_and_nothing_that_speaks():
    imports = _imports(TREE)
    # The Forge store and the proposal store stay with their own commands:
    # the view is handed a function of each by cli/main.py.
    for name in imports:
        assert not name.startswith(
            (
                "vanthor.memory.sqlite_forge",
                "vanthor.memory.sqlite_proposals",
                "vanthor.memory.sqlite_knowledge",
                "vanthor.memory.sqlite_security",
                "vanthor.memory.sqlite_retention",
                "vanthor.cli.forge",
                "vanthor.cli.proposals",
                "vanthor.cli.approval",
                "vanthor.cli.stop",
                "vanthor.cli.security",
                "vanthor.runtime",
                "vanthor.gateway.factory",
                "vanthor.gateway.provider",
                "vanthor.plugins",
                "vanthor.forge",
            )
        ), name
    # No listener, no request, no process, no thread (decision 7).
    standard = {name.split(".")[0] for name in imports if not name.startswith("vanthor")}
    assert standard == {
        "__future__",
        "argparse",
        "collections",
        "dataclasses",
        "datetime",
        "decimal",
        "json",
        "pathlib",
        "time",
        "typing",
    }
    # Its own package's imports, whole: a new one is a decision.
    assert {name for name in imports if name.startswith("vanthor") and name.count(".") == 2} == {
        "vanthor.cli.budget",
        "vanthor.cli.worker",
        "vanthor.config.settings",
        "vanthor.core.errors",
        "vanthor.gateway.accounting",
        "vanthor.memory.Scope",
        "vanthor.memory.agents",
        "vanthor.memory.sqlite",
        "vanthor.memory.sqlite_agents",
        "vanthor.memory.sqlite_overview",
        "vanthor.memory.sqlite_usage",
        "vanthor.memory.usage",
        "vanthor.observability.events",
    }
    assert "os.environ" not in SOURCE and "getenv" not in SOURCE


def test_the_view_opens_only_what_reads_and_calls_only_what_looks():
    called = _called(TREE)
    # No store is constructed here and none that writes is opened.
    for name in called:
        assert not (name.startswith("SQLite") and name.endswith("Store")), name
    assert "open_store" not in SOURCE and "write=True" not in SOURCE
    assert "prepare" not in called and "transaction" not in called
    # What it asks of the agents' store: three looks. Each is a method
    # without a write transaction.
    asked = {"overview", "list_tasks", "list_agents"}
    for name in asked:
        assert "write=True" not in inspect.getsource(getattr(SQLiteAgentStore, name)), name
    # Nothing that changes an agent, a task, a budget, a proposal, an
    # assignment or the stop file is called by any name.
    forbidden = {
        "create_agent",
        "update_agent",
        "enqueue",
        "enqueue_once",
        "cancel_task",
        "cancel_tree",
        "retry_task",
        "claim",
        "finish",
        "heartbeat",
        "recover_expired",
        "next_due",
        "set_budget",
        "clear_budget",
        "release",
        "reserve",
        "settle",
        "accept",
        "reject",
        "approve",
        "approve_plan",
        "cancel",
        "start_push",
        "start_fix",
        "mark_sandbox",
        "unlink",
        "mkdir",
        "write_text",
        "write_bytes",
        "open",
        "confirm",
        "input",
        "readline",
    }
    assert not called & forbidden, sorted(called & forbidden)
    # The one thing it writes that is not a line of text: the two sequences
    # of a redraw, a constant, to a terminal, under --watch.
    assert SOURCE.count("\\x1b") == 2 and SOURCE.count("_CLEAR") == 2


def test_the_readers_the_view_added_open_the_database_for_reading_only():
    for function in (
        sqlite_usage.read_status,
        sqlite_usage.read_chain_use,
        sqlite_usage.read_report,
        sqlite_overview.read_workspaces,
        sqlite_overview.read_schema_version,
        # The two questions every look asks first (decision 63).
        sqlite_agents.has_agent_tables,
        sqlite_forge.has_forge_tables,
    ):
        source = inspect.getsource(function)
        assert "read_only=True" in source and "write=False" in source, function.__name__
        assert "write=True" not in source and "prepare" not in source, function.__name__
        # A missing file is answered before anything is opened.
        assert source.index("is_file()") < source.index("SQLiteDatabase("), function.__name__
    assert sqlite_usage._SQL_ROUTE_LINES_SINCE.startswith("SELECT ")
    # The one family of statements that is scoped to a user and not to a
    # workspace: it returns workspace names and nothing else.
    for table, statement in sqlite_overview._SQL_WORKSPACES_IN:
        before, after = statement.split(table)
        assert (before, after) == ("SELECT DISTINCT workspace_id FROM ", " WHERE user_id = ?")
    assert "sqlite3" not in inspect.getsource(sqlite_overview).replace("sqlite3``", "")


def test_every_connection_a_look_opens_can_not_write_whatever_it_is_told(tmp_path, monkeypatch):
    """The test above reads ``read_only=True`` in the source. This one asks
    SQLite: every connection that ``status``, ``inbox`` and ``usage`` open is
    handed a statement that writes, before the command gets it and with
    ``query_only`` off. A connection that takes it was not opened for
    reading only, whatever the source says (review M1: a read-write
    connection with ``PRAGMA query_only`` rolled a journal back)."""
    path = tmp_path / "data" / "vanthor.db"
    monkeypatch.setenv("VANTHOR_DB_PATH", str(path))
    SQLiteAgentStore(path)
    SQLiteForgeStore(path)
    before = path.read_bytes()
    real = sqlite3.connect
    opened: list[tuple[object, object]] = []
    took_a_write: list[object] = []
    refusals: list[str] = []

    def connect(database: object, *args: object, **named: object) -> sqlite3.Connection:
        connection = real(database, *args, **named)  # type: ignore[call-overload]
        opened.append((database, named.get("uri", False)))
        connection.execute("PRAGMA query_only = OFF")
        try:
            connection.execute("CREATE TABLE written_by_a_look (x)")
        except sqlite3.OperationalError as refused:
            refusals.append(str(refused))
        else:
            took_a_write.append(database)
        return connection

    monkeypatch.setattr(sqlite3, "connect", connect)
    looks = (
        ("status",),
        ("status", "--json"),
        ("status", "--all-workspaces"),
        ("inbox",),
        ("inbox", "--json"),
        ("usage",),
        ("usage", "--by", "route"),
    )
    for argv in looks:
        err = io.StringIO()
        assert main(list(argv), stdout=io.StringIO(), stderr=err) == 0, (argv, err.getvalue())
    monkeypatch.undo()

    assert len(opened) >= 3 * len(looks)
    assert took_a_write == []
    assert set(refusals) == {"attempt to write a readonly database"}
    for database, uri in opened:
        assert uri is True and isinstance(database, str), database
        assert database.startswith("file:///") and database.endswith("?mode=ro"), database
    assert path.read_bytes() == before
    assert sorted(each.name for each in path.parent.iterdir()) == [path.name]
    # The probe is not a formality: the connection a writing store opens takes it.
    writing = real(path)
    writing.execute("CREATE TABLE written_by_a_look (x)")
    writing.close()


@pytest.mark.parametrize("has_tables", ["has_agent_tables", "has_forge_tables"])
def test_asking_whether_a_stores_tables_exist_is_a_look_for_every_command(has_tables):
    """The two functions are called by commands that write, too, before
    their checks. They are still looks, and are written as one: a command
    that writes opens its writing store afterwards."""
    module = sqlite_agents if has_tables == "has_agent_tables" else sqlite_forge
    source = inspect.getsource(getattr(module, has_tables))
    assert source.count("SQLiteDatabase(") == 1 and "read_only=True" in source


def test_the_route_label_is_read_by_reports_only():
    """Decision 26: the label is for reports. The count of runs that moved
    on is one more report, and its one caller is the operator view."""
    callers = {
        path.relative_to(SRC).as_posix()
        for path in sorted(SRC.rglob("*.py"))
        if "read_chain_use" in path.read_text(encoding="utf-8")
    }
    assert callers == {"cli/status.py", "memory/sqlite_usage.py"}


def test_what_waits_at_a_gate_is_said_by_the_command_that_owns_the_gate():
    for module, looks in ((forge_cli, "list_assignments"), (proposals_cli, "list")):
        source = inspect.getsource(module.waiting)
        called = _called(ast.parse(source))
        assert "read_store" in called and "open_store" not in called, module.__name__
        store_calls = {
            node.func.attr
            for node in ast.walk(ast.parse(source))
            if isinstance(node, ast.Call)
            and isinstance(node.func, ast.Attribute)
            and isinstance(node.func.value, ast.Name)
            and node.func.value.id == "store"
        }
        assert store_calls == {looks}, module.__name__
        # A model's text is in neither: no requirement, no plan, no
        # proposal's text.
        attributes = {
            node.attr for node in ast.walk(ast.parse(source)) if isinstance(node, ast.Attribute)
        }
        assert not attributes & {"requirement", "text", "plan", "result", "objective"}
    # The two are handed over in one place.
    users = {
        path.relative_to(SRC).as_posix()
        for path in sorted(SRC.rglob("*.py"))
        if "vanthor.cli.status" in _imports(ast.parse(path.read_text(encoding="utf-8")))
        or "vanthor.cli.status.Waiting" in _imports(ast.parse(path.read_text(encoding="utf-8")))
    }
    assert users == {"cli/forge.py", "cli/main.py", "cli/proposals.py"}


def test_neither_command_has_an_option_that_decides_anything():
    parser = build_parser()
    commands = next(
        action.choices for action in parser._actions if getattr(action, "choices", None)
    )
    options = {
        name: {option for action in commands[name]._actions for option in action.option_strings}
        for name in ("status", "inbox")
    }
    assert options == {
        "status": {"-h", "--help", "--all-workspaces", "--watch", "--json"},
        "inbox": {"-h", "--help", "--limit", "--json"},
    }
    # And no sub-command: `inbox show`, `approve` and `decline` are slice 7.
    for name in ("status", "inbox"):
        assert not any(
            isinstance(action, type(parser._subparsers._group_actions[0]))
            for action in commands[name]._actions
        ), name


def test_the_view_shows_no_text_a_model_wrote_and_does_not_know_the_stop_file():
    attributes = {node.attr for node in ast.walk(TREE) if isinstance(node, ast.Attribute)}
    model_text = {
        "objective",
        "result",
        "error_message",
        "text",
        "requirement",
        "plan",
        "load_messages",
    }
    assert not attributes & model_text, sorted(attributes & model_text)
    # Whether runs are stopped is a question it is handed (cli/main.py).
    assert "stop_file" not in SOURCE.replace('"stop_file"', "") and "STOP" not in SOURCE
