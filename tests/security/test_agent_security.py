"""The v0.5 release gate and the invariants behind it (ADR-0020).

"Run an authorized background agent capable of completing bounded tasks
without an active interactive session."

The gate test runs the real CLI in separate processes that share one database
file and nothing else, with no terminal: nothing can be typed and nothing is
asked. The crash test lets a real worker die in the middle of a task. The
rest of the file holds the properties both depend on, each on its own, so
that a failure says which one broke.
"""

from __future__ import annotations

import ast
import json
import os
import subprocess
import sys
import time
from pathlib import Path

import pytest

from vanthor.cli.main import build_parser
from vanthor.memory import sqlite_agents, sqlite_schedules

REPO = Path(__file__).resolve().parents[2]
SRC = REPO / "src" / "vanthor"
DYING_WORKER = REPO / "tests" / "helpers" / "dying_worker.py"
EXIT_DIED = 77


@pytest.fixture
def vanthor(tmp_path: Path):
    """Run the real CLI in a new process with no terminal, against one database."""
    env = {
        key: value
        for key, value in os.environ.items()
        if not key.startswith("VANTHOR_") and key != "ANTHROPIC_API_KEY"
    }
    env |= {
        "VANTHOR_DB_PATH": str(tmp_path / "state" / "vanthor.db"),
        "PYTHONPATH": str(REPO / "src"),
        "PYTHONIOENCODING": "utf-8",
    }

    def call(
        *argv: str, workspace: str = "ops", script: Path | None = None
    ) -> subprocess.CompletedProcess[str]:
        command = (
            [sys.executable, "-m", "vanthor", *argv]
            if script is None
            else [
                sys.executable,
                str(script),
            ]
        )
        return subprocess.run(  # noqa: S603 - a fixed interpreter and test-chosen arguments
            command,
            env=env | {"VANTHOR_WORKSPACE_ID": workspace},
            cwd=tmp_path,
            capture_output=True,
            stdin=subprocess.DEVNULL,
            timeout=180,
            check=False,
            text=True,
            encoding="utf-8",
        )

    return call


def shown(vanthor, *argv: str, workspace: str = "ops") -> dict:
    result = vanthor(*argv, "--json", workspace=workspace)
    assert result.returncode == 0, result.stderr
    return json.loads(result.stdout)


# ================================================================ the release gate
def test_release_gate_a_background_agent_completes_bounded_tasks_with_nobody_there(vanthor):
    # --- Authorized: an agent exists only because a person confirmed it.
    refused = vanthor("agents", "create", "reporter", "--tool", "calculator")
    assert refused.returncode == 1 and "no terminal to ask on" in refused.stderr
    assert shown(vanthor, "agents", "list") == {"agents": []}
    created = vanthor(
        "agents", "create", "reporter", "--tool", "calculator", "--max-iterations", "4", "--yes"
    )
    assert created.returncode == 0, created.stderr

    # --- A person queues work and goes away.
    first = shown(vanthor, "agents", "enqueue", "reporter", "Calculate 25 multiplied by 17")["id"]
    second = shown(vanthor, "agents", "enqueue", "reporter", "Calculate 6 times 7")["id"]

    # --- Later, with no session and no terminal, a worker runs what is due
    #     and exits. This is the command cron or Task Scheduler starts.
    worked = vanthor("agents", "run-due")
    assert worked.returncode == 0, worked.stderr
    assert "[APPROVAL]" not in worked.stderr
    assert f"{first}  reporter  completed -> completed" in worked.stdout

    # --- The tasks were completed, and the answers are there for whoever
    #     looks afterwards, from another process.
    done = shown(vanthor, "agents", "task", first)
    assert done["status"] == "completed" and "425" in done["result"]
    assert "42" in shown(vanthor, "agents", "task", second)["result"]

    # --- Bounded: each run had the agent's stored limits, and used less.
    agent = shown(vanthor, "agents", "show", "reporter")
    assert agent["config"]["max_iterations"] == 4 and agent["config"]["max_attempts"] == 1
    (run,) = done["runs"]
    assert run["outcome"] == "completed" and run["iterations"] == 2 and run["tool_calls"] == 1

    # --- The agent has an identity that outlives every process: its
    #     history and its metrics are its own.
    history = shown(vanthor, "agents", "history", "--agent", "reporter")["runs"]
    assert [entry["task"] for entry in history] == [second, first]
    assert {entry["worker"] for entry in history} == {history[0]["worker"]}
    metrics = agent["metrics"]
    assert (metrics["runs"], metrics["completed"], metrics["success_rate"]) == (2, 2, 1.0)
    assert metrics["tasks"]["completed"] == 2 and metrics["model_calls"] == 4

    # --- The v0.4 controls applied: every decision is in the audit log, in
    #     one chain with the registration and the claims.
    records = shown(vanthor, "audit", "list", "--limit", "100")["records"]
    assert [record["type"] for record in records] == [
        "agent.created",
        "task.enqueued",
        "task.enqueued",
        "task.claimed",
        "policy.allowed",
        "task.finished",
        "task.claimed",
        "policy.allowed",
        "task.finished",
    ]
    assert vanthor("audit", "verify").returncode == 0

    # --- Never twice: another start of the worker finds nothing.
    again = vanthor("agents", "run-due")
    assert again.returncode == 0 and "Nothing is due" in again.stdout
    assert shown(vanthor, "agents", "show", "reporter")["metrics"]["runs"] == 2

    # --- Another workspace has no such agent, no such tasks, and a worker
    #     started there does nothing.
    assert shown(vanthor, "agents", "list", workspace="other") == {"agents": []}
    assert shown(vanthor, "agents", "tasks", workspace="other") == {"tasks": []}
    assert vanthor("agents", "task", first, workspace="other").returncode == 1
    elsewhere = vanthor("agents", "run-due", workspace="other")
    assert elsewhere.returncode == 0 and "Nothing is due" in elsewhere.stdout


