"""The v0.6 release gate, slice 1 (ADR-0021): "Specialized agents
collaborate with observable histories."

One test goes through the real CLI in separate processes with no terminal,
sharing one database file: a person registers two agents and says who may
delegate to whom, queues one task, and goes away. Three starts of the worker
later the task is answered with what the specialist found, and the history
can be read: the tree, each run's log, and the audit chain.

The rest is read from the source: what code can reach the one way a model's
output queues work, and what that way can't be made to do.

Nothing here waits for a moment of the clock.
"""

from __future__ import annotations

import ast
import inspect
import json
import os
import subprocess
import sys
from pathlib import Path

import pytest
from pydantic import ValidationError

from vanthor.agents.delegation import DelegateArguments, DelegationRefused, delegate_tool
from vanthor.cli.main import build_parser
from vanthor.memory import Scope
from vanthor.memory.delegation import (
    DELEGATE_TOOL,
    MAX_DELEGATED_OBJECTIVE_CHARS,
    Delegated,
    Delegations,
)
from vanthor.security.secrets import RESERVED_VARIABLES
from vanthor.tools.base import ToolContext
from vanthor.tools.builtin import builtin_registry

REPO = Path(__file__).resolve().parents[2]
SRC = REPO / "src" / "vanthor"
DEADLINE_SECONDS = 180
ANSWER = "The result is 425."
SCOPE = Scope(user_id="local", workspace_id="ops")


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
            "VANTHOR_ALLOWED_TOOLS": "calculator,delegate",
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


# ================================================================ the gate
def test_two_agents_collaborate_in_processes_nobody_watches_and_leave_a_history(tmp_path):
    vanthor = Vanthor(tmp_path)
    # --- A person, once: a specialist, and an agent that may hand work to it.
    vanthor.ok(
        "agents", "create", "math", "--tool", "calculator", "--description", "arithmetic", "--yes"
    )
    vanthor.ok(
        "agents", "create", "lead", "--tool", "delegate", "--tool", "calculator",
        "--delegate-to", "math", "--yes",
    )  # fmt: skip
    lead = vanthor.shown("agents", "enqueue", "lead", "Ask math to calculate 25 multiplied by 17")[
        "id"
    ]
    # --- The person goes away. Each start is a new process that runs one
    # task and exits, as cron would start it.
    statuses = []
    for _ in range(3):
        summary = vanthor.shown("agents", "run-due", "--quiet", "--max-tasks", "1")
        statuses += [(task["agent"], task["status"]) for task in summary["tasks"]]
    assert statuses == [("lead", "delegated"), ("math", "completed"), ("lead", "completed")]
    # Nothing is left to do.
    assert vanthor.shown("agents", "run-due", "--quiet")["tasks"] == []
    # --- Afterwards: the answer, and the history.
    task = vanthor.shown("agents", "task", lead)
    (child,) = task["delegated"]
    assert task["status"] == "completed"
    assert task["result"] == f"Agent math answered (task {child['task']}): {ANSWER}"
    tree = vanthor.shown("agents", "tree", lead)
    assert [(n["task"], n["agent"], n["status"], n["depth"]) for n in tree["tasks"]] == [
        (lead, "lead", "completed", 0),
        (child["task"], "math", "completed", 1),
    ]
    assert tree["tasks"][1]["delegated_by_task"] == lead
    # Each run left a log, and the logs point at each other.
    parent_log = vanthor.shown("agents", "log", lead)
    assert [run["run"] for run in parent_log["runs"]] == [1, 2]
    told = [
        event
        for run in parent_log["runs"]
        for event in run["events"]
        if event["type"] == "delegation.results"
    ]
    assert [r["task"] for r in told[0]["data"]["results"]] == [child["task"]]
    child_log = vanthor.shown("agents", "log", child["task"])
    assert any(
        event["type"] == "tool.completed" for run in child_log["runs"] for event in run["events"]
    )
    # The audit log: a person queued one task, a delegation queued the
    # other, and every claim and every ending is there, in one chain.
    records = vanthor.shown("audit", "list", "--limit", "200")["records"]
    queued = [(r["actor"], r["data"]["task"]) for r in records if r["type"] == "task.enqueued"]
    assert [task for _actor, task in queued] == [lead, child["task"]]
    assert queued[0][0].startswith("os:") and queued[1][0] == "delegation"
    types = [r["type"] for r in records]
    assert types.count("task.claimed") == 3 and types.count("task.finished") == 3
    # No objective and no answer in it.
    # Words, not digits: the records are full of random hex (task IDs,
    # digests, tokens), and three digits turn up in them by chance.
    assert "calculate 25" not in json.dumps(records)
    assert "The result is" not in json.dumps(records)
    assert vanthor("audit", "verify").returncode == 0


