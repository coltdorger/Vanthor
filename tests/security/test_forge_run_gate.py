"""The switch of v0.7 slice 3 (ADR-0022, section 17): **no model is given a
file tool unless Forge's runs were switched on where the command runs, and
they are off unless somebody sets ``VANTHOR_FORGE_RUNS``.**

Whether a model gets file tools at all is decision 7 of ADR-0022, and it is
the founder's. Until it is made, everything slice 3 built has to do nothing
by default. These tests hold that: what the default is, the four places the
switch is asked, that nothing reaches the tools around it, and that
switching it on is still not a permission.

The whole flow with the switch on is
``tests/integration/test_cli_forge_run.py``.
"""

from __future__ import annotations

import ast
import inspect
import re
from pathlib import Path

import pytest

from tests.forge_helpers import (
    FORGE_SCOPE,
    approved_assignment,
    make_checkout,
)
from vanthor.cli import forge_run, worker
from vanthor.cli.policy import known_tools
from vanthor.config.settings import Settings, env_name
from vanthor.memory import SQLiteSecurityStore
from vanthor.memory.forge import FILE_TOOLS, WRITE_TOOL
from vanthor.memory.sqlite_agents import SQLiteAgentStore
from vanthor.security.workspace import WorkspacePolicy
from vanthor.tools import ToolRegistry
from vanthor.tools.builtin import builtin_registry

REPO = Path(__file__).resolve().parents[2]
SRC = REPO / "src" / "vanthor"
READ_TOOLS = tuple(name for name in FILE_TOOLS if name != WRITE_TOOL)


def settings_for(db: Path, **variables: str) -> Settings:
    return Settings.from_env(
        {"VANTHOR_DB_PATH": str(db), "VANTHOR_WORKSPACE_ID": "alpha", **variables}
    )


# ================================================================ the default
def test_forge_runs_are_off_unless_the_variable_is_set():
    assert Settings.model_fields["forge_runs"].default is False
    assert env_name("forge_runs") == "VANTHOR_FORGE_RUNS" == forge_run.SWITCH
    assert Settings.from_env({}).forge_runs is False
    assert Settings.from_env({"VANTHOR_FORGE_RUNS": "0"}).forge_runs is False
    assert Settings.from_env({"VANTHOR_FORGE_RUNS": "1"}).forge_runs is True
    # The example file a person copies does not switch it on.
    example = (REPO / ".env.example").read_text(encoding="utf-8")
    assert re.findall(r"^\s*VANTHOR_FORGE_RUNS\s*=(.*)$", example, flags=re.MULTILINE) == ["false"]


def test_the_four_names_are_tools_only_where_the_switch_is_on(tmp_path):
    db = tmp_path / "data" / "vanthor.db"
    document = WorkspacePolicy()
    off = known_tools(settings_for(db), document)
    assert not set(FILE_TOOLS) & set(off)
    on = known_tools(settings_for(db, VANTHOR_FORGE_RUNS="1"), document)
    assert set(FILE_TOOLS) <= set(on)
    # The one that writes asks for an approval, the three that read do not.
    assert on[WRITE_TOOL] is True
    assert [on[name] for name in READ_TOOLS] == [False, False, False]
    # Switched on or not, they are in no registry `vanthor run` builds.
    assert not set(FILE_TOOLS) & set(builtin_registry().names())


# ================================================================ the worker's side
def test_with_the_switch_off_a_stages_task_is_not_run_and_no_tool_is_built(tmp_path):
    db = tmp_path / "data" / "vanthor.db"
    checkout = make_checkout((tmp_path / "forge-checkout").resolve())
    store, assignment = approved_assignment(db, checkout, working=False, start=True)
    stage = store.get_stage(FORGE_SCOPE, assignment.id, "planning")
    assert stage is not None
    agents = SQLiteAgentStore(db)
    planner = agents.get_agent(FORGE_SCOPE, "planner")
    assert planner is not None
    claim = agents.claim(FORGE_SCOPE, stage.task_id, worker="w", agent_revision=planner.revision)
    assert claim is not None
    registry = ToolRegistry([])
    with pytest.raises(forge_run.NotRun) as caught:
        forge_run.prepare(settings_for(db), FORGE_SCOPE, claim, registry)
    assert caught.value.code == "forge_runs_off"
    assert "VANTHOR_FORGE_RUNS" in str(caught.value) and "decision 7" in str(caught.value)
    assert list(registry.names()) == []
    last = max(
        SQLiteSecurityStore(db).list_records(FORGE_SCOPE, limit=100, type_prefix="forge."),
        key=lambda record: record.sequence,
    )
    assert last.type == "forge.refused"
    assert last.data == {
        "assignment": assignment.id,
        "what": "run",
        "reason": "runs_off",
        "task": stage.task_id,
    }
    # Switched on, the same claim is given the three tools that read: the
    # switch is the only difference.
    run = forge_run.prepare(settings_for(db, VANTHOR_FORGE_RUNS="1"), FORGE_SCOPE, claim, registry)
    assert run is not None and run.stage == "planning"
    assert run.tools == frozenset(READ_TOOLS) == frozenset(registry.names())


