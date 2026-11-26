"""Shared context and conflicts (ADR-0021, slice 4, section 18): what must
be true of them whatever a model writes.

One test goes through the real CLI in separate processes with no terminal:
a lead and two specialists, one task, a proposal nobody accepted yet, and
then a person's decision. The rest is read from the source: who can store a
proposal, who can turn one into knowledge, that no retrieval and no
decision of the queue reads one, and that a conflict is a view.

Nothing here waits for a moment of the clock.
"""

from __future__ import annotations

import ast
import hashlib
import inspect
import json
import os
import re
import subprocess
import sys
from pathlib import Path

from vanthor.agents.delegation import DelegateArguments
from vanthor.cli import proposals as proposals_cli
from vanthor.cli import worker
from vanthor.memory import conflicts, sqlite_agents, sqlite_proposals
from vanthor.memory.delegation import Delegations
from vanthor.security.secrets import RESERVED_VARIABLES

REPO = Path(__file__).resolve().parents[2]
SRC = REPO / "src" / "vanthor"
DEADLINE_SECONDS = 180
TWICE = (
    "Ask math to calculate 25 multiplied by 17 and also ask words to calculate 25 multiplied by 17"
)
ANSWER = "The result is 425."
QUESTION = "What does the note say about the result?"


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
def test_an_answer_is_knowledge_only_after_a_person_said_so_in_processes_nobody_watches(tmp_path):
    vanthor = Vanthor(tmp_path)
    # --- A person, once.
    vanthor.ok("agents", "create", "math", "--tool", "calculator", "--yes")
    vanthor.ok("agents", "create", "words", "--yes")
    vanthor.ok(
        "agents", "create", "lead", "--tool", "delegate", "--tool", "calculator",
        "--delegate-to", "math", "--delegate-to", "words", "--propose-knowledge", "--yes",
    )  # fmt: skip
    lead = vanthor.shown("agents", "enqueue", "lead", TWICE)["id"]
    # --- The person goes away. Each start is a new process that runs one
    # task and exits, as cron would start it.
    statuses = []
    for _ in range(4):
        summary = vanthor.shown("agents", "run-due", "--quiet", "--max-tasks", "1")
        statuses += [(task["agent"], task["status"]) for task in summary["tasks"]]
    assert statuses == [
        ("lead", "delegated"),
        ("math", "completed"),
        ("words", "completed"),
        ("lead", "completed"),
    ]
    assert vanthor.shown("agents", "run-due", "--quiet")["tasks"] == []
    # --- The two answers do not agree, and the lead was shown both, marked.
    tree = vanthor.shown("agents", "tree", lead)
    assert tree["conflicts"] == 1
    assert [(n["agent"], n["status"], n["conflict"]) for n in tree["tasks"]] == [
        ("lead", "completed", None),
        ("math", "completed", {"group": 1, "kind": "answers"}),
        ("words", "completed", {"group": 1, "kind": "answers"}),
    ]
    child = tree["tasks"][1]["task"]
    answer = vanthor.shown("agents", "task", lead)["result"]
    assert answer.count("[marked as conflict 1: answers differ. I have not chosen between") == 2
    assert ANSWER in answer and "I can only handle simple arithmetic" in answer
    # --- Both answers wait for a person. Neither is knowledge.
    waiting = vanthor.shown("knowledge", "proposals", "list")["proposals"]
    assert [(p["agent"], p["status"], p["root_task"]) for p in waiting] == [
        ("math", "pending", lead),
        ("words", "pending", lead),
    ]
    assert vanthor.shown("knowledge", "list")["documents"] == []
    assert json.loads(vanthor.ok("run", QUESTION, "--json"))["knowledge_chunks"] == []
    later = vanthor.shown("agents", "enqueue", "words", QUESTION)["id"]
    vanthor.ok("agents", "run-due", "--quiet")
    assert ANSWER not in vanthor.shown("agents", "task", later)["result"]
    proposal = waiting[0]
    digest = hashlib.sha256(ANSWER.encode()).hexdigest()
    # `list` hands out no hash: the one `accept --yes` needs comes with the text.
    assert "sha256" not in proposal
    assert vanthor.shown("knowledge", "proposals", "show", proposal["id"])["sha256"] == digest
    # --- Nothing that is not a person's decision turns it into knowledge:
    # no terminal and no --yes, or --yes without the hash that was shown.
    for argv in (
        ("accept", proposal["id"]),
        ("accept", proposal["id"], "--yes"),
        ("accept", proposal["id"], "--yes", "--sha256", "0" * 64),
    ):
        refused = vanthor("knowledge", "proposals", *argv)
        assert refused.returncode != 0 and refused.stdout == ""
    assert vanthor.shown("knowledge", "list")["documents"] == []
    # --- A person reads it and accepts that one.
    seen = vanthor.ok("knowledge", "proposals", "show", proposal["id"])
    assert f"answered by:  agent math, task {child}" in seen and ANSWER in seen
    assert "another answer to the same request do not agree" in seen
    vanthor.ok("knowledge", "proposals", "accept", proposal["id"], "--yes", "--sha256", digest)
    (document,) = vanthor.shown("knowledge", "list")["documents"]
    assert document["source"] == f"proposal:{proposal['id']}"
    assert document["content_hash"] == digest
    # --- From then on a run of another agent is shown it, as reference data.
    assert json.loads(vanthor.ok("run", QUESTION, "--json"))["knowledge_chunks"] == [
        f"{document['id']}#0"
    ]
    after = vanthor.shown("agents", "enqueue", "words", QUESTION)["id"]
    vanthor.ok("agents", "run-due", "--quiet")
    assert vanthor.shown("agents", "task", after)["result"] == (
        f"According to {document['title']} (chunk 0): {ANSWER}"
    )
    # The other proposal is still what it was.
    assert [p["agent"] for p in vanthor.shown("knowledge", "proposals", "list")["proposals"]] == [
        "words"
    ]
    # --- The audit chain holds, and says who proposed and who decided.
    assert vanthor("audit", "verify").returncode == 0
    trail = [
        record
        for record in vanthor.shown("audit", "list", "--limit", "200")["records"]
        if record["type"].startswith("knowledge.")
    ]
    assert [(r["type"], r["actor"].split(":")[0]) for r in trail] == [
        ("knowledge.proposed", "proposal"),
        ("knowledge.proposed", "proposal"),
        ("knowledge.proposal_accepted", "os"),
    ]
    assert trail[2]["data"]["document"] == document["id"]
    assert trail[0]["data"]["text_digest"] == trail[2]["data"]["text_digest"] != digest
    assert ANSWER not in json.dumps(trail)