# ================================================================ who can reach what
def _imports(path: Path) -> set[str]:
    found: set[str] = set()
    for node in ast.walk(ast.parse(path.read_text(encoding="utf-8"))):
        if isinstance(node, ast.Import):
            found.update(alias.name for alias in node.names)
        elif isinstance(node, ast.ImportFrom) and node.module and not node.level:
            found.add(node.module)
    return found


def test_the_agents_package_reaches_the_queue_through_one_narrow_door():
    """It is the first code below the CLI that can cause a task to exist
    (ADR-0020, decision 12). It imports the delegation interface and the
    scope, tools and core, and nothing else of VANTHOR: not the registry,
    not the queue's store, not the runtime, not the policy."""
    allowed = {
        "vanthor.agents.delegation",
        "vanthor.core.errors",
        "vanthor.memory.delegation",
        "vanthor.memory.store",
        "vanthor.tools.base",
        # Since v0.8 slice 4 (ADR-0024, section 19): the assistant's two
        # tools and the simulated external agents. They import the bounds
        # and types of the assistant's memory and each other, and still no
        # store, no registry, no runtime and no policy: what queues or
        # stores is handed in by `cli/chat.py` as a function.
        "vanthor.agents.external",
        "vanthor.memory.assistant",
    }
    files = sorted((SRC / "agents").rglob("*.py"))
    assert [path.name for path in files] == [
        "__init__.py",
        "assistant.py",
        "delegation.py",
        "external.py",
    ]
    for path in files:
        ours = {name for name in _imports(path) if name.startswith("vanthor")}
        assert ours <= allowed, (path.name, sorted(ours - allowed))
    # And nothing below the CLI imports it: the worker hands the runtime a
    # registry, and the runtime does not know one of the tools queues work.
    for path in sorted(SRC.rglob("*.py")):
        package = path.relative_to(SRC).parts[0]
        if package in {"cli", "agents"}:
            continue
        assert not any(name.startswith("vanthor.agents") for name in _imports(path)), path


def test_only_the_tool_delegates_and_only_the_worker_builds_the_tool():
    callers: set[str] = set()
    builders: set[str] = set()
    for path in sorted(SRC.rglob("*.py")):
        relative = path.relative_to(SRC).as_posix()
        for node in ast.walk(ast.parse(path.read_text(encoding="utf-8"))):
            if not isinstance(node, ast.Call):
                continue
            if isinstance(node.func, ast.Attribute) and node.func.attr == "delegate":
                callers.add(relative)
            if isinstance(node.func, ast.Name) and node.func.id == "delegate_tool":
                builders.add(relative)
    assert callers == {"agents/delegation.py"}
    assert builders == {"cli/worker.py"}
    # The store that decides is opened for writing in one place.
    openers = {
        path.relative_to(SRC).as_posix()
        for path in sorted(SRC.rglob("*.py"))
        if "SQLiteDelegationStore(" in path.read_text(encoding="utf-8")
    }
    assert openers == {"cli/worker.py"}
    # The runtime and the context builder know the data and not the queue.
    for relative in ("runtime/agent.py", "runtime/execution.py", "context/builder.py"):
        imported = _imports(SRC / relative)
        assert "vanthor.memory.delegated" in imported
        assert "vanthor.memory.delegation" not in imported, relative
        assert "vanthor.memory.sqlite_delegation" not in imported, relative
    delegated = _imports(SRC / "memory" / "delegated.py")
    assert not any(name.startswith("vanthor") for name in delegated)