def test_a_task_that_is_no_stages_task_is_none_of_forges_business(tmp_path):
    db = tmp_path / "data" / "vanthor.db"
    checkout = make_checkout((tmp_path / "forge-checkout").resolve())
    approved_assignment(db, checkout, working=False, start=True)
    agents = SQLiteAgentStore(db)
    coder = agents.get_agent(FORGE_SCOPE, "coder")
    assert coder is not None
    # A person queues a task for the coder, worded like an assignment's.
    task = agents.enqueue(
        FORGE_SCOPE,
        "coder",
        "You are the coder of engineering assignment fa_000000000000.",
        actor="os:test",
    )
    claim = agents.claim(FORGE_SCOPE, task.id, worker="w", agent_revision=coder.revision)
    assert claim is not None
    registry = ToolRegistry([])
    for variables in ({}, {"VANTHOR_FORGE_RUNS": "1"}):
        assert (
            forge_run.prepare(settings_for(db, **variables), FORGE_SCOPE, claim, registry) is None
        )
    assert list(registry.names()) == []


# ================================================================ read from the source
def _calls(tree: ast.AST) -> list[tuple[int, str]]:
    found = []
    for node in ast.walk(tree):
        if isinstance(node, ast.Call):
            target = node.func
            name = getattr(target, "attr", None) or getattr(target, "id", "")
            found.append((node.lineno, name))
    return sorted(found)


def test_the_switch_is_asked_before_anything_of_an_assignment_is_built():
    """In ``prepare`` the first thing done for a stage's task is the look
    at the switch: the tools, the registration into the run's registry and
    the mark of the checkout all come after the line that refuses."""
    function = next(
        node
        for node in ast.parse(inspect.getsource(forge_run)).body
        if isinstance(node, ast.FunctionDef) and node.name == "prepare"
    )
    gate = next(
        node
        for node in ast.walk(function)
        if isinstance(node, ast.If) and ast.unparse(node.test) == "not settings.forge_runs"
    )
    assert isinstance(gate.body[0], ast.Raise) and "runs_off" in ast.unparse(gate.body[0])
    calls = _calls(function)
    for name in ("file_tools", "register", "check_base", "get_assignment", "read_checked_out"):
        lines = [line for line, called in calls if called == name]
        assert lines and min(lines) > gate.lineno, name
    # And the tools are built in exactly one place of the whole source.
    assert sum(called == "file_tools" for _line, called in _calls(function)) == 1
    assert inspect.getsource(forge_run).count("file_tools(") == 1


def test_the_switch_is_read_in_the_four_places_and_set_in_none():
    readers = {}
    for path in sorted(SRC.rglob("*.py")):
        tree = ast.parse(path.read_text(encoding="utf-8"))
        for node in ast.walk(tree):
            if isinstance(node, ast.Attribute) and node.attr == "forge_runs":
                assert isinstance(node.ctx, ast.Load), path
                relative = path.relative_to(SRC).as_posix()
                readers[relative] = readers.get(relative, 0) + 1
    # Naming a tool (policy), queueing the planner and approving a plan
    # (the command line), running a stage's task (the worker's helper).
    assert readers == {"cli/policy.py": 1, "cli/forge.py": 2, "cli/forge_run.py": 1}
    # Nothing in the source sets the variable or defaults it to on.
    for path in sorted(SRC.rglob("*.py")):
        text = path.read_text(encoding="utf-8")
        assert "forge_runs=True" not in text and "forge_runs = True" not in text, path


def test_the_worker_knows_two_functions_of_forge_and_nothing_else():
    source = inspect.getsource(worker)
    used = set(re.findall(r"forge_run\.(\w+)", source))
    assert used == {"prepare", "settle_stages", "NotRun", "StageRun", "TOOL_NAMES"}
    tree = ast.parse(source)
    imported = set()
    for node in ast.walk(tree):
        if isinstance(node, ast.ImportFrom) and node.module:
            imported.add(node.module)
        elif isinstance(node, ast.Import):
            imported.update(alias.name for alias in node.names)
    assert not {name for name in imported if "forge" in name}
    # No file tool is spelled there, and no state of an assignment.
    for node in ast.walk(tree):
        if isinstance(node, ast.Constant) and isinstance(node.value, str):
            assert node.value not in FILE_TOOLS
            assert node.value not in {"plan_ready", "planning", "working"}


def test_a_stage_moves_only_in_the_store_and_never_inside_the_queues_writes():
    """The queue's ``finish`` knows nothing of an assignment (section 17):
    a worker's report ends a task, and what that means for an assignment
    is read from the stored row afterwards, by the forge store."""
    agents_tree = ast.parse((SRC / "memory" / "sqlite_agents.py").read_text(encoding="utf-8"))
    for node in ast.walk(agents_tree):
        # No statement of the queue names a table of Forge (a comment may).
        if isinstance(node, ast.Constant) and isinstance(node.value, str):
            if ast.get_docstring(agents_tree) == node.value:
                continue
            assert "forge_" not in node.value, node.value[:60]
    function = next(
        node
        for node in ast.parse(inspect.getsource(forge_run)).body
        if isinstance(node, ast.FunctionDef) and node.name == "settle_stages"
    )
    # It passes the store an ID and a key: no status and no result.
    (call,) = [
        node
        for node in ast.walk(function)
        if isinstance(node, ast.Call) and getattr(node.func, "attr", "") == "settle_stage"
    ]
    assert [ast.unparse(argument) for argument in call.args] == ["scope", "assignment_id"]
    assert [keyword.arg for keyword in call.keywords] == ["digest_key"]


def test_the_sentence_of_agents_md_is_still_the_founders_to_change():
    """Decision 7 is open. The sentence it would replace is unchanged, and
    its replacement is still marked as waiting."""
    agents_md = (REPO / "AGENTS.md").read_text(encoding="utf-8")
    assert "The model gets no file or knowledge tool." in agents_md
    assert "PENDING founder decision 7" in agents_md