# ================================================================ read from the source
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


def _statements(text: str) -> list[str]:
    """The SQL statements in a module: its string constants that begin
    with a verb of SQL, in one spelling."""
    found = []
    for node in ast.walk(ast.parse(text)):
        if isinstance(node, ast.Constant) and isinstance(node.value, str):
            flat = " ".join(node.value.split()).upper()
            if re.match(r"(SELECT|INSERT|UPDATE|DELETE|REPLACE|CREATE|DROP|ALTER)\b", flat):
                found.append(flat)
    return found


def test_only_the_end_of_a_delegated_task_stores_a_proposal():
    """No tool, no command and no model proposes: the one caller is
    ``finish``, in the write that completes the work, and the one statement
    that inserts a proposal is the queue's."""
    assert _callers("propose_answer") == {"memory/sqlite_agents.py"}
    tree = ast.parse(inspect.getsource(sqlite_agents))
    inside = {
        function.name
        for function in ast.walk(tree)
        if isinstance(function, ast.FunctionDef)
        and any(
            isinstance(node, ast.Call) and getattr(node.func, "id", None) == "propose_answer"
            for node in ast.walk(function)
        )
    }
    assert inside == {"finish"}
    inserts = {
        relative
        for relative, text in _sources().items()
        for statement in _statements(text)
        if statement.startswith(("INSERT", "REPLACE")) and "KNOWLEDGE_PROPOSALS" in statement
    }
    assert inserts == {"memory/sqlite_agents.py"}
    # The text of a proposal is the answer and nothing a model chose beside
    # it: the step reads the text the worker prepared from the answer, or
    # the answer, and changes no character of either (section 18.10, H1:
    # `proposal_text` is only ever compared with, never stored).
    source = inspect.getsource(sqlite_agents.propose_answer)
    assert "text = (prepared if prepared is not None else outcome.result or" in source
    assert "= proposal_text(" not in source
    assert source.count("proposal_text(text)") == 2 and "proposal_text(text) != text" in source
    assert "asking.config.propose_knowledge" in source
    # Never for a check, and never for a task nobody delegated.
    finish = inspect.getsource(sqlite_agents.SQLiteAgentStore.finish)
    guard = finish[finish.index("proposed = _Proposed()") : finish.index("propose_answer(")]
    assert "link is not None" in guard and "not is_check" in guard
    assert 'status == "completed"' in guard


