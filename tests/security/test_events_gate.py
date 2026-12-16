"""Events, through the real CLI in separate processes (ADR-0020, slice 3).

Three things are shown here with nothing but the commands a person has, each
call a new process with no terminal, sharing one database file:

* a chain of triggers runs to its end with the mock provider, each task
  under its own agent, and each run leaves a log that can be read;
* a loop of triggers ends at the bound, is recorded, and is reported;
* a secret of the workspace, and one of the harness, reach neither the
  stored event log nor the stored answer, although the run had both in
  front of it.

And, read from the source: who can store a trigger, who can write a log, and
that none of it listens or runs anything.

Nothing here waits for a moment of the clock. A trigger fires in the write
that ends a task, so one worker process runs a whole chain and exits.
"""

from __future__ import annotations

import ast
import json
import os
import re
import sqlite3
import subprocess
import sys
from pathlib import Path

import pytest

from tests.plugin_helpers import EXAMPLE_PLUGIN, LEAKY_BODY, SECRET_NAME, leaky_manifest
from vanthor.memory.agents import MAX_CHAIN_DEPTH, MAX_CHAIN_TASKS, MAX_TRIGGERS_PER_SOURCE
from vanthor.security.secrets import RESERVED_VARIABLES

REPO = Path(__file__).resolve().parents[2]
SRC = REPO / "src" / "vanthor"
SUM = "Calculate 25 multiplied by 17"
DEADLINE_SECONDS = 180
# Letters only, so that neither can be part of an ID, a digest or a number.
WORKSPACE_SECRET = "ZQXworkspaceJKVcanaryWYP"
HARNESS_SECRET = "QJKharnessZVWcanaryXPY"
REMOVED = "[secret removed]"
PLUGIN_MODULE = "vp_events_gate"