def test_the_stop_file_and_a_disabled_agent_hold_background_work_without_losing_it(vanthor):
    assert vanthor("agents", "create", "reporter", "--tool", "calculator", "--yes").returncode == 0
    task = shown(vanthor, "agents", "enqueue", "reporter", "Calculate 2 plus 2")["id"]

    assert vanthor("stop").returncode == 0
    held = vanthor("agents", "run-due")
    assert held.returncode == 1 and "nothing was claimed" in held.stderr
    assert shown(vanthor, "agents", "task", task)["status"] == "queued"
    assert vanthor("stop", "--clear").returncode == 0

    assert vanthor("agents", "disable", "reporter").returncode == 0
    idle = vanthor("agents", "run-due")
    assert idle.returncode == 0 and "Nothing is due" in idle.stdout
    assert shown(vanthor, "agents", "task", task)["attempts"] == 0
    # Enabling again is a person's decision too.
    assert vanthor("agents", "enable", "reporter").returncode == 1
    assert vanthor("agents", "enable", "reporter", "--yes").returncode == 0

    assert vanthor("agents", "run-due").returncode == 0
    assert "4" in shown(vanthor, "agents", "task", task)["result"]


# ================================================================ a worker that dies
def test_a_task_whose_worker_died_is_neither_lost_nor_run_twice(vanthor):
    """A real worker claims a task and its process ends mid-run.

    The task had one attempt, so it must not be run again by anyone: it is
    taken back, shown as failed, and waits for a person. The task behind it
    in the queue is run exactly once. After a person's ``retry`` the first
    one runs and completes.
    """
    assert vanthor("agents", "create", "reporter", "--tool", "calculator", "--yes").returncode == 0
    doomed = shown(vanthor, "agents", "enqueue", "reporter", "Calculate 25 multiplied by 17")["id"]
    behind = shown(vanthor, "agents", "enqueue", "reporter", "Calculate 6 times 7")["id"]

    died = vanthor(script=DYING_WORKER)
    assert died.returncode == EXIT_DIED, died.stderr
    assert "DYING" in died.stderr and f"Claimed task {doomed}" in died.stderr
    held = shown(vanthor, "agents", "task", doomed)
    # Nothing reported the death. The task still says it is running.
    assert held["status"] == "running" and held["worker"].startswith("wrk_")
    assert held["runs"][0]["outcome"] == "running"

    # Other workers start, as cron would start them. Until the dead one's
    # lease has run out they leave its task alone.
    ran: list[dict] = []
    recovered: list[dict] = []
    deadline = time.monotonic() + 120
    while not recovered and time.monotonic() < deadline:
        start = vanthor("agents", "run-due", "--json")
        summary = json.loads(start.stdout)
        # The start that takes back a task with no attempts left says so with
        # its exit code: a task failed in it. Every other start exits 0.
        assert start.returncode == (1 if summary["recovered"] else 0), start.stderr
        ran += summary["tasks"]
        recovered += summary["recovered"]
        if not recovered:
            assert shown(vanthor, "agents", "task", doomed)["status"] == "running"
            time.sleep(0.5)
    assert recovered == [{"task": doomed, "agent": "reporter", "status": "failed"}]
    # The task behind it ran once, and the doomed one was not run again.
    assert [(entry["task"], entry["status"]) for entry in ran] == [(behind, "completed")]

    lost = shown(vanthor, "agents", "task", doomed)
    assert lost["status"] == "failed" and lost["error_code"] == "lease_expired"
    assert lost["result"] is None and lost["worker"] is None
    assert [run["outcome"] for run in lost["runs"]] == ["abandoned"]
    assert shown(vanthor, "agents", "run-due")["tasks"] == []  # and it stays that way

    assert vanthor("agents", "retry", doomed).returncode == 0
    retried = shown(vanthor, "agents", "run-due")
    assert [(entry["task"], entry["status"]) for entry in retried["tasks"]] == [
        (doomed, "completed")
    ]
    final = shown(vanthor, "agents", "task", doomed)
    assert "425" in final["result"]
    assert [run["outcome"] for run in final["runs"]] == ["completed", "abandoned"]
    types = [r["type"] for r in shown(vanthor, "audit", "list", "--limit", "100")["records"]]
    assert types.count("task.lease_expired") == 1 and types.count("task.requeued") == 1
    assert types.count("task.claimed") == 3 and types.count("task.finished") == 2
    assert vanthor("audit", "verify").returncode == 0