def test_a_run_at_the_terminal_has_no_delegate_tool_and_no_option_for_one():
    assert DELEGATE_TOOL not in builtin_registry().names()
    run_options = vars(build_parser().parse_args(["run", "x"]))
    assert not any("delegat" in name for name in run_options)
    # The worker has nothing that names a delegate either: who may be
    # delegated to is stored with the agent, by a person, with a record.
    for command in ("run-due", "work"):
        options = vars(build_parser().parse_args(["agents", command]))
        assert not any("delegat" in name for name in options), command


class _Recorder:
    """A store that writes down what it was asked."""

    def __init__(self, answer: Delegated) -> None:
        self.answer = answer
        self.calls: list[tuple[tuple[object, ...], dict[str, object]]] = []

    def delegate(self, *args: object, **options: object) -> Delegated:
        self.calls.append((args, options))
        return self.answer


def _tool(port: _Recorder):
    assert isinstance(port, Delegations)
    return delegate_tool(
        port,
        SCOPE,
        task_id="tsk_parent",
        lease_token="t" * 32,
        delegates={"math": "arithmetic\nSECOND LINE", "writer": ""},
        clean=lambda text: text.replace("hunter2hunter2", "[secret removed]"),
        digest=lambda text: f"digest-of-{len(text)}",
    )


def test_a_model_chooses_a_name_and_a_text_and_nothing_else():
    """The tool's arguments are the whole of what a model can say. There is
    no field for tools, approvals, limits, a budget, attempts, a parent or a
    workspace, and an extra one is refused."""
    assert set(DelegateArguments.model_fields) == {"agent", "task"}
    with pytest.raises(ValueError, match="Extra inputs"):
        DelegateArguments.model_validate(
            {"agent": "math", "task": "x", "tools": ["shell"], "max_cost": "100"}
        )
    port = _Recorder(Delegated(accepted=True, task_id="tsk_child", agent_id="math", depth=1))
    tool = _tool(port)
    assert tool.name == DELEGATE_TOOL and tool.plugin is None
    context = ToolContext(
        execution_id="exe_1", tool_call_id="call_1", user_id="mallory", workspace_id="elsewhere"
    )
    result = tool.handler(
        DelegateArguments(agent="math", task="add 2 and 2 with hunter2hunter2"), context
    )
    assert result["delegated"] is True and result["task"] == "tsk_child"
    ((args, options),) = port.calls
    # The task and the claim are the ones the tool was built for, and the
    # scope is the worker's: nothing of them comes from the call's context.
    assert args == (SCOPE, "tsk_parent", "t" * 32)
    assert options == {
        "agent_id": "math",
        "objective": "add 2 and 2 with [secret removed]",
        "objective_digest": "digest-of-33",
    }
    # The lease token is in nothing a model or a log is shown.
    assert "t" * 32 not in tool.description + json.dumps(result)
    assert "t" * 32 not in json.dumps(tool.spec().model_dump(mode="json"))
    # The roles are shown on one line each: an agent's description can't
    # start a line of the tool's own text.
    assert "- math: arithmetic SECOND LINE\n- writer" in tool.description
    # The signature of the door itself has no parameter for authority.
    parameters = set(inspect.signature(Delegations.delegate).parameters)
    assert parameters == {
        "self",
        "scope",
        "parent_task_id",
        "lease_token",
        "agent_id",
        "objective",
        "objective_digest",
    }


def test_a_refusal_reaches_the_model_as_an_error_in_the_harnesss_words():
    from vanthor.core.errors import ToolExecutionError

    port = _Recorder(Delegated(accepted=False, reason="tree_limit", message="the bound"))
    tool = _tool(port)
    context = ToolContext(execution_id="e", tool_call_id="c", user_id="u", workspace_id="w")
    with pytest.raises(ToolExecutionError) as refused:
        tool.handler(DelegateArguments(agent="math", task="x"), context)
    assert refused.value.code == "delegation_refused"
    assert refused.value.message == "nothing was delegated: the bound"