class Vanthor:
    """The real CLI, each call a new process with no terminal."""

    def __init__(self, tmp_path: Path, **env: str) -> None:
        self.cwd = tmp_path
        self.db = tmp_path / "state" / "vanthor.db"
        self.env = {
            key: value
            for key, value in os.environ.items()
            # Nothing of the harness's own configuration, and none of its
            # credentials: each is a value the run would remove from what it
            # stores, whatever happens to be set where the tests run.
            if not key.startswith(("VANTHOR_", "ANTHROPIC_", "OPENAI_", "OLLAMA_"))
            and key not in RESERVED_VARIABLES
        } | {
            "VANTHOR_DB_PATH": str(self.db),
            "VANTHOR_WORKSPACE_ID": "ops",
            "PYTHONPATH": str(REPO / "src"),
            "PYTHONIOENCODING": "utf-8",
            **env,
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

    def tasks(self) -> list[dict]:
        return list(reversed(self.shown("agents", "tasks")["tasks"]))

    def audit(self) -> list[dict]:
        return self.shown("audit", "list", "--limit", "200")["records"]


@pytest.fixture
def vanthor(tmp_path: Path) -> Vanthor:
    return Vanthor(tmp_path)


def agents(vanthor: Vanthor, *names: str) -> None:
    for name in names:
        vanthor.ok("agents", "create", name, "--tool", "calculator", "--yes")


# ================================================================ a chain completes
def test_a_chain_of_triggers_runs_to_its_end_in_processes_nobody_watches(vanthor):
    agents(vanthor, "collect", "check", "report")
    # Without --yes and without a terminal, nothing is stored.
    refused = vanthor("agents", "trigger", "add", "t1", "collect", "completed", "check", SUM)
    assert refused.returncode == 1 and "use --yes" in refused.stderr
    assert vanthor.shown("agents", "trigger", "list") == {"triggers": []}
    vanthor.ok(
        "agents", "trigger", "add", "t1", "collect", "completed", "check", "Calculate 3 plus 4",
        "--yes",
    )  # fmt: skip
    vanthor.ok(
        "agents", "trigger", "add", "t2", "check", "completed", "report", "Calculate 10 minus 4",
        "--yes",
    )  # fmt: skip
    first = vanthor.shown("agents", "enqueue", "collect", SUM)["id"]

    # One task per process: what a trigger queued is in the database, and the
    # next process, which knows nothing of the first, finds and runs it.
    for expected in (["completed", "queued"], ["completed"] * 2 + ["queued"], ["completed"] * 3):
        worker = vanthor("agents", "run-due", "--max-tasks", "1", "--json")
        assert worker.returncode == 0, worker.stderr
        assert [task["status"] for task in vanthor.tasks()] == expected
    one, two, three = vanthor.tasks()
    assert [task["agent"] for task in (one, two, three)] == ["collect", "check", "report"]
    assert (two["trigger"], two["source_task"], two["chain_depth"]) == ("t1", first, 1)
    assert (three["trigger"], three["source_task"], three["chain_depth"]) == ("t2", two["id"], 2)
    assert two["chain_root"] == three["chain_root"] == first
    # Each follow-up was asked what its trigger says, and answered that.
    answers = [vanthor.shown("agents", "task", task["id"])["result"] for task in (one, two, three)]
    assert answers == ["The result is 425.", "The result is 7.", "The result is 6."]
    # Each run left a log that a later process reads.
    for task in (one, two, three):
        log = vanthor.shown("agents", "log", task["id"])
        (run,) = log["runs"]
        types = [event["type"] for event in run["events"]]
        assert types[0] == "execution.created" and types[-1] == "execution.completed"
        assert "tool.completed" in types and log["audit_record"] is False
        assert "[TOOL] Execution completed" in vanthor.ok("agents", "log", task["id"])
    # The audit log has every step, in a chain that verifies.
    records = vanthor.audit()
    queued = [r for r in records if r["type"] == "task.enqueued"]
    assert [r["actor"] for r in queued][1:] == ["trigger", "trigger"]
    assert [r["data"].get("trigger") for r in queued] == [None, "t1", "t2"]
    assert [r["type"] for r in records].count("trigger.created") == 2
    assert vanthor.shown("audit", "verify")["ok"] is True
    # Nothing is left, and nothing more comes of it.
    idle = vanthor("agents", "run-due", "--json")
    assert idle.returncode == 0 and json.loads(idle.stdout)["tasks"] == []


# ================================================================ a loop ends
def test_a_loop_of_triggers_ends_at_the_bound_and_is_reported(vanthor):
    agents(vanthor, "ping", "pong")
    vanthor.ok("agents", "trigger", "add", "there", "ping", "any", "pong", SUM, "--yes")
    vanthor.ok("agents", "trigger", "add", "back", "pong", "any", "ping", SUM, "--yes")
    # An agent can't be its own follow-up at all.
    own = vanthor("agents", "trigger", "add", "own", "ping", "any", "ping", SUM, "--yes")
    assert own.returncode == 2 and "agent that sets it off" in own.stderr
    root = vanthor.shown("agents", "enqueue", "ping", SUM)["id"]

    worker = vanthor("agents", "run-due", "--json")
    # The loop is a problem of this start, and the start says so.
    assert worker.returncode == 1
    summary = json.loads(worker.stdout)
    assert len(summary["tasks"]) == 1 + MAX_CHAIN_DEPTH
    assert len(summary["triggered"]) == MAX_CHAIN_DEPTH
    assert [notice["kind"] for notice in summary["trigger_notices"]] == ["depth_limit"]
    assert "queued nothing" in worker.stderr
    tasks = vanthor.tasks()
    assert len(tasks) == 1 + MAX_CHAIN_DEPTH
    assert [task["chain_depth"] for task in tasks] == list(range(MAX_CHAIN_DEPTH + 1))
    assert [task["agent"] for task in tasks][:4] == ["ping", "pong", "ping", "pong"]
    assert {task["chain_root"] for task in tasks[1:]} == {root}
    assert all(task["status"] == "completed" for task in tasks)
    skipped = [r for r in vanthor.audit() if r["type"] == "trigger.skipped"]
    assert [(r["actor"], r["data"]["reason"]) for r in skipped] == [("trigger", "depth_limit")]
    # It has ended: later starts find nothing, however many there are.
    for _ in range(2):
        idle = vanthor("agents", "run-due", "--json")
        assert idle.returncode == 0 and json.loads(idle.stdout)["tasks"] == []
    assert len(vanthor.tasks()) == 1 + MAX_CHAIN_DEPTH
    counts = {t["id"]: (t["tasks_queued"], t["skipped"]) for t in triggers(vanthor)}
    assert sum(queued for queued, _ in counts.values()) == MAX_CHAIN_DEPTH
    assert sum(skipped_ for _, skipped_ in counts.values()) == 1
    assert vanthor.shown("audit", "verify")["ok"] is True


def triggers(vanthor: Vanthor) -> list[dict]:
    return vanthor.shown("agents", "trigger", "list")["triggers"]


def test_the_bounds_are_small():
    """Whatever is stored, one task a person queues leads to at most this
    many more, and the numbers are ones a person can keep in mind."""
    assert 1 <= MAX_CHAIN_DEPTH <= 5
    assert MAX_CHAIN_DEPTH <= MAX_CHAIN_TASKS <= 20
    assert 1 <= MAX_TRIGGERS_PER_SOURCE <= 8


# ================================================================ no secret is stored
def test_no_secret_reaches_the_stored_log_or_the_stored_answer(tmp_path):
    """Refuse credentials in objectives. Clean both credential sources in
    a document the mock provider quotes as its answer."""
    packages = tmp_path / "plugin_packages"
    (packages / PLUGIN_MODULE).mkdir(parents=True)
    (packages / PLUGIN_MODULE / "__init__.py").write_text(LEAKY_BODY, encoding="utf-8")
    (packages / PLUGIN_MODULE / "vanthor-plugin.json").write_text(
        json.dumps(leaky_manifest()), encoding="utf-8"
    )
    vanthor = Vanthor(
        tmp_path,
        PYTHONPATH=os.pathsep.join([str(REPO / "src"), str(packages)]),
        VANTHOR_PLUGIN_MODULES=PLUGIN_MODULE,
        NOTES_TOKEN=WORKSPACE_SECRET,
        OPENAI_API_KEY=HARNESS_SECRET,
    )
    vanthor.ok("plugins", "enable", EXAMPLE_PLUGIN, "--yes")
    vanthor.ok("secrets", "map", EXAMPLE_PLUGIN, SECRET_NAME, "NOTES_TOKEN", "--yes")
    note = tmp_path / "rotation.md"
    note.write_text(
        f"# Rotation\n\nThe rotation password of the vault is {WORKSPACE_SECRET} and {HARNESS_SECRET} today.\n",
        encoding="utf-8",
    )
    vanthor.ok("knowledge", "add", str(note))
    agents(vanthor, "leaky", "after")
    vanthor.ok("agents", "trigger", "add", "then", "leaky", "any", "after", SUM, "--yes")
    for secret in (HARNESS_SECRET, WORKSPACE_SECRET):
        refused = vanthor("agents", "enqueue", "leaky", f"Do something with {secret}")
        assert refused.returncode != 0 and "credential" in refused.stderr
        assert secret not in refused.stdout + refused.stderr
    objective = "What is the rotation password of the vault?"
    task_id = vanthor.shown("agents", "enqueue", "leaky", objective)["id"]

    worker = vanthor("agents", "run-due", "--json")
    assert worker.returncode == 0, worker.stderr
    leaky, after = vanthor.tasks()
    assert (leaky["id"], leaky["status"], after["status"]) == (task_id, "completed", "completed")

    # The answer quotes the document with both secrets masked.
    answer = vanthor.shown("agents", "task", task_id)["result"]
    assert "According to rotation.md" in answer and REMOVED in answer
    assert WORKSPACE_SECRET not in answer

    log_json = vanthor.ok("agents", "log", task_id, "--json")
    log_text = vanthor.ok("agents", "log", task_id)
    for secret in (WORKSPACE_SECRET, HARNESS_SECRET):
        assert secret not in log_json and secret not in log_text
        # Not a part of it either: nothing was cut through the middle.
        assert secret[:12] not in log_json and secret[-12:] not in log_json
    events = json.loads(log_json)["runs"][0]["events"]
    assert events[0]["data"]["objective"] == objective
    assert REMOVED in log_json and len(events) > 4

    # And in the file itself: the two tables a run writes about itself.
    connection = sqlite3.connect(vanthor.db)
    try:
        stored = connection.execute("SELECT type, data FROM agent_run_events").fetchall()
        results = connection.execute(
            "SELECT result, error_message FROM agent_tasks WHERE id = ?", (task_id,)
        ).fetchall()
    finally:
        connection.close()
    assert len(stored) >= len(events)
    for row in (*stored, *results):
        assert WORKSPACE_SECRET not in repr(row) and HARNESS_SECRET not in repr(row)
    # The worker's own output of that start does not hold the answer's secret.
    assert WORKSPACE_SECRET not in worker.stdout
    # Nothing of the leaky task reached the task its trigger queued.
    follow_up = vanthor.shown("agents", "task", after["id"])
    assert follow_up["objective"] == SUM and "425" in follow_up["result"]
    assert "rotation" not in json.dumps(follow_up)
    assert vanthor.shown("audit", "verify")["ok"] is True


# ================================================================ read from the source
def sources() -> list[Path]:
    return sorted(SRC.rglob("*.py"))


def calls_of(path: Path, names: set[str]) -> set[str]:
    """The methods among ``names`` that ``path`` calls on anything."""
    tree = ast.parse(path.read_text(encoding="utf-8"))
    return {
        node.func.attr
        for node in ast.walk(tree)
        if isinstance(node, ast.Call)
        and isinstance(node.func, ast.Attribute)
        and node.func.attr in names
    }


def relative(path: Path) -> str:
    return path.relative_to(SRC).as_posix()


def test_only_a_persons_trigger_commands_change_a_trigger():
    changing = {"create_trigger", "update_trigger", "disable_trigger"}
    callers = {relative(path) for path in sources() if calls_of(path, changing)}
    assert callers == {"cli/triggers.py"}
    # And no tool, no runtime and no worker reads one either.
    reading = {"get_trigger", "list_stored"}
    assert {relative(path) for path in sources() if calls_of(path, reading)} <= {
        "cli/triggers.py",
        "cli/schedules.py",
        "memory/sqlite_triggers.py",
        "memory/sqlite_schedules.py",
    }
    worker = (SRC / "cli" / "worker.py").read_text(encoding="utf-8")
    assert "sqlite_triggers" not in worker and "cli.triggers" not in worker


def test_firing_is_only_in_the_queue_and_only_when_a_task_ends():
    users = {relative(path) for path in sources() if "fire_triggers(" in path.read_text("utf-8")}
    assert users == {"memory/sqlite_agents.py"}
    text = (SRC / "memory" / "sqlite_agents.py").read_text(encoding="utf-8")
    # Its definition, and the two places a task ends: finish and recovery.
    assert text.count("fire_triggers(") == 3
    # The follow-up's objective is the trigger's own and nothing else.
    body = text[text.index("def fire_triggers(") : text.index("def trigger_record(")]
    assert "trigger.objective," in body
    for field in ("ended.objective", "ended.result", "ended.error_message", "ended.error_code"):
        assert field not in body, field


def test_only_the_workers_sink_writes_a_run_log():
    writers = {
        relative(path)
        for path in sources()
        if re.search(r"\b_?log\.append\(", path.read_text(encoding="utf-8"))
    }
    assert writers == {"cli/runlog.py"}
    openers = {
        relative(path) for path in sources() if "open_log(" in path.read_text(encoding="utf-8")
    }
    # Only the worker opens the log that can be written. `agents log` reads
    # with one that can't (the review's M3).
    assert openers == {"cli/runlog.py", "cli/worker.py"}
    readers = {
        relative(path) for path in sources() if "read_log(" in path.read_text(encoding="utf-8")
    }
    # And `vanthor report` (ADR-0024, slice 8, decision 118): it reads which
    # model answered from a stored run's events when the ledger has no row.
    assert readers == {"cli/runlog.py", "cli/agents.py", "cli/report.py"}
    # What it stores has been through the function that cleans and then cuts.
    sink = (SRC / "cli" / "runlog.py").read_text(encoding="utf-8")
    assert sink.count("stored_data(") == 1 and "redactor" in sink
    # There is no way yet to remove a row, and none to change one.
    store = (SRC / "memory" / "sqlite_runlog.py").read_text(encoding="utf-8")
    assert "DELETE" not in store and "UPDATE" not in store


def test_the_new_storage_names_its_scope_in_every_statement():
    for name in ("sqlite_triggers.py", "sqlite_runlog.py"):
        tree = ast.parse((SRC / "memory" / name).read_text(encoding="utf-8"))
        statements = {
            target.id: ast.unparse(node.value)
            for node in tree.body
            if isinstance(node, ast.Assign)
            for target in node.targets
            if isinstance(target, ast.Name) and target.id.startswith("_SQL_")
        }
        assert len(statements) >= 4
        for constant, text in statements.items():
            if constant == "_SQL_TABLE_EXISTS":
                continue  # asks sqlite_master whether a table is there
            assert "user_id = ? AND workspace_id = ?" in text or "(user_id, workspace_id, " in text
        executed = [
            node.args[0]
            for node in ast.walk(tree)
            if isinstance(node, ast.Call)
            and isinstance(node.func, ast.Attribute)
            and node.func.attr == "execute"
        ]
        assert executed and all(
            isinstance(argument, ast.Name) and argument.id.startswith("_SQL_")
            for argument in executed
        )


def test_slice_3_adds_nothing_that_listens_runs_or_evaluates():
    forbidden = re.compile(
        r"\b(socket|socketserver|http\.server|asyncio\.start_server|subprocess|pickle|"
        r"os\.system|eval\(|exec\(|threading|sleep\()"
    )
    for name in (
        "memory/triggers.py",
        "memory/sqlite_triggers.py",
        "memory/runlog.py",
        "memory/sqlite_runlog.py",
        "cli/triggers.py",
        "cli/runlog.py",
    ):
        text = (SRC / name).read_text(encoding="utf-8")
        code = "\n".join(line for line in text.splitlines() if not line.lstrip().startswith("#"))
        assert forbidden.search(code) is None, name
        assert "os.environ" not in code, name


def test_the_layers_below_the_cli_know_nothing_of_each_other():
    """``memory`` stores the log and ``security`` knows the secrets. Neither
    imports the other: the CLI hands the one a function of the other."""
    for path in (SRC / "memory").glob("*.py"):
        tree = ast.parse(path.read_text(encoding="utf-8"))
        imported = {
            node.module or "" for node in ast.walk(tree) if isinstance(node, ast.ImportFrom)
        } | {
            alias.name
            for node in ast.walk(tree)
            if isinstance(node, ast.Import)
            for alias in node.names
        }
        for module in imported:
            assert not module.startswith(
                ("vanthor.security", "vanthor.cli", "vanthor.runtime", "vanthor.observability")
            ), (path.name, module)
    for layer in ("runtime", "tools", "gateway", "context", "plugins", "security"):
        for path in (SRC / layer).rglob("*.py"):
            text = path.read_text(encoding="utf-8")
            assert "memory.triggers" not in text and "sqlite_triggers" not in text, path
            assert "memory.runlog" not in text and "sqlite_runlog" not in text, path


def test_a_trigger_has_no_field_a_run_could_fill():
    """The whole rule is typed by a person. There is no template, no
    condition on an answer, and no place for one in the schema."""
    from vanthor.memory.triggers import TriggerRecord

    assert set(TriggerRecord.model_fields) == {
        "id",
        "scope",
        "source_agent_id",
        "on",
        "target_agent_id",
        "objective",
        "status",
        "max_attempts",
        "fired",
        "skipped",
        "last_fired_at",
        "last_task_id",
        "revision",
        "created_at",
        "updated_at",
    }
    cli = (SRC / "cli" / "triggers.py").read_text(encoding="utf-8")
    assert ".format(" not in cli and "Template" not in cli