# ================================================================ who can reach what
def _imports(path: Path) -> set[str]:
    found: set[str] = set()
    for node in ast.walk(ast.parse(path.read_text(encoding="utf-8"))):
        if isinstance(node, ast.Import):
            found.update(alias.name for alias in node.names)
        elif isinstance(node, ast.ImportFrom) and node.module and not node.level:
            found.add(node.module)
            found.update(f"{node.module}.{alias.name}" for alias in node.names)
    return found


def _callers(names: set[str]) -> dict[str, set[str]]:
    """For each method name, the files of src/ that call something by it."""
    found: dict[str, set[str]] = {name: set() for name in names}
    for path in sorted(SRC.rglob("*.py")):
        relative = path.relative_to(SRC).as_posix()
        if relative in {"memory/sqlite_agents.py", "memory/sqlite_schedules.py"}:
            continue  # where they are defined
        for node in ast.walk(ast.parse(path.read_text(encoding="utf-8"))):
            if (
                isinstance(node, ast.Call)
                and isinstance(node.func, ast.Attribute)
                and node.func.attr in names
            ):
                found[node.func.attr].add(relative)
    return found


def test_agents_and_the_queue_are_changed_by_a_persons_commands_only():
    by_a_person = {
        "create_agent",
        "update_agent",
        "enqueue",
        "enqueue_once",
        "cancel_task",
        "retry_task",
    }
    expected = {name: {"cli/agents.py"} for name in by_a_person}
    # One named exception (ADR-0024, founder decision 17, section 19): the
    # assistant's `hand_off` tool queues one ordinary task through the same
    # `enqueue`, only after a person at the terminal was shown the agent and
    # the whole objective and said yes, with that person's account as the
    # actor. `enqueue` and nothing else: `vanthor chat` creates and changes
    # no agent, and cancels and retries nothing. A third caller is an ADR.
    expected["enqueue"] = {"cli/agents.py", "cli/chat.py"}
    assert _callers(by_a_person) == expected