def test_a_model_proposes_nothing_and_names_nothing_about_knowledge():
    # The one tool a run has for other agents still takes a name and a text.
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
    # ``agents/`` and ``tools/`` (what a model can reach) know nothing of
    # proposals, knowledge or conflicts, and neither does the runtime.
    for relative, text in _sources().items():
        if relative.startswith(("agents/", "tools/")):
            lowered = text.lower()
            for word in ("propos", "knowledge", "conflict"):
                assert word not in lowered, (relative, word)
        if relative.startswith("runtime/"):
            assert "propos" not in text.lower(), relative
    # Only the agents command stores that an agent's delegated answers are
    # proposed: the one place that writes the flag into a configuration.
    writers = {
        relative
        for relative, text in _sources().items()
        if re.search(r"""\[["']propose_knowledge["']\]\s*=""", text)
    }
    assert writers == {"cli/agents.py"}


def test_only_a_persons_command_turns_a_proposal_into_knowledge():
    """One statement decides a proposal, it names ``pending`` itself, and
    the only caller of the store's ``accept`` is the proposals command. The
    worker has no way to it."""
    changes: dict[str, list[str]] = {}
    for relative, text in _sources().items():
        if relative == "memory/sqlite.py":
            continue  # the migration that creates the table
        for statement in _statements(text):
            if "KNOWLEDGE_PROPOSALS" not in statement:
                continue
            assert not statement.startswith(("DELETE", "DROP", "ALTER", "REPLACE")), relative
            assert "ON CONFLICT" not in statement and "INSERT OR" not in statement, relative
            if statement.startswith("UPDATE"):
                changes.setdefault(relative, []).append(statement)
    assert set(changes) == {"memory/sqlite_proposals.py"}
    (decide,) = changes["memory/sqlite_proposals.py"]
    assert decide.endswith("AND STATUS = 'PENDING'") and "TEXT = ''" in decide
    assert _callers("accept") == {"cli/proposals.py"}
    assert _callers("reject") == {"cli/proposals.py"}
    # A document's rows are written by one function, with two callers.
    assert _callers("store_document") == {
        "memory/sqlite_knowledge.py",
        "memory/sqlite_proposals.py",
    }
    writers = {
        relative
        for relative, text in _sources().items()
        for statement in _statements(text)
        if statement.startswith("INSERT INTO DOCUMENTS")
    }
    assert writers == {"memory/sqlite_knowledge.py"}
    # Who imports the store that decides: the command, and nobody else.
    importers = {
        relative
        for relative, text in _sources().items()
        if "import sqlite_proposals" in text
        or ("sqlite_proposals import" in text and relative != "memory/sqlite_proposals.py")
    }
    assert importers == {"cli/proposals.py"}
    body = inspect.getsource(worker)
    assert "SQLiteProposalStore" not in body and ".accept(" not in body


