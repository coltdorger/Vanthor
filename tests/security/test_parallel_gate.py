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


def _sql_texts(text: str) -> list[str]:
    """Every string in a module as the interpreter sees it: literals that
    stand next to each other are one string however the lines are broken,
    and an f-string is its fixed parts with ``{}`` between them. Whitespace
    is folded and letters are upper case, so that no check depends on how a
    statement was laid out."""
    found: list[str] = []
    for node in ast.walk(ast.parse(text)):
        if isinstance(node, ast.Constant) and isinstance(node.value, str):
            found.append(node.value)
        elif isinstance(node, ast.JoinedStr):
            found.append(
                "".join(
                    str(part.value) if isinstance(part, ast.Constant) else "{}"
                    for part in node.values
                )
            )
    return [" ".join(value.split()).upper() for value in found]


# Every way SQLite has of changing or removing a row that is there. The
# last three are the ones a search for UPDATE and DELETE does not see.
_CHANGES_A_ROW = (
    r"\bUPDATE (OR \w+ )?{table}\b",
    r"\bDELETE FROM {table}\b",
    r"\bREPLACE INTO {table}\b",
    r"\bINSERT OR \w+ INTO {table}\b",
    r"\bINTO {table}\b.*\bON CONFLICT\b",
    r"\bINTO {table}\b.*\bDO UPDATE\b",
)


def _changes(statement: str, table: str) -> bool:
    return any(
        re.search(pattern.format(table=table.upper()), statement) for pattern in _CHANGES_A_ROW
    )


def test_the_check_for_a_changed_row_sees_every_way_of_changing_one():
    for statement in (
        "UPDATE agent_delegations SET wait_until = ?",
        "update  or replace agent_delegations set x = 1",
        "DELETE FROM agent_delegations WHERE task_id = ?",
        "INSERT OR REPLACE INTO agent_delegations VALUES (?)",
        "INSERT OR IGNORE INTO agent_delegations VALUES (?)",
        "REPLACE INTO agent_delegations VALUES (?)",
        "INSERT INTO agent_delegations (a) VALUES (?) ON CONFLICT (a) DO UPDATE SET a = 1",
        "INSERT INTO agent_delegations (a) VALUES (?) ON CONFLICT DO NOTHING",
    ):
        assert _changes(" ".join(statement.split()).upper(), "agent_delegations"), statement
    for statement in (
        "INSERT INTO agent_delegations (a) VALUES (?)",
        "SELECT wait_until FROM agent_delegations WHERE task_id = ?",
        "ALTER TABLE agent_delegations ADD COLUMN wait_until TEXT",
        "UPDATE agent_tasks SET status = ? WHERE id IN (SELECT task_id FROM agent_delegations)",
    ):
        assert not _changes(" ".join(statement.split()).upper(), "agent_delegations"), statement


def test_a_deadline_and_a_delegation_are_written_once_and_never_changed():
    writers: set[str] = set()
    for relative, text in _sources().items():
        for statement in _sql_texts(text):
            assert not _changes(statement, "agent_delegations"), (relative, statement)
            # The two columns of slice 2 are in no SET, of any table.
            assert not re.search(r"\bSET\b.*\bWAIT_UNTIL\b", statement), (relative, statement)
            assert not re.search(r"\bSET\b.*\bALSO_AGENT_ID\b", statement), (relative, statement)
            # The places that name the columns in a write are inserts.
            for columns in re.findall(r"INSERT INTO \w+ \(([^)]*)\)", statement):
                if "WAIT_UNTIL" in columns or "ALSO_AGENT_ID" in columns:
                    writers.add(relative)
    # Two until slice 3. The third is the row of a task that checks an
    # answer (ADR-0021, section 17), which the queue inserts in the write
    # that completes the work: it copies the work's deadline and makes none
    # (tests/unit/test_verification.py holds that, and
    # tests/security/test_verification_gate.py that it is the one insert).
    assert writers == {
        "memory/sqlite_delegation.py",
        "memory/sqlite_usage.py",
        "memory/sqlite_agents.py",
    }


def _calls_in(function: ast.AST, name: str) -> list[ast.Call]:
    return [
        node
        for node in ast.walk(function)
        if isinstance(node, ast.Call)
        and (getattr(node.func, "attr", None) or getattr(node.func, "id", None)) == name
    ]


