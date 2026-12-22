"""Slice 4 of v0.5, through the real CLI and by reading the source
(ADR-0020, section 12).

Two kinds of test. One runs the commands in separate processes with no
terminal, as cron would. The others read the source: who may prune, what a
statement that deletes may say, and who may bind a ledger to an agent. They
are rules about the code, and they fail when the code stops following them.
"""

from __future__ import annotations

import ast
import json
import os
import sqlite3
import subprocess
import sys
from pathlib import Path

import pytest

from vanthor.cli.main import build_parser
from vanthor.memory import sqlite_retention
from vanthor.security.secrets import RESERVED_VARIABLES

REPO = Path(__file__).resolve().parents[2]
SRC = REPO / "src" / "vanthor"
SUM = "Calculate 25 multiplied by 17"
DEADLINE_SECONDS = 180
OVER = ("'completed'", "'failed'", "'cancelled'")


class Vanthor:
    """The real CLI, each call a new process with no terminal."""

    def __init__(self, tmp_path: Path) -> None:
        self.cwd = tmp_path
        self.db = tmp_path / "state" / "vanthor.db"
        prices = tmp_path / "prices.json"
        entry = {
            "provider": "mock",
            "model": "mock-arithmetic-1",
            "input_per_million": "1000000",
            "output_per_million": "1000000",
        }
        prices.write_text(json.dumps({"currency": "USD", "prices": [entry]}), encoding="utf-8")
        self.env = {
            key: value
            for key, value in os.environ.items()
            # Nothing of the harness's own configuration and none of its
            # credentials, whatever happens to be set where the tests run.
            if not key.startswith(("VANTHOR_", "ANTHROPIC_", "OPENAI_", "OLLAMA_"))
            and key not in RESERVED_VARIABLES
        } | {
            "VANTHOR_DB_PATH": str(self.db),
            "VANTHOR_WORKSPACE_ID": "ops",
            "VANTHOR_PRICE_TABLE": str(prices),
            "PYTHONPATH": str(REPO / "src"),
            "PYTHONIOENCODING": "utf-8",
        }

    def __call__(self, *argv: str) -> subprocess.CompletedProcess[str]:
        return subprocess.run(  # noqa: S603 - a fixed interpreter and test-chosen arguments
            [sys.executable, "-m", "vanthor", *argv],
            env=self.env,
            cwd=self.cwd,
            stdin=subprocess.DEVNULL,
            capture_output=True,
            timeout=DEADLINE_SECONDS,
            check=False,
            text=True,
            encoding="utf-8",
        )

    def ok(self, *argv: str) -> str:
        result = self(*argv)
        assert result.returncode == 0, result.stderr
        return result.stdout

    def shown(self, *argv: str) -> dict:
        return json.loads(self.ok(*argv, "--json"))

    def sql(self, statement: str, *values: object) -> list[tuple]:
        connection = sqlite3.connect(self.db)
        try:
            rows = connection.execute(statement, values).fetchall()
            connection.commit()
            return rows
        finally:
            connection.close()


@pytest.fixture
def vanthor(tmp_path: Path) -> Vanthor:
    return Vanthor(tmp_path)