def test_schedules_are_changed_by_a_persons_commands_and_fired_by_the_worker_only():
    by_a_person = {"create_schedule", "update_schedule", "disable_schedule"}
    assert _callers(by_a_person) == {name: {"cli/schedules.py"} for name in by_a_person}
    assert _callers({"fire_due"}) == {"fire_due": {"cli/worker.py"}}
    # The one function that inserts a task row is used by the stores that
    # queue and nothing else: a person's enqueue and a trigger's firing
    # (sqlite_agents), a schedule's firing (sqlite_schedules) and, since
    # v0.6, a delegation (sqlite_delegation, ADR-0021). And since v0.7
    # slice 3 the forge store (sqlite_forge, ADR-0022, section 17): the one
    # task of a stage, queued in the write in which a person approves a
    # requirement or a plan. There is no other way for a task to come into
    # being.
    users = {
        path.relative_to(SRC).as_posix()
        for path in sorted(SRC.rglob("*.py"))
        if "insert_task" in path.read_text(encoding="utf-8")
    }
    assert users == {
        "memory/sqlite_agents.py",
        "memory/sqlite_delegation.py",
        "memory/sqlite_forge.py",
        "memory/sqlite_schedules.py",
    }


def test_only_the_worker_claims_extends_and_finishes_a_task():
    by_the_worker = {"claim", "heartbeat", "finish", "recover_expired", "next_due"}
    assert _callers(by_the_worker) == {name: {"cli/worker.py"} for name in by_the_worker}


def test_nothing_below_the_cli_can_reach_the_registry_or_the_queue():
    """No tool, no plugin, no provider and not the runtime: a model's output
    is handled by code that has no way to an agent or a task."""
    for path in sorted(SRC.rglob("*.py")):
        package = path.relative_to(SRC).parts[0]
        if package in {"cli", "memory"}:
            continue
        for name in _imports(path):
            assert not name.startswith(
                (
                    "vanthor.memory.agents",
                    "vanthor.memory.sqlite_agents",
                    "vanthor.memory.schedules",
                    "vanthor.memory.sqlite_schedules",
                )
            ), path
            assert name.split(".")[-1] not in {
                "AgentRegistry",
                "TaskQueue",
                "SQLiteAgentStore",
                "AgentConfig",
                "ScheduleStore",
                "SQLiteScheduleStore",
            }, path
    agent = (SRC / "runtime" / "agent.py").read_text(encoding="utf-8")
    for word in (
        "lease_token",
        "heartbeat",
        "enqueue",
        "create_agent",
        "update_agent",
        "create_schedule",
        "update_schedule",
        "disable_schedule",
        "fire_due",
    ):
        assert word not in agent, word
    # And the memory package's own front door does not hand them out either.
    init = (SRC / "memory" / "__init__.py").read_text(encoding="utf-8")
    assert "agents" not in init and "schedule" not in init


def test_no_tool_and_no_run_option_names_an_agent_a_task_or_the_queue():
    from vanthor.tools.builtin import builtin_registry

    assert builtin_registry().names() == ["calculator"]
    run_options = vars(build_parser().parse_args(["run", "x"]))
    assert not any("agent" in name or "task" in name for name in run_options)


def test_the_worker_asks_nobody_and_reads_no_input():
    """A background run must behave the same under cron and on a terminal."""
    tree = ast.parse((SRC / "cli" / "worker.py").read_text(encoding="utf-8"))
    names = {node.id for node in ast.walk(tree) if isinstance(node, ast.Name)}
    attributes = {node.attr for node in ast.walk(tree) if isinstance(node, ast.Attribute)}
    for word in ("ConsoleApprover", "confirm", "is_interactive", "input", "stdin"):
        assert word not in names, word
    for word in ("isatty", "readline", "stdin", "confirm"):
        assert word not in attributes, word
    arguments = {
        argument.arg
        for node in ast.walk(tree)
        if isinstance(node, ast.FunctionDef | ast.AsyncFunctionDef)
        for argument in (*node.args.args, *node.args.kwonlyargs)
    }
    assert "stdin" not in arguments and "answers" not in arguments
    # The command line of the worker has nothing that approves a tool: an
    # approval is stored with the agent, by a person, with a record.
    for command in ("run-due", "work"):
        options = vars(build_parser().parse_args(["agents", command]))
        assert not any("approve" in name or "yes" in name for name in options), command


