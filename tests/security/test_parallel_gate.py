"""What slice 2 of v0.6 must not have opened (ADR-0021, section 15), read
from the source and from the stored bounds. No process is started here.

* A deadline for waiting and a second agent on a ledger row are written
  once, by the store, and never changed.
* Only a person's command cancels a tree. The worker cancels below a task
  only in the write that completes it.
* A model still chooses a name and a text: how long anything waits, how many
  children a run may have and whose budget pays are stored by a person or
  are constants.
"""

from __future__ import annotations

import ast
import inspect
import re
from pathlib import Path

from vanthor.agents.delegation import DelegateArguments
from vanthor.memory import delegation, sqlite_agents
from vanthor.memory.agents import MAX_CHAIN_TASKS, AgentConfig
from vanthor.memory.delegation import (
    MAX_DELEGATION_DEPTH,
    MAX_DELEGATIONS_PER_RUN,
    MAX_DELEGATIONS_PER_TASK,
    MAX_TREE_TASKS,
    Authority,
    Delegations,
)

SRC = Path(__file__).resolve().parents[2] / "src" / "vanthor"


def _sources() -> dict[str, str]:
    return {
        path.relative_to(SRC).as_posix(): path.read_text(encoding="utf-8")
        for path in sorted(SRC.rglob("*.py"))
    }


def _callers(name: str) -> set[str]:
    found: set[str] = set()
    for relative, text in _sources().items():
        for node in ast.walk(ast.parse(text)):
            if not isinstance(node, ast.Call):
                continue
            called = getattr(node.func, "attr", None) or getattr(node.func, "id", None)
            if called == name:
                found.add(relative)
    return found


def test_the_bounds_of_slice_two_fit_inside_each_other():
    # Raising the bound per run must not have raised what one queued task
    # can lead to: the tree's and the chain's bounds are as they were.
    assert MAX_DELEGATIONS_PER_RUN == 3
    assert (MAX_DELEGATION_DEPTH, MAX_DELEGATIONS_PER_TASK, MAX_TREE_TASKS) == (2, 4, 8)
    assert MAX_DELEGATIONS_PER_RUN <= MAX_DELEGATIONS_PER_TASK < MAX_TREE_TASKS <= MAX_CHAIN_TASKS


def test_a_model_still_chooses_a_name_and_a_text_and_nothing_about_waiting():
    assert set(DelegateArguments.model_fields) == {"agent", "task"}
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
    # How long a task waits is the agent's stored configuration, and is not
    # authority: a ceiling does not carry it, so no child inherits or
    # narrows it.
    assert "wait_at_most_seconds" in AgentConfig.model_fields
    assert not any("wait" in name for name in Authority.model_fields)
    source = inspect.getsource(delegation)
    assert "wait_at_most_seconds" not in inspect.getsource(delegation.narrowed)
    assert "def narrowed_by_tree" in source


def test_a_deadline_and_a_delegation_are_written_once_and_never_changed():
    for relative, text in _sources().items():
        assert not re.search(r"UPDATE\s+agent_delegations", text), relative
        assert not re.search(r"DELETE\s+FROM\s+agent_delegations", text), relative
        assert not re.search(r"SET[^\"']*\bwait_until\b", text), relative
        assert not re.search(r"SET[^\"']*\balso_agent_id\b", text), relative
    # The two places that name the columns in a write are the two inserts.
    writers = {
        relative
        for relative, text in _sources().items()
        for columns in re.findall(r"INSERT INTO \w+ \(([^)]*)\)", "".join(text.split('"')))
        if "wait_until" in columns or "also_agent_id" in columns
    }
    assert writers == {"memory/sqlite_delegation.py", "memory/sqlite_usage.py"}


def test_only_a_persons_command_cancels_a_tree():
    assert _callers("cancel_tree") == {"cli/agents.py"}
    # The walk down a tree is in the queue's module and is called from two
    # places in it: the person's cancel, and the write that completes a task.
    assert _callers("cancel_queued_below") == {"memory/sqlite_agents.py"}
    calls = [
        node
        for node in ast.walk(ast.parse(inspect.getsource(sqlite_agents)))
        if isinstance(node, ast.Call) and getattr(node.func, "id", "") == "cancel_queued_below"
    ]
    reasons = sorted(
        keyword.value.value
        for call in calls
        for keyword in call.keywords
        if keyword.arg == "because" and isinstance(keyword.value, ast.Constant)
    )
    assert reasons == ["parent_completed", "tree_cancelled"]
    finish = inspect.getsource(sqlite_agents.SQLiteAgentStore.finish)
    # Only for a task that completed: what is below a task that failed is
    # the founder's decision 12, and is as it was.
    guard = finish.index('status == "completed"\n                and readable_version')
    assert 0 < guard < finish.index("cancel_queued_below(") < guard + 400
    assert finish.count("cancel_queued_below(") == 1
    # Every cancellation in the walk has its record in the same transaction.
    walk = inspect.getsource(sqlite_agents.cancel_queued_below)
    assert walk.count("_SQL_CANCEL_TASK") == 1 and walk.count("append_record(") == 1
    assert "transaction(" not in walk


def test_only_the_worker_binds_a_ledger_to_a_second_agent():
    binders = {
        relative
        for relative, text in _sources().items()
        if re.search(r"\.for_agent\([^)]*also=", text)
    }
    assert binders == {"cli/worker.py"}
    # A second agent is admitted by the same rule as the first, under the
    # same lock, and can only lower what was admitted before it.
    from vanthor.memory.sqlite_usage import SQLiteUsageStore

    reserve = inspect.getsource(SQLiteUsageStore.reserve)
    assert reserve.count("_admit_agent(") == 2
    assert reserve.index("_admit_agent(") < reserve.index("also = self._also")
    assert reserve.count("transaction(write=True)") == 1


def test_the_worker_has_no_flag_for_waiting_cancelling_or_budgets():
    from vanthor.cli.main import build_parser

    parser = build_parser()
    for command in ("run-due", "work"):
        text = _help(parser, "agents", command)
        for word in ("--wait", "--tree", "--cancel", "--budget", "--delegate"):
            assert word not in text, (command, word)


def _help(parser, *path: str) -> str:
    for name in path:
        action = next(
            a for a in parser._actions if getattr(a, "choices", None) and name in a.choices
        )
        parser = action.choices[name]
    return parser.format_help()