# ================================================================ end to end
def test_old_work_is_pruned_and_an_agent_is_held_to_its_budget_with_nobody_there(vanthor):
    vanthor.ok("agents", "create", "reporter", "--tool", "calculator", "--budget-day", "100000",
               "--yes")  # fmt: skip
    vanthor.ok("agents", "create", "other", "--tool", "calculator", "--yes")
    old = vanthor.shown("agents", "enqueue", "reporter", SUM)["id"]
    assert vanthor("agents", "run-due", "--quiet").returncode == 0
    waiting = vanthor.shown("agents", "enqueue", "reporter", SUM)["id"]
    # A real process has a real clock, and a prune removes nothing younger
    # than an hour. So the test moves the finished task into the past by
    # hand: the one thing here that is not done through the CLI.
    vanthor.sql("UPDATE agent_tasks SET finished_at = '2020-01-01T00:00:00.000000+00:00' "
                "WHERE id = ?", old)  # fmt: skip
    records = vanthor.sql("SELECT sequence, hash FROM audit_log ORDER BY sequence")

    # Without --apply: a look. Without --yes and without a terminal: nothing.
    look = vanthor.shown("agents", "prune", "--older-than", "30d", "--events-older-than", "7d")
    assert look["applied"] is False and (look["tasks"], look["runs"]) == (1, 1)
    refused = vanthor("agents", "prune", "--older-than", "30d", "--apply")
    assert refused.returncode == 1 and "there is no terminal to ask on" in refused.stderr
    assert vanthor.shown("agents", "task", old)["status"] == "completed"
    assert vanthor.sql("SELECT sequence, hash FROM audit_log ORDER BY sequence") == records

    removed = vanthor.shown("agents", "prune", "--older-than", "30d", "--apply", "--yes")
    assert removed["applied"] is True and removed["by_status"] == {"completed": 1}
    assert removed["events"] == look["events"] > 0
    # The old task is gone with its run and its events. The queued one is
    # untouched, and no other table lost a row.
    assert vanthor.sql("SELECT id, status FROM agent_tasks") == [(waiting, "queued")]
    assert vanthor.sql("SELECT COUNT(*) FROM agent_runs") == [(0,)]
    assert vanthor.sql("SELECT COUNT(*) FROM agent_run_events") == [(0,)]
    assert vanthor.sql("SELECT COUNT(*) FROM usage_runs") == [(1,)]
    # Every audit record from before is there, byte for byte, with one more
    # that says what was removed, and the chain still verifies.
    after = vanthor.sql("SELECT sequence, hash FROM audit_log ORDER BY sequence")
    assert after[: len(records)] == records and len(after) == len(records) + 1
    (pruned,) = vanthor.sql("SELECT type, data FROM audit_log ORDER BY sequence DESC LIMIT 1")
    assert pruned[0] == "retention.pruned" and json.loads(pruned[1])["tasks"] == 1
    assert vanthor("audit", "verify").returncode == 0

    # The budget. A real process has a real clock, so nothing here may
    # depend on which UTC day a run was counted for (review L6: "what it
    # spent today is all it gets today" broke when the test ran across
    # midnight). A budget of 0 holds on every day: the model has a price.
    assert vanthor.sql("SELECT agent_id, status FROM usage_runs") == [("reporter", "settled")]
    vanthor.ok("agents", "update", "reporter", "--budget-day", "0", "--yes")
    free = vanthor.shown("agents", "enqueue", "other", SUM)["id"]
    start = vanthor("agents", "run-due", "--json", "--quiet")
    summary = json.loads(start.stdout)
    assert start.returncode == 1
    assert [(task["task"], task["status"]) for task in summary["tasks"]] == [(free, "completed")]
    assert [entry["agent"] for entry in summary["over_budget"]] == ["reporter"]
    assert vanthor.shown("agents", "task", waiting)["status"] == "queued"
    assert vanthor.sql("SELECT COUNT(*) FROM usage_runs WHERE agent_id = 'reporter'") == [(1,)]


# ================================================================ who may prune
def sources() -> list[Path]:
    return sorted(SRC.rglob("*.py"))


def relative(path: Path) -> str:
    return path.relative_to(SRC).as_posix()


def imports(path: Path) -> set[str]:
    names: set[str] = set()
    for node in ast.walk(ast.parse(path.read_text(encoding="utf-8"))):
        if isinstance(node, ast.Import):
            names.update(alias.name for alias in node.names)
        elif isinstance(node, ast.ImportFrom) and node.module:
            names.add(node.module)
            names.update(f"{node.module}.{alias.name}" for alias in node.names)
    return names


def callers(names: set[str]) -> dict[str, set[str]]:
    found: dict[str, set[str]] = {name: set() for name in names}
    for path in sources():
        for node in ast.walk(ast.parse(path.read_text(encoding="utf-8"))):
            if (
                isinstance(node, ast.Call)
                and isinstance(node.func, ast.Attribute)
                and node.func.attr in names
            ):
                found[node.func.attr].add(relative(path))
    return found


def test_only_the_prune_command_prunes():
    assert callers({"prune", "preview"}) == {
        "prune": {"cli/prune.py"},
        "preview": {"cli/prune.py"},
    }
    for path in sources():
        names = imports(path)
        if relative(path) in {"cli/prune.py", "memory/sqlite_retention.py"}:
            continue
        assert not any(
            name.startswith(("vanthor.memory.retention", "vanthor.memory.sqlite_retention"))
            for name in names
        ), path
        assert not {name.split(".")[-1] for name in names} & {
            "SQLiteRetention",
            "Retention",
            "PruneRequest",
        }, path
    # The memory package's front door does not hand it out, and the worker,
    # which runs with nobody there, has no way to it.
    assert "retention" not in (SRC / "memory" / "__init__.py").read_text(encoding="utf-8")
    worker = (SRC / "cli" / "worker.py").read_text(encoding="utf-8")
    assert "prune" not in worker and "retention" not in worker
    runtime = (SRC / "runtime" / "agent.py").read_text(encoding="utf-8")
    assert "prune" not in runtime and "retention" not in runtime