def test_the_agent_modules_open_no_listener_and_start_nothing():
    for relative in (
        "cli/worker.py",
        "cli/agents.py",
        "cli/schedules.py",
        "memory/agents.py",
        "memory/sqlite_agents.py",
        "memory/schedules.py",
        "memory/sqlite_schedules.py",
    ):
        path = SRC / relative
        imported = {name.split(".")[0] for name in _imports(path)}
        assert not imported & {
            "socket",
            "socketserver",
            "http",
            "asyncio",
            "multiprocessing",
            "subprocess",
            "selectors",
            "signal",
            "sched",
            "atexit",
        }, relative
        tree = ast.parse(path.read_text(encoding="utf-8"))
        attributes = {node.attr for node in ast.walk(tree) if isinstance(node, ast.Attribute)}
        assert not attributes & {"listen", "bind", "serve_forever", "start_server", "fork"}, (
            relative
        )
    # One thread, and it is the lease keeper's: nothing else runs beside a task.
    source = (SRC / "cli" / "worker.py").read_text(encoding="utf-8")
    assert source.count("threading.Thread(") == 1 and "daemon=True" in source
    # The loop of `agents work` waits and looks again. It does not sleep on
    # its own: the one wait is the stop request's, which a signal ends.
    assert "time.sleep(pause)" in source and source.count("sleep(") == 1


def test_the_agent_statements_are_constants_that_name_the_scope():
    statements = {
        name: value
        for name, value in vars(sqlite_agents).items()
        if name.startswith("_SQL_")
        and name
        not in {"_SQL_AGENT_COLUMNS", "_SQL_TASK_COLUMNS", "_SQL_RUN_COLUMNS", "_SQL_TABLE_EXISTS"}
    }
    assert len(statements) >= 20
    for name, sql in statements.items():
        assert "{" not in sql and "%s" not in sql, name
        if sql.startswith("INSERT"):
            assert "(user_id, workspace_id, " in sql, name
        else:
            assert "WHERE user_id = ? AND workspace_id = ?" in sql, name
        # An agent, a task and a run are never deleted.
        assert not sql.startswith(("DELETE", "DROP")), name
    # Every statement that ends or extends a claim names what it expects to
    # find: a task that is running (and, for the worker's own writes, its token).
    for name in ("_SQL_EXTEND_LEASE", "_SQL_END_CLAIM"):
        assert "status = 'running'" in statements[name], name
    assert "lease_token = ?" in statements["_SQL_EXTEND_LEASE"]
    assert "status = 'queued'" in statements["_SQL_CLAIM_TASK"].split("WHERE")[1]
    # The token is read in one place, to be compared, and is in no record.
    with_token = [
        name
        for name, sql in statements.items()
        if sql.startswith("SELECT") and "lease_token" in sql
    ]
    assert with_token == ["_SQL_GET_LEASE"]
    tree = ast.parse((SRC / "memory" / "sqlite_agents.py").read_text(encoding="utf-8"))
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
    assert seen >= 20


def _store_methods(module: str, store: str) -> tuple[set[str], set[str]]:
    """The methods of a store that open a write transaction, and those that
    append to the audit log: directly, or through ``insert_task``."""
    tree = ast.parse((SRC / "memory" / module).read_text(encoding="utf-8"))
    body = next(
        node.body for node in tree.body if isinstance(node, ast.ClassDef) and node.name == store
    )
    recorded = {
        method.name
        for method in body
        if isinstance(method, ast.FunctionDef)
        and any(
            isinstance(node, ast.Call)
            and getattr(node.func, "id", "") in {"append_record", "insert_task"}
            for node in ast.walk(method)
        )
    }
    writers = {
        method.name
        for method in body
        if isinstance(method, ast.FunctionDef)
        and any(
            isinstance(node, ast.keyword)
            and node.arg == "write"
            and isinstance(node.value, ast.Constant)
            and node.value.value is True
            for node in ast.walk(method)
        )
    }
    return writers, recorded