def test_accepting_needs_a_question_or_the_hash_and_binds_the_write_to_what_was_shown():
    source = inspect.getsource(proposals_cli._accept)
    # Everything that can end the command comes before the store that writes.
    asked = source.index("_confirmed(")
    assert source.index("--yes needs --sha256") < asked < source.index("open_store(path).accept(")
    assert source.index("_print_proposal(") < asked
    # What the store is told was shown is the hash of the text this command
    # printed, worked out by the command (section 18.10, L1).
    assert "shown = content_hash(proposal.text)" in source and "expected_hash=shown" in source
    assert source.index("_intact(proposal)") < source.index("_print_proposal(")
    # The command has no way to accept more than one, and no option that
    # stands for "all".
    parser = inspect.getsource(proposals_cli.add_parser)
    assert "nargs" not in parser and "--all" not in parser
    # And the store compares under the write lock, before it stores.
    accept = inspect.getsource(sqlite_proposals.SQLiteProposalStore.accept)
    assert accept.index("expected_hash != actual") < accept.index("store_document(")
    assert accept.index("actual != proposal.content_hash") < accept.index("store_document(")
    assert accept.index("store_document(") < accept.index("append_record(")
    assert accept.count("self._database.transaction(write=True)") == 1


def test_no_retrieval_and_no_decision_of_the_queue_reads_a_proposal():
    """A proposal is in front of nobody: the table is named by the
    migration, by the write that proposes and by the store a person decides
    with. What a run retrieves, and which task is due, never look at it."""
    naming = {relative for relative, text in _sources().items() if "knowledge_proposals" in text}
    assert naming == {
        "memory/sqlite.py",
        "memory/sqlite_agents.py",
        "memory/sqlite_proposals.py",
    }
    for function in (
        sqlite_agents.SQLiteAgentStore.next_due,
        sqlite_agents.SQLiteAgentStore.claim,
        sqlite_agents.SQLiteAgentStore.recover_expired,
        sqlite_agents.fire_triggers,
        sqlite_agents.queue_verification,
    ):
        assert "propos" not in inspect.getsource(function).lower(), function.__name__
    # In the write that ends a task, what the step returned is passed on to
    # the worker and decides nothing.
    finish = inspect.getsource(sqlite_agents.SQLiteAgentStore.finish)
    assert not re.search(r"if .*proposed\.", finish)
    # The worker reports it, and does nothing else with it.
    assert "finished.proposal" not in inspect.getsource(worker._run_claim)


def test_a_conflict_is_a_view_that_stores_nothing_and_decides_nothing():
    """The comparison has no SQL and no write, only the delegation reads
    call it, and nothing that decides (due, claim, cancel, trigger, a
    check, a proposal) knows the word."""
    source = inspect.getsource(conflicts)
    assert "connection" not in source and "sqlite" not in source.lower()
    assert _callers("find_conflicts") == {"memory/conflicts.py", "memory/sqlite_delegation.py"}
    assert _callers("marked") == {"memory/sqlite_delegation.py"}
    assert "conflict" not in inspect.getsource(sqlite_agents).lower().replace("on conflict", "")
    for relative, text in _sources().items():
        for statement in _statements(text):
            assert "CONFLICT" not in statement.replace("ON CONFLICT", ""), relative
    # The worker shows a run what the store returned and reads no mark.
    assert "conflict" not in inspect.getsource(worker).lower()
    # What a comparison can return for a result: a number and one of two
    # words. Never an order of merit, never "the right one".
    found = conflicts.find_conflicts(
        [conflicts.Compared("a", "q", "1"), conflicts.Compared("b", "q", "2")]
    )
    assert set(found.values()) == {(1, "answers")}