def test_no_tool_and_no_worker_option_can_prune():
    from vanthor.tools.builtin import builtin_registry

    assert builtin_registry().names() == ["calculator"]
    parser = build_parser()
    for command in (["run", "x"], ["agents", "run-due"], ["agents", "work"]):
        options = vars(parser.parse_args(command))
        assert not any("prune" in name or "older" in name for name in options), command
    # And a prune does nothing unless both words are there.
    prune = vars(parser.parse_args(["agents", "prune", "--older-than", "1d"]))
    assert prune["apply"] is False and prune["yes"] is False


# ================================================================ what a delete may say
def statements() -> dict[str, str]:
    return {
        name: value
        for name, value in vars(sqlite_retention).items()
        if name.startswith("_SQL_") and name != "_SQL_TABLE_EXISTS"
    }


def test_a_task_a_run_and_an_event_are_deleted_in_one_module_only():
    for path in sources():
        if relative(path) == "memory/sqlite_retention.py":
            continue
        text = path.read_text(encoding="utf-8")
        for table in (
            "agent_tasks",
            "agent_runs",
            "agent_run_events",
            # The recorded tool calls of a task (ADR-0031): they decide
            # whether it may run again, so nothing else may remove one.
            "agent_task_effects",
            "agents ",
            "audit_log",
        ):
            assert f"DELETE FROM {table}" not in text, (path, table)  # noqa: S608 - text match, no query
    deleting = {name: sql for name, sql in statements().items() if sql.startswith("DELETE")}
    assert sorted(deleting) == [
        "_SQL_DELETE_TASK",
        "_SQL_DELETE_TASK_EFFECTS",
        "_SQL_DELETE_TASK_EVENTS",
        "_SQL_DELETE_TASK_RUNS",
    ]
    for name, sql in deleting.items():
        # Each one says, in its own text, that the task it is about is over.
        # Not only the statement that chooses the tasks.
        assert all(status in sql for status in OVER), name
        assert "'queued'" not in sql and "'running'" not in sql, name
        assert "WHERE user_id = ? AND workspace_id = ?" in sql, name


def test_no_statement_of_a_prune_names_the_audit_log_the_ledger_or_an_agent():
    found = statements()
    assert len(found) >= 10
    for name, sql in found.items():
        assert "{" not in sql and "%s" not in sql, name
        for table in (
            "audit_log",
            "usage_runs",
            "usage_models",
            "workspace_budgets",
            "workspace_policies",
            "sessions",
            "messages",
            "documents",
        ):
            assert table not in sql, (name, table)
        assert "user_id = ? AND " in sql or sql.startswith("INSERT"), name
        assert "workspace_id = ?" in sql or sql.startswith("INSERT"), name
        assert not sql.startswith(("DROP", "UPDATE", "ALTER")), name
        # An agent, a schedule and a trigger are never removed.
        for table in ("agents", "agent_schedules", "agent_triggers"):
            assert f"DELETE FROM {table}" not in sql, (name, table)  # noqa: S608 - text match, no query
    # The one insert is the key a pruned task leaves behind.
    inserts = [name for name, sql in found.items() if sql.startswith("INSERT")]
    assert inserts == ["_SQL_KEEP_KEY"]
    assert "(user_id, workspace_id, " in found["_SQL_KEEP_KEY"]
    # No cascade does the work unseen: the three deletes are written down.
    assert "CASCADE" not in "".join(found.values())
    tree = ast.parse((SRC / "memory" / "sqlite_retention.py").read_text(encoding="utf-8"))
    seen = 0
    for node in ast.walk(tree):
        if (
            isinstance(node, ast.Call)
            and isinstance(node.func, ast.Attribute)
            and node.func.attr in {"execute", "executemany", "executescript"}
        ):
            seen += 1
            assert node.func.attr == "execute"
            assert isinstance(node.args[0], ast.Name) and node.args[0].id.startswith("_SQL_")
    assert seen >= 10