@pytest.mark.parametrize(
    "name",
    ["", "../math", "math\n", " math", "\x1b[2J\x1b[31mmath\r\nFAKE", "m" * 65, "math lead"],
)
def test_the_agent_a_model_names_must_look_like_a_name(name):
    """Review, L6. What a model writes here goes into a refusal's audit
    record and onto a terminal, so the tool takes a name and nothing else."""
    with pytest.raises(ValidationError):
        DelegateArguments(agent=name, task="x")
    assert DelegateArguments(agent="math.v2_b-1", task="x").agent == "math.v2_b-1"


def test_an_objective_that_grows_past_the_bound_when_cleaned_is_refused_in_plain_words():
    """Review, L5. 4,000 characters are within the bound a model is told.
    Cleaning can make them longer (a secret becomes a longer marker), and
    the refusal then spoke of a bound the model had kept to."""
    port = _Recorder(Delegated(accepted=True, task_id="tsk_child", agent_id="math", depth=1))
    tool = delegate_tool(
        port,
        SCOPE,
        task_id="tsk_parent",
        lease_token="t" * 32,
        delegates={"math": ""},
        clean=lambda text: text.replace("k", "[secret removed]"),
        digest=lambda text: "",
    )
    context = ToolContext(execution_id="e", tool_call_id="c", user_id="u", workspace_id="w")
    with pytest.raises(DelegationRefused) as refused:
        tool.handler(
            DelegateArguments(agent="math", task="k" * MAX_DELEGATED_OBJECTIVE_CHARS), context
        )
    assert "once the secrets in it are replaced by their markers" in refused.value.message
    # Nothing was queued, and nothing was cut to make it fit.
    assert port.calls == []
    with pytest.raises(ValidationError):
        DelegateArguments(agent="math", task="x" * (MAX_DELEGATED_OBJECTIVE_CHARS + 1))
    # A text that is as long as it may be and has nothing to clean goes through whole.
    tool.handler(DelegateArguments(agent="math", task="x" * MAX_DELEGATED_OBJECTIVE_CHARS), context)
    assert port.calls[0][1]["objective"] == "x" * MAX_DELEGATED_OBJECTIVE_CHARS


def test_the_delegation_statements_are_constants_that_name_the_scope():
    from vanthor.memory import sqlite_delegation

    statements = {
        name: value
        for name, value in vars(sqlite_delegation).items()
        if name.startswith("_SQL_") and name != "_SQL_DELEGATION_COLUMNS"
    }
    assert len(statements) >= 8
    for name, sql in statements.items():
        assert "{" not in sql and "%s" not in sql, name
        if sql.startswith("INSERT"):
            assert "(user_id, workspace_id, " in sql, name
        else:
            assert "WHERE user_id = ? AND workspace_id = ?" in sql, name
        # A delegation is never changed and never removed.
        assert sql.startswith(("SELECT", "INSERT")), name
        assert "lease_token" not in sql, name
    tree = ast.parse((SRC / "memory" / "sqlite_delegation.py").read_text(encoding="utf-8"))
    for node in ast.walk(tree):
        if (
            isinstance(node, ast.Call)
            and isinstance(node.func, ast.Attribute)
            and node.func.attr in {"execute", "executemany", "executescript"}
        ):
            assert node.func.attr == "execute"
            assert isinstance(node.args[0], ast.Name) and node.args[0].id.startswith("_SQL_")
    # One method writes, and it writes a record whichever way it ends: the
    # refusal's, or the task's through `insert_task`.
    body = next(
        node.body
        for node in tree.body
        if isinstance(node, ast.ClassDef) and node.name == "SQLiteDelegationStore"
    )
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
    assert writers == {"delegate"}
    delegate = next(m for m in body if isinstance(m, ast.FunctionDef) and m.name == "delegate")
    called = {
        getattr(node.func, "id", "") for node in ast.walk(delegate) if isinstance(node, ast.Call)
    }
    assert {"append_record", "insert_task", "_held"} <= called