def _functions(module) -> dict[str, ast.AST]:
    return {
        node.name: node
        for node in ast.walk(ast.parse(inspect.getsource(module)))
        if isinstance(node, ast.FunctionDef)
    }


def _keywords(call: ast.Call) -> dict[str, str]:
    return {str(keyword.arg): ast.unparse(keyword.value) for keyword in call.keywords}


def test_only_a_persons_command_cancels_a_tree():
    assert _callers("cancel_tree") == {"cli/agents.py"}
    # The walk down a tree is in the queue's module, and is called from two
    # functions in it: the person's cancel, and what the end of a run does
    # below its task. Read from the syntax tree, not from how the source is
    # laid out.
    assert _callers("cancel_queued_below") == {"memory/sqlite_agents.py"}
    functions = _functions(sqlite_agents)
    callers = {name for name, node in functions.items() if _calls_in(node, "cancel_queued_below")}
    assert callers == {"cancel_tree", "_end_below"}
    # The person's: in the person's name, through everything that is over.
    (personal,) = _calls_in(functions["cancel_tree"], "cancel_queued_below")
    words = _keywords(personal)
    assert (words["actor"], words["because"]) == ("actor", "TREE_CANCELLED")
    assert "past_deadline_only" not in words and "untouched_since" not in words
    # The worker's: only from the two writes that end a claim.
    enders = {name for name, node in functions.items() if _calls_in(node, "_end_below")}
    assert enders == {"finish", "recover_expired"}
    automatic = [
        _keywords(call) for call in _calls_in(functions["_end_below"], "cancel_queued_below")
    ]
    assert len(automatic) == 2
    assert {words["actor"] for words in automatic} == {"WORKER_ACTOR"}
    # One for a task that was itself cancelled or whose tree a person
    # cancelled. The other for a task that completed, which is as narrow as
    # the review asked: direct children past their deadline, nothing a
    # person touched since the claim, and not through a task that is over
    # (decision 12).
    (completed,) = [words for words in automatic if words["because"] == "PARENT_COMPLETED"]
    assert completed["through_finished"] == "False"
    assert completed["past_deadline_only"] == "True"
    assert completed["untouched_since"] == "task.started_at or now"
    # Every cancellation in the walk has its record in the same transaction,
    # and a running task is marked, never cancelled.
    walk = functions["cancel_queued_below"]
    executed = [ast.unparse(call.args[0]) for call in _calls_in(walk, "execute")]
    assert sorted(executed) == [
        "_SQL_CANCEL_TASK",
        "_SQL_CHILD_IDS",
        "_SQL_MARK_RUNNING",
        "_SQL_TASK_STATUS",
    ]
    assert len(_calls_in(walk, "append_record")) == 1
    assert not _calls_in(walk, "transaction")
    assert "STATUS = 'RUNNING'" in " ".join(sqlite_agents._SQL_MARK_RUNNING.split()).upper()
    assert "STATUS = 'QUEUED'" in " ".join(sqlite_agents._SQL_CANCEL_TASK.split()).upper()


def test_only_the_worker_binds_a_ledger_to_a_second_agent():
    binders: set[str] = set()
    for relative, text in _sources().items():
        for call in ast.walk(ast.parse(text)):
            if not isinstance(call, ast.Call) or getattr(call.func, "attr", None) != "for_agent":
                continue
            # A second agent however it is handed over: by its keyword, by
            # ``**``, by ``*`` or as a second positional argument.
            names = [keyword.arg for keyword in call.keywords]
            starred = any(isinstance(argument, ast.Starred) for argument in call.args)
            if "also" in names or None in names or starred or len(call.args) > 1:
                binders.add(relative)
    assert binders == {"cli/worker.py"}
    # A second agent is admitted by the same rule as the first, under the
    # same lock, and can only lower what was admitted before it.
    from vanthor.memory import sqlite_usage

    reserve = _functions(sqlite_usage)["reserve"]
    admissions = _calls_in(reserve, "_admit_agent")
    assert len(admissions) == 2
    assert [ast.unparse(call.args[2]) for call in admissions] == ["allowance", "also"]
    assert admissions[0].lineno < admissions[1].lineno
    assert len(_calls_in(reserve, "transaction")) == 1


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