def test_the_tables_a_prune_empties_have_no_cascade_to_surprise_it():
    from vanthor.memory.sqlite import MIGRATIONS

    for migration in MIGRATIONS:
        if migration.version < 7:
            continue
        for statement in migration.statements:
            assert "ON DELETE" not in statement, migration.version


def test_the_only_write_of_a_prune_appends_its_audit_record():
    tree = ast.parse((SRC / "memory" / "sqlite_retention.py").read_text(encoding="utf-8"))
    body = next(
        node.body
        for node in tree.body
        if isinstance(node, ast.ClassDef) and node.name == "SQLiteRetention"
    )
    writers, recorded = set(), set()
    for method in body:
        if not isinstance(method, ast.FunctionDef):
            continue
        for node in ast.walk(method):
            if (
                isinstance(node, ast.keyword)
                and node.arg == "write"
                and isinstance(node.value, ast.Constant)
                and node.value.value is True
            ):
                writers.add(method.name)
            if isinstance(node, ast.Call) and getattr(node.func, "id", "") == "append_record":
                recorded.add(method.name)
    assert writers == {"prune"} and recorded == {"prune"}


# ================================================================ budgets
def test_only_the_worker_binds_a_ledger_to_an_agent():
    assert callers({"for_agent", "agent_periods"}) == {
        "for_agent": {"cli/worker.py"},
        "agent_periods": {"cli/worker.py"},
    }
    # An agent's budget is part of the agent: it is changed where an agent
    # is changed, by a person's command, and nowhere else.
    setters = {
        relative(path)
        for path in sources()
        if relative(path).startswith("cli/")
        and ('"budget_day"' in (text := path.read_text(encoding="utf-8")) or "budget_day=" in text)
    }
    assert setters == {"cli/agents.py"}
    worker = (SRC / "cli" / "worker.py").read_text(encoding="utf-8")
    assert "update_agent" not in worker and "create_agent" not in worker
    # The runtime still knows a ledger only as something to reserve with and
    # settle, and nothing of agents' budgets.
    runtime = (SRC / "runtime" / "agent.py").read_text(encoding="utf-8")
    for word in ("for_agent", "agent_periods", "AgentAllowance", "budget_day", "budget_month"):
        assert word not in runtime, word


def test_the_agents_check_is_inside_the_reservation():
    """Not beside it: the agent's budget is compared in the transaction that
    writes the reservation, after the workspace's own check."""
    tree = ast.parse((SRC / "memory" / "sqlite_usage.py").read_text(encoding="utf-8"))
    store = next(
        node
        for node in tree.body
        if isinstance(node, ast.ClassDef) and node.name == "SQLiteUsageStore"
    )
    reserve = next(
        node for node in store.body if isinstance(node, ast.FunctionDef) and node.name == "reserve"
    )
    (block,) = [node for node in reserve.body if isinstance(node, ast.With)]
    called = [
        node.func.id
        for node in ast.walk(block)
        if isinstance(node, ast.Call) and isinstance(node.func, ast.Name)
    ]
    assert "_admit" in called and "_admit_agent" in called
    source = ast.get_source_segment(
        (SRC / "memory" / "sqlite_usage.py").read_text(encoding="utf-8"), block
    )
    assert source is not None
    assert source.index("_admit(") < source.index("_admit_agent(") < source.index("_SQL_INSERT_RUN")
    assert "write=True" in source


def test_slice_4_adds_nothing_that_listens_runs_or_evaluates():
    for name in (
        "memory/retention.py",
        "memory/sqlite_retention.py",
        "cli/prune.py",
    ):
        names = imports(SRC / name)
        for forbidden in ("socket", "subprocess", "pickle", "threading", "asyncio", "http"):
            assert not any(n == forbidden or n.startswith(forbidden + ".") for n in names), name
        text = (SRC / name).read_text(encoding="utf-8")
        for word in ("eval(", "exec(", "os.system"):
            assert word not in text, (name, word)
        # Nothing waits, with one exception that is the point of it: the
        # command lets other writers in between two writes of a large prune.
        assert text.count("sleep(") == (1 if name == "cli/prune.py" else 0), name
    # memory/ still imports nothing above it for this.
    for name in ("memory/retention.py", "memory/sqlite_retention.py"):
        assert not any(
            n.startswith(("vanthor.cli", "vanthor.runtime", "vanthor.security", "vanthor.gateway"))
            for n in imports(SRC / name)
        ), name