def test_a_claim_and_its_end_are_written_with_their_audit_record():
    """Each method that changes a task appends to the audit log inside its
    own write transaction: there is no path that changes one without."""
    writers, recorded = _store_methods("sqlite_agents.py", "SQLiteAgentStore")
    # A heartbeat only moves a lease's end. Everything else leaves a record.
    assert writers - recorded == {"heartbeat"}
    # ``_enqueue`` is what ``enqueue`` and ``enqueue_once`` both are.
    assert recorded == {
        "create_agent",
        "update_agent",
        "_enqueue",
        "claim",
        "finish",
        "recover_expired",
        "cancel_task",
        # Slice 2 of v0.6 (ADR-0021, section 15.3): a person's cancel of a
        # whole tree. One more writer, with a record per task it cancels.
        "cancel_tree",
        "retry_task",
    }
    # A task row is inserted in one function, and that function appends the
    # record itself, in the transaction it was handed.
    tree = ast.parse((SRC / "memory" / "sqlite_agents.py").read_text(encoding="utf-8"))
    insert = next(
        node
        for node in tree.body
        if isinstance(node, ast.FunctionDef) and node.name == "insert_task"
    )
    called = {
        getattr(node.func, "id", "") for node in ast.walk(insert) if isinstance(node, ast.Call)
    }
    assert "append_record" in called
    source = (SRC / "memory" / "sqlite_agents.py").read_text(encoding="utf-8")
    assert source.count("_SQL_INSERT_TASK,") == 1


def test_a_schedule_and_its_firing_are_written_with_their_audit_record():
    """Storing a schedule, changing one and firing one each append to the
    audit log in the transaction that makes the change. There is no write
    to a schedule without a record."""
    writers, recorded = _store_methods("sqlite_schedules.py", "SQLiteScheduleStore")
    assert (
        writers
        == recorded
        == {
            "create_schedule",
            "update_schedule",
            "disable_schedule",
            "fire_due",
        }
    )
    # What a look does to a schedule besides firing it (switching it off
    # after too many failures, realigning it after a wrong clock) is written
    # by two functions the look calls inside its transaction. Each appends
    # its own record, next to the statement that makes the change.
    tree = ast.parse((SRC / "memory" / "sqlite_schedules.py").read_text(encoding="utf-8"))
    for name, statement in (
        ("_count_last_task", "_SQL_AUTO_DISABLE_SCHEDULE"),
        ("_realign", "_SQL_MOVE_SCHEDULE"),
    ):
        function = next(
            node for node in tree.body if isinstance(node, ast.FunctionDef) and node.name == name
        )
        names = {node.id for node in ast.walk(function) if isinstance(node, ast.Name)}
        assert {"append_record", statement} <= names, name


def test_the_schedule_statements_are_constants_that_name_the_scope():
    statements = {
        name: value
        for name, value in vars(sqlite_schedules).items()
        if name.startswith("_SQL_") and name not in {"_SQL_SCHEDULE_COLUMNS", "_SQL_TABLE_EXISTS"}
    }
    assert len(statements) >= 6
    for name, sql in statements.items():
        assert "{" not in sql and "%s" not in sql, name
        if sql.startswith("INSERT"):
            assert "(user_id, workspace_id, " in sql, name
        else:
            assert "WHERE user_id = ? AND workspace_id = ?" in sql, name
        # A schedule is never deleted either.
        assert not sql.startswith(("DELETE", "DROP")), name
    # A firing moves a schedule on only from the moment it was read at, and
    # only while it is enabled.
    advance = statements["_SQL_ADVANCE_SCHEDULE"]
    assert "status = 'enabled'" in advance and advance.rstrip().endswith("next_fire_at = ?")
    # Only an enabled schedule of an enabled agent is ever looked at, so
    # only one of those is ever due.
    due = statements["_SQL_LOOK_SCHEDULES"]
    assert due.count("status = 'enabled'") == 2
    # And every other write a look makes is to an enabled schedule too. A
    # person's switching off is the one write that needs no more than the ID.
    for name in ("_SQL_MOVE_SCHEDULE", "_SQL_AUTO_DISABLE_SCHEDULE", "_SQL_DISABLE_SCHEDULE"):
        assert "AND id = ? AND status = 'enabled'" in statements[name], name
    tree = ast.parse((SRC / "memory" / "sqlite_schedules.py").read_text(encoding="utf-8"))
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
    assert seen >= 6
