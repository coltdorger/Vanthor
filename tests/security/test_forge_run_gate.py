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

import argparse
import ast
import asyncio
import inspect
import json
import re
from pathlib import Path

import pytest

from tests.forge_helpers import (
    FORGE_SCOPE,
    Calls,
    approve_draft,
    approved_assignment,
    complete_task,
    make_checkout,
    to_working,
)
from vanthor.cli import forge as forge_cli
from vanthor.cli import forge_run, worker
from vanthor.cli.policy import known_tools
from vanthor.config.settings import Settings, env_name
from vanthor.core.errors import StorageError
from vanthor.memory import SQLiteSecurityStore, sqlite_forge
from vanthor.memory.agents import HAND_BACK_CODES
from vanthor.memory.forge import FILE_TOOLS, WRITE_TOOL, Changes, RepoConfig
from vanthor.memory.knowledge import content_hash
from vanthor.memory.sqlite_agents import SQLiteAgentStore
from vanthor.memory.sqlite_forge import SQLiteForgeStore
from vanthor.security.workspace import WorkspacePolicy
from vanthor.tools import ToolContext, ToolRegistry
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
def _claimed_planner(tmp_path: Path, *, name: str = "sandbox"):
    db = tmp_path / "data" / "vanthor.db"
    checkout = make_checkout((tmp_path / f"checkout-{name}").resolve())
    store, assignment = approved_assignment(db, checkout, working=False, start=True, name=name)
    stage = store.get_stage(FORGE_SCOPE, assignment.id, "planning")
    assert stage is not None
    agents = SQLiteAgentStore(db)
    planner = agents.get_agent(FORGE_SCOPE, "planner")
    assert planner is not None
    claim = agents.claim(FORGE_SCOPE, stage.task_id, worker="w", agent_revision=planner.revision)
    assert claim is not None
    return db, store, assignment, claim


def _forge_records(db: Path) -> list[tuple[str, dict]]:
    found = SQLiteSecurityStore(db).list_records(FORGE_SCOPE, limit=100, type_prefix="forge.")
    return [(record.type, record.data) for record in sorted(found, key=lambda r: r.sequence)]


def test_with_the_switch_off_a_stages_task_is_not_run_and_no_tool_is_built(tmp_path):
    db, store, assignment, claim = _claimed_planner(tmp_path)
    registry = ToolRegistry([])
    with pytest.raises(forge_run.NotRun) as caught:
        forge_run.prepare(settings_for(db), FORGE_SCOPE, claim, registry)
    assert caught.value.code == "forge_runs_off"
    assert "VANTHOR_FORGE_RUNS" in str(caught.value) and "decision 7" in str(caught.value)
    assert list(registry.names()) == []
    # The refusal, and with it the end of the assignment (review L2): a
    # stage whose task is not run does not wait for another attempt.
    refusal, failed = _forge_records(db)[-2:]
    assert refusal == (
        "forge.refused",
        {
            "assignment": assignment.id,
            "what": "run",
            "reason": "runs_off",
            "task": claim.task.id,
        },
    )
    assert failed[0] == "forge.stage.failed" and failed[1]["refused"] == "runs_off"
    found = store.get_assignment(FORGE_SCOPE, assignment.id)
    assert found is not None and found.status == "failed"
    # Switched on afterwards, that task is still not run: the assignment is over.
    with pytest.raises(forge_run.NotRun) as caught:
        forge_run.prepare(settings_for(db, VANTHOR_FORGE_RUNS="1"), FORGE_SCOPE, claim, registry)
    assert caught.value.code == "forge_stage_closed" and list(registry.names()) == []


def test_with_the_switch_on_the_same_kind_of_claim_gets_the_three_tools_that_read(tmp_path):
    """The switch is the only difference to the test above."""
    db, _store, _assignment, claim = _claimed_planner(tmp_path)
    registry = ToolRegistry([])
    run = forge_run.prepare(settings_for(db, VANTHOR_FORGE_RUNS="1"), FORGE_SCOPE, claim, registry)
    assert run is not None and run.stage == "planning"
    assert run.tools == frozenset(READ_TOOLS) == frozenset(registry.names())
    # The planner's run had its look at the checkout too (review L4).
    assert _forge_records(db)[-1][0] == "forge.base.checked"


# ================================================================ decision 5: where the model is
def _agent_with(tmp_path: Path, provider: str | None):
    db, _store, _assignment, claim = _claimed_planner(tmp_path)
    agent = claim.agent.model_copy(
        update={"config": claim.agent.config.model_copy(update={"provider": provider})}
    )
    return db, claim.model_copy(update={"agent": agent})


HOSTED_OLLAMA = (
    "http://ollama.example:11434",
    "https://10.0.0.5:11434",
    "http://localhost.example:11434",
    "http://127.0.0.1.example",
)


def test_a_stage_on_a_repository_that_is_not_the_sandbox_runs_only_with_a_local_model(tmp_path):
    """Review M2, and founder decision 5 as decided on 2026-12-01 ("yes,
    sandbox repo only"). What a file tool reads is sent to the agent's
    model provider. For a repository nobody marked as the sandbox, that
    provider is the mock one or Ollama on this machine, as before the
    decision: the switch alone opens nothing to a provider off this
    machine. (The helper's repository is *named* "sandbox". A name marks
    nothing.)"""
    db, store, assignment, claim = _claimed_planner(tmp_path)
    agent = claim.agent
    repo = store.get_repo(FORGE_SCOPE, "sandbox")
    assert repo is not None and repo.config.sandbox is False
    assert assignment.approval is not None and assignment.approval.sandbox is False

    def named(provider: str | None):
        return agent.model_copy(
            update={"config": agent.config.model_copy(update={"provider": provider})}
        )

    on = {"VANTHOR_FORGE_RUNS": "1"}

    def local(settings: Settings, who) -> str:
        # With the approval (the worker, gate 2) and without (gate 1).
        answers = {
            forge_run.provider_refusal(settings, who, repo, approval)
            for approval in (assignment.approval, None)
        }
        (answer,) = answers
        return answer

    assert local(settings_for(db, **on), named(None)) == ""
    assert local(settings_for(db, **on), named("mock")) == ""
    assert local(settings_for(db, VANTHOR_PROVIDER="ollama", **on), named(None)) == ""
    for url in ("http://localhost:11434", "http://127.0.0.1:11434", "http://[::1]:11434"):
        assert local(settings_for(db, VANTHOR_OLLAMA_BASE_URL=url, **on), named("ollama")) == ""
    for url in HOSTED_OLLAMA:
        why = local(settings_for(db, VANTHOR_OLLAMA_BASE_URL=url, **on), named("ollama"))
        assert "not this machine" in why and "decision 5" in why, url
        assert "repository sandbox is not marked as the sandbox" in why
    for provider in ("anthropic", "router"):
        why = local(settings_for(db, **on), named(provider))
        assert "decision 5" in why and "only the sandbox repository" in why
        # It says what a person would do, and no variable is named: there
        # is no setting for it.
        assert "`vanthor forge repo sandbox sandbox`" in why and "VANTHOR_" not in why
    # The worker's own provider counts when the agent names none.
    assert "decision 5" in local(settings_for(db, VANTHOR_PROVIDER="anthropic", **on), named(None))
    # And the agent's own wins over the worker's.
    assert local(settings_for(db, VANTHOR_PROVIDER="anthropic", **on), named("mock")) == ""


def _marked(repo, approval, *, now: bool, approved: bool):
    """The registration and the approval as they would be stored with the
    mark set now, and with it set when the assignment was approved."""
    return (
        repo.model_copy(update={"config": repo.config.model_copy(update={"sandbox": now})}),
        approval.model_copy(update={"sandbox": approved}),
    )


def test_a_hosted_provider_is_allowed_only_for_the_sandbox_as_approved_and_as_it_is_now(
    tmp_path,
):
    """Decision 5, decided: a hosted provider (Anthropic, Ollama on
    another host, the router) for the sandbox repository only. Three
    things must hold together: marked now, approved while marked, and the
    approval is of this registration."""
    db, store, assignment, claim = _claimed_planner(tmp_path)
    stored = store.get_repo(FORGE_SCOPE, "sandbox")
    assert stored is not None and assignment.approval is not None
    on = {"VANTHOR_FORGE_RUNS": "1"}
    hosted = [
        (settings_for(db, **on), "anthropic"),
        (settings_for(db, **on), "router"),
        *((settings_for(db, VANTHOR_OLLAMA_BASE_URL=url, **on), "ollama") for url in HOSTED_OLLAMA),
    ]

    def refusal(settings: Settings, provider: str, repo, approval) -> str:
        agent = claim.agent.model_copy(
            update={"config": claim.agent.config.model_copy(update={"provider": provider})}
        )
        return forge_run.provider_refusal(settings, agent, repo, approval)

    for settings, provider in hosted:
        # (a) The sandbox, approved as the sandbox: allowed.
        repo, approval = _marked(stored, assignment.approval, now=True, approved=True)
        assert refusal(settings, provider, repo, approval) == ""
        # Gate 1 has no approval yet: the mark as it is now.
        assert refusal(settings, provider, repo, None) == ""
        # (b) Not the sandbox: refused, whatever an approval says.
        for approved in (False, True):
            repo, approval = _marked(stored, assignment.approval, now=False, approved=approved)
            assert "is not marked as the sandbox" in refusal(settings, provider, repo, approval)
        assert "is not marked as the sandbox" in refusal(settings, provider, repo, None)
        # Marked after the approval: an assignment under way is not widened.
        repo, approval = _marked(stored, assignment.approval, now=True, approved=False)
        why = refusal(settings, provider, repo, approval)
        assert "was not when this assignment was approved" in why and "decision 5" in why
        # Another registration of the name (removed, registered again).
        repo, approval = _marked(stored, assignment.approval, now=True, approved=True)
        again = repo.model_copy(update={"revision": "f" * 32})
        assert refusal(settings, provider, again, approval) != ""
        # A removed repository is nobody's sandbox.
        gone = repo.model_copy(update={"status": "removed"})
        assert refusal(settings, provider, gone, approval) != ""
        assert refusal(settings, provider, gone, None) != ""


def _hosted_planner(tmp_path: Path, monkeypatch=None):
    """A planner's claimed task of an assignment that was approved on the
    sandbox, with the mark a person's step of the store wrote, and a
    worker whose provider is Ollama on another host."""
    db = tmp_path / "data" / "vanthor.db"
    checkout = make_checkout((tmp_path / "checkout-throwaway").resolve())
    store, draft = approved_assignment(db, checkout, name="throwaway", approve=False)
    assert _mark(store, "throwaway")
    assignment = approve_draft(db, store, draft, start=True, sandbox_shown=True)
    stage = store.get_stage(FORGE_SCOPE, assignment.id, "planning")
    assert stage is not None
    agents = SQLiteAgentStore(db)
    planner = agents.get_agent(FORGE_SCOPE, "planner")
    assert planner is not None
    claim = agents.claim(FORGE_SCOPE, stage.task_id, worker="w", agent_revision=planner.revision)
    assert claim is not None
    settings = settings_for(
        db,
        VANTHOR_FORGE_RUNS="1",
        VANTHOR_PROVIDER="ollama",
        VANTHOR_MODEL="llama3",
        VANTHOR_OLLAMA_BASE_URL="http://ollama.example:11434",
    )
    return db, store, assignment, claim, settings


def test_the_worker_sets_up_a_run_with_a_hosted_provider_for_the_sandbox(tmp_path):
    """(a) The whole of `prepare`, with a provider that is not on this
    machine: the three tools that read are built for the planner."""
    db, _store, assignment, claim, settings = _hosted_planner(tmp_path)
    assert assignment.approval is not None and assignment.approval.sandbox is True
    registry = ToolRegistry([])
    run = forge_run.prepare(settings, FORGE_SCOPE, claim, registry)
    assert run is not None and run.stage == "planning"
    assert run.tools == frozenset(READ_TOOLS) == frozenset(registry.names())
    assert "forge.refused" not in [kind for kind, _data in _forge_records(db)]
    # The switch is still the first thing asked: the mark switches nothing on.
    with pytest.raises(forge_run.NotRun) as caught:
        forge_run.prepare(
            settings.model_copy(update={"forge_runs": False}), FORGE_SCOPE, claim, ToolRegistry([])
        )
    assert caught.value.code == "forge_runs_off"


def _mark(store, name: str, *, sandbox: bool = True) -> bool:
    """As `forge repo sandbox` does it: for the registration as it is."""
    repo = store.get_repo(FORGE_SCOPE, name)
    assert repo is not None
    return store.mark_sandbox(
        FORGE_SCOPE,
        name,
        sandbox=sandbox,
        actor="os:test",
        confirmation="interactive" if sandbox else "not_asked",
        expected_revision=repo.revision,
    )


def test_a_cleared_mark_stops_the_next_run_of_an_assignment_that_is_under_way(tmp_path):
    """(c) The mark is read before every run, from the row as it is then.
    A person who clears it in the middle of an assignment stops the next
    run: nothing is built, nothing of the checkout is looked at, and the
    assignment fails with `sandbox_cleared` (decision 98)."""
    db, store, assignment, claim, settings = _hosted_planner(tmp_path)
    before = store.get_repo(FORGE_SCOPE, "throwaway")
    assert _mark(store, "throwaway", sandbox=False)
    after = store.get_repo(FORGE_SCOPE, "throwaway")
    # The registration is the one that was approved: it is the mark alone
    # that refuses, with its own word.
    assert before is not None and after is not None and before.revision == after.revision
    registry = ToolRegistry([])
    with pytest.raises(forge_run.NotRun) as caught:
        forge_run.prepare(settings, FORGE_SCOPE, claim, registry)
    assert caught.value.code == "forge_sandbox_cleared"
    assert "is not marked as the sandbox any more" in str(caught.value)
    assert list(registry.names()) == []
    kinds = [(kind, data.get("reason"), data.get("refused")) for kind, data in _forge_records(db)]
    assert kinds[-2:] == [
        ("forge.refused", "sandbox_cleared", None),
        ("forge.stage.failed", "run_refused", "sandbox_cleared"),
    ]
    assert "forge.base.checked" not in [kind for kind, _reason, _refused in kinds]
    found = store.get_assignment(FORGE_SCOPE, assignment.id)
    assert found is not None and found.status == "failed"


def test_a_cleared_mark_stops_an_assignment_of_the_sandbox_with_a_local_model_too(tmp_path):
    """Decision 98. Clearing the mark is an emergency stop for what was
    approved as the sandbox's. The store can't know whether the run that
    is going on is a hosted one, so the stop does not depend on where the
    model is: a stop that did would not be one."""
    db, store, assignment, claim, _settings = _hosted_planner(tmp_path)
    assert _mark(store, "throwaway", sandbox=False)
    registry = ToolRegistry([])
    with pytest.raises(forge_run.NotRun) as caught:
        forge_run.prepare(settings_for(db, VANTHOR_FORGE_RUNS="1"), FORGE_SCOPE, claim, registry)
    assert caught.value.code == "forge_sandbox_cleared" and list(registry.names()) == []
    found = store.get_assignment(FORGE_SCOPE, assignment.id)
    assert found is not None and found.status == "failed"


def test_clearing_the_mark_leaves_an_assignment_that_was_approved_as_local_only_alone(tmp_path):
    """The stop is for assignments approved as the sandbox's. One that a
    person approved as local-only, on the same repository, never could
    send anything off the machine, and goes on."""
    db, store, assignment, claim = _claimed_planner(tmp_path, name="plain")
    assert assignment.approval is not None and assignment.approval.sandbox is False
    assert _mark(store, "plain") and _mark(store, "plain", sandbox=False)
    registry = ToolRegistry([])
    run = forge_run.prepare(settings_for(db, VANTHOR_FORGE_RUNS="1"), FORGE_SCOPE, claim, registry)
    assert run is not None and run.tools == frozenset(READ_TOOLS)


def _call(registry: ToolRegistry, name: str, **arguments: object) -> dict:
    """One call of a tool as the runtime makes it."""
    outcome = registry.validate(name, arguments, frozenset(registry.names()))
    assert outcome.ok and outcome.tool is not None and outcome.arguments is not None
    context = ToolContext(
        execution_id="exec-1", tool_call_id="call-1", user_id="local", workspace_id="alpha"
    )
    return json.loads(
        asyncio.run(registry.execute(outcome.tool, outcome.arguments, context)).content
    )


def test_a_cleared_mark_stops_the_reads_of_a_run_that_is_going_on(tmp_path):
    """Review M1. `prepare` asks before a run starts, and a hosted run can
    go on for a long time after it. So the store asks again before every
    call of a tool: after `--clear`, the run that is going on is told
    nothing more of the checkout, and so its provider is sent nothing
    more of it. What it was sent before can't be taken back."""
    _db, store, _assignment, claim, settings = _hosted_planner(tmp_path)
    checkout = tmp_path / "checkout-throwaway"
    (checkout / "src").mkdir()
    (checkout / "src" / "calc.py").write_text("SECRET_SAUCE = 1\n", encoding="utf-8", newline="\n")
    registry = ToolRegistry([])
    assert forge_run.prepare(settings, FORGE_SCOPE, claim, registry) is not None
    # The run is going on: its tools answer.
    assert "SECRET_SAUCE" in _call(registry, "repo_read", path="src/calc.py")["text"]
    assert _call(registry, "repo_search", text="SECRET_SAUCE").get("error") is None
    # A person clears the mark. The same tool objects, the same lease.
    assert _mark(store, "throwaway", sandbox=False)
    for name, arguments in (
        ("repo_read", {"path": "src/calc.py"}),
        ("repo_list", {"path": "src"}),
        ("repo_search", {"text": "SECRET_SAUCE"}),
    ):
        answer = _call(registry, name, **arguments)
        assert "SECRET_SAUCE" not in json.dumps(answer), name
        assert "is not marked as the sandbox any more" in answer["error"]["message"], name
    # Marked again by a person, the run that still holds its lease reads again.
    assert _mark(store, "throwaway")
    assert "SECRET_SAUCE" in _call(registry, "repo_read", path="src/calc.py")["text"]


def test_a_cleared_mark_stops_the_writes_of_a_run_that_is_going_on(tmp_path):
    """Review M1, for the coder: the store's write step asks too, under
    its write lock, and no file changes."""
    db = tmp_path / "data" / "vanthor.db"
    checkout = make_checkout((tmp_path / "checkout-throwaway").resolve())
    (checkout / "src").mkdir()
    target = checkout / "src" / "calc.py"
    target.write_text("x = 1\n", encoding="utf-8", newline="\n")
    store, draft = approved_assignment(db, checkout, name="throwaway", approve=False)
    assert _mark(store, "throwaway")
    planning = approve_draft(db, store, draft, start=True, sandbox_shown=True)
    working = to_working(db, store, planning)
    assert working.approval is not None and working.approval.sandbox is True
    calls = Calls(store, working)
    first = calls(
        "repo_write", path="src/calc.py", expected_sha256=content_hash("x = 1\n"), content="x = 2\n"
    )
    assert first["written"] and target.read_text(encoding="utf-8") == "x = 2\n"
    assert _mark(store, "throwaway", sandbox=False)
    second = calls(
        "repo_write", path="src/calc.py", expected_sha256=content_hash("x = 2\n"), content="x = 3\n"
    )
    assert "is not marked as the sandbox any more" in second["error"]["message"]
    assert target.read_text(encoding="utf-8") == "x = 2\n"
    assert (
        "is not marked as the sandbox any more"
        in calls("repo_read", path="src/calc.py")["error"]["message"]
    )
    assert len(store.list_changes(FORGE_SCOPE, working.id)) == 1


def test_a_mark_set_after_the_approval_does_not_widen_that_assignment(tmp_path):
    """An approval copies what the person was shown, so that a later
    change does not widen an assignment that is under way. The mark is
    one more such thing."""
    db, store, assignment, claim = _claimed_planner(tmp_path, name="later")
    assert _mark(store, "later")
    settings = settings_for(
        db,
        VANTHOR_FORGE_RUNS="1",
        VANTHOR_PROVIDER="ollama",
        VANTHOR_MODEL="llama3",
        VANTHOR_OLLAMA_BASE_URL="http://ollama.example:11434",
    )
    with pytest.raises(forge_run.NotRun) as caught:
        forge_run.prepare(settings, FORGE_SCOPE, claim, ToolRegistry([]))
    assert caught.value.code == "forge_provider_not_local"
    assert "was not when this assignment was approved" in str(caught.value)
    found = store.get_assignment(FORGE_SCOPE, assignment.id)
    assert found is not None and found.status == "failed"


# ================================================================ decision 5: who sets the mark
def _calls_of(tree: ast.AST, name: str) -> int:
    return sum(
        isinstance(node, ast.Call)
        and (
            (isinstance(node.func, ast.Attribute) and node.func.attr == name)
            or (isinstance(node.func, ast.Name) and node.func.id == name)
        )
        for node in ast.walk(tree)
    )


def _sources() -> dict[str, str]:
    """Every module of the package, by its path under src/vanthor."""
    return {
        path.relative_to(SRC).as_posix(): path.read_text(encoding="utf-8")
        for path in sorted(SRC.rglob("*.py"))
    }


def _keyword_passes(tree: ast.AST, keyword: str) -> list[ast.expr]:
    """The value of every ``keyword=`` in a call."""
    return [
        passed.value
        for node in ast.walk(tree)
        if isinstance(node, ast.Call)
        for passed in node.keywords
        if passed.arg == keyword
    ]


def test_only_a_persons_command_marks_the_sandbox():
    """(d) The mark is what lets repository text leave the machine, so it
    is written in one place, by one command a person types, after a
    question. Read from the source of the **whole package** (memory/,
    cli/, context/ and security/ included): who calls the store's method,
    which SQL can change a registered repository's document, who tells an
    approval that the mark was shown, and who may even name these."""
    sources = _sources()
    trees = {name: ast.parse(text) for name, text in sources.items()}
    assert {"memory", "cli", "context", "security", "forge", "runtime", "gateway"} <= {
        name.split("/")[0] for name in sources
    }

    # 1. One caller of the method that writes the mark: the command, twice
    # (to set, and to clear). Nothing else in the package even names it.
    callers = {name: _calls_of(tree, "mark_sandbox") for name, tree in trees.items()}
    assert {name: count for name, count in callers.items() if count} == {"cli/forge.py": 2}
    assert sorted(name for name, text in sources.items() if "mark_sandbox" in text) == [
        "cli/forge.py",
        "memory/sqlite_forge.py",
    ]

    # 2. The SQL. Every string constant in the package that updates
    # `forge_repos`, whitespace collapsed. Three statements, all in the
    # store, and each names the state it is for.
    updates: dict[str, list[str]] = {}
    for name, tree in trees.items():
        for node in ast.walk(tree):
            if isinstance(node, ast.Constant) and isinstance(node.value, str):
                statement = " ".join(node.value.split())
                if re.search(r"\bUPDATE\s+forge_repos\b", statement, re.IGNORECASE):
                    updates.setdefault(name, []).append(statement)
    assert list(updates) == ["memory/sqlite_forge.py"]
    statements = updates["memory/sqlite_forge.py"]
    assert len(statements) == 3
    writes_config = [text for text in statements if re.search(r"\bconfig\s*=", text)]
    # Two of them write the document. One only for a row that is removed
    # (registering a name again, which refuses a document with the mark):
    again = [text for text in writes_config if "status = 'removed'" in text]
    # and exactly one for a row that is registered: the mark's own.
    registered = [text for text in writes_config if "status = 'removed'" not in text]
    assert len(writes_config) == 2 and len(again) == 1 and len(registered) == 1
    assert registered[0].endswith("AND status = 'registered'")
    assert "revision" not in registered[0] and "path" not in registered[0]
    assert registered[0] == " ".join(sqlite_forge._SQL_MARK_SANDBOX.split())
    # No other spelling reaches the table: nothing builds such a statement
    # from pieces, in any module.
    for name, text in sources.items():
        mentions = len(re.findall(r"UPDATE\s+forge_repos", text))
        assert mentions == (3 if name == "memory/sqlite_forge.py" else 0), name
    # That statement is used once, by the method, with the record.
    store_source = sources["memory/sqlite_forge.py"]
    assert store_source.count("_SQL_MARK_SANDBOX") == 2
    method = inspect.getsource(SQLiteForgeStore.mark_sandbox)
    assert method.count("_SQL_MARK_SANDBOX") == 1 and "FORGE_REPO_SANDBOX" in method
    # And the registration refuses a document that claims the mark, before
    # it opens its transaction.
    registering = inspect.getsource(SQLiteForgeStore.register_repo)
    assert registering.index("if config.sandbox:") < registering.index("transaction(")

    # 3. One place tells an approval that the mark was shown: gate 1, from
    # the row it printed. The store only hands that on, and stores no more
    # than the row has.
    shown = {
        name: [ast.unparse(value) for value in _keyword_passes(tree, "sandbox_shown")]
        for name, tree in trees.items()
    }
    assert {name: values for name, values in shown.items() if values} == {
        "cli/forge.py": ["repo.config.sandbox"],
        "memory/sqlite_forge.py": ["sandbox_shown"],
    }
    stored = {
        name: sorted(ast.unparse(value) for value in _keyword_passes(tree, "sandbox"))
        for name, tree in trees.items()
    }
    assert {name: values for name, values in stored.items() if values} == {
        # The command: clear, set. Nothing computed.
        "cli/forge.py": ["False", "True"],
        # The approval's copy: as shown and as stored, under the write lock.
        "memory/sqlite_forge.py": ["sandbox_shown and repo.config.sandbox"],
    }
    # The document is rewritten with the mark in one expression only.
    assert store_source.count("update={'sandbox'") + store_source.count('update={"sandbox"') == 1

    # 4. Setting it asks a person first, and binds what was shown (decision
    # 99). Clearing narrows, and asks nothing.
    command = inspect.getsource(forge_cli._repo_sandbox)
    # It asks as a gate does: a person at a terminal, and no --yes
    # (ADR-0026, decision 13).
    assert command.index("_confirmed_in_person(") < command.index("sandbox=True")
    assert command.count("_confirmed") == 1
    assert 'if not args.clear:\n        _refuse_yes(args, "repo sandbox")' in command
    assert "expected_revision=found.revision" in command

    # 5. Who may name the functions that read the mark: the store, the two
    # modules that open it, and the types. No tool, no runtime, no context
    # builder, no security module, no plugin, no gateway.
    readers = ("hosted_allowed", "sandbox_withdrawn")
    assert sorted(name for name, text in sources.items() if any(r in text for r in readers)) == [
        "cli/forge.py",
        "cli/forge_run.py",
        "memory/forge.py",
        "memory/sqlite_forge.py",
    ]
    assert not hasattr(Changes, "mark_sandbox")
    # The file tools and the rest of forge/ know nothing of the mark at all.
    for name, text in sources.items():
        if name.startswith("forge/"):
            assert "sandbox" not in text.lower(), name

    # 6. No setting: the answer to decision 5 is not something `.env` holds.
    assert not [name for name in Settings.model_fields if "sandbox" in name or "hosted" in name]
    example = (REPO / ".env.example").read_text(encoding="utf-8")
    assert not re.findall(r"^\s*#?\s*VANTHOR_\w*(SANDBOX|HOSTED)\w*\s*=", example, re.MULTILINE)
    # The worker never marks anything: it only asks.
    for module in (forge_run, worker):
        assert "mark_sandbox" not in inspect.getsource(module)


def test_a_registration_never_marks_the_sandbox(tmp_path):
    """(d) Neither the store's registration nor the command's: `repo add`
    has no option for it, and a document that claims the mark is not
    stored."""
    db = tmp_path / "data" / "vanthor.db"
    checkout = make_checkout((tmp_path / "checkout-x").resolve())
    store, _draft = approved_assignment(db, checkout, name="first", approve=False)
    with pytest.raises(StorageError, match="does not mark a repository as the sandbox"):
        store.register_repo(
            FORGE_SCOPE,
            "second",
            path=str(tmp_path / "elsewhere"),
            config=RepoConfig(sandbox=True),
            actor="os:test",
            confirmation="preapproved",
        )
    assert store.get_repo(FORGE_SCOPE, "second") is None
    parser = argparse.ArgumentParser()
    forge_cli.add_parser(parser.add_subparsers(dest="command"))
    with pytest.raises(SystemExit):
        parser.parse_args(["forge", "repo", "add", "x", "--path", "checkout", "--sandbox"])


def test_a_stages_task_is_not_run_for_an_agent_whose_model_is_elsewhere(tmp_path):
    db, claim = _agent_with(tmp_path, "anthropic")
    registry = ToolRegistry([])
    with pytest.raises(forge_run.NotRun) as caught:
        forge_run.prepare(settings_for(db, VANTHOR_FORGE_RUNS="1"), FORGE_SCOPE, claim, registry)
    assert caught.value.code == "forge_provider_not_local"
    assert "decision 5" in str(caught.value) and list(registry.names()) == []
    kinds = [(kind, data.get("reason"), data.get("refused")) for kind, data in _forge_records(db)]
    assert kinds[-2:] == [
        ("forge.refused", "provider_not_local", None),
        ("forge.stage.failed", "run_refused", "provider_not_local"),
    ]
    # Nothing of the checkout was looked at for it.
    assert "forge.base.checked" not in [kind for kind, _reason, _refused in kinds]


# ================================================================ ordinary tasks
def test_an_ordinary_task_is_untouched_whatever_becomes_of_forges_tables(tmp_path, monkeypatch):
    """Review L7 of slice 3. For a task that is no stage's, nothing of
    Forge is opened for writing and no key is read.

    Review L4 of slice 4 changed what a look that fails means: whether the
    task is a stage's is then not known, so it is not run as an ordinary
    task (a reviewer's would have run with its agent's own tools). It is
    handed back to the queue, uncounted, and nothing fails."""
    db, _store, _assignment, _claim = _claimed_planner(tmp_path)
    agents = SQLiteAgentStore(db)
    coder = agents.get_agent(FORGE_SCOPE, "coder")
    assert coder is not None
    task = agents.enqueue(FORGE_SCOPE, "coder", "Say hi.", actor="os:test")
    claim = agents.claim(FORGE_SCOPE, task.id, worker="w", agent_revision=coder.revision)
    assert claim is not None
    opened: list[bool] = []
    real = forge_run.SQLiteForgeStore

    class Watched(real):  # type: ignore[misc, valid-type]
        def __init__(self, path, **options):
            opened.append(bool(options.get("read_only")))
            super().__init__(path, **options)

    monkeypatch.setattr(forge_run, "SQLiteForgeStore", Watched)
    monkeypatch.setattr(
        forge_run.security,
        "open_argument_key",
        lambda path: pytest.fail("the audit key was opened for an ordinary task"),
    )
    registry = ToolRegistry([])
    settings = settings_for(db, VANTHOR_FORGE_RUNS="1")
    assert forge_run.prepare(settings, FORGE_SCOPE, claim, registry) is None
    assert opened == [True]

    def broken(*_args: object, **_options: object):
        raise StorageError("the forge tables can't be read")

    for name in ("has_forge_tables", "SQLiteForgeStore"):
        with monkeypatch.context() as patch:
            patch.setattr(forge_run, name, broken)
            with pytest.raises(forge_run.NotRun) as unconfirmed:
                forge_run.prepare(settings, FORGE_SCOPE, claim, registry)
        refusal = unconfirmed.value
        assert (refusal.code, refusal.hand_back, refusal.checking) == (
            "forge_unconfirmed",
            True,
            False,
        )
        assert refusal.code in HAND_BACK_CODES
    # Nothing was registered, opened for writing or recorded for it.
    assert list(registry.names()) == []
    assert opened == [True]
    # And a database with no forge tables at all still has only ordinary
    # tasks: nothing to confirm, nothing handed back.
    with monkeypatch.context() as patch:
        patch.setattr(forge_run, "has_forge_tables", lambda _path: False)
        assert forge_run.prepare(settings, FORGE_SCOPE, claim, registry) is None


def _claimed_reviewer(tmp_path: Path):
    """A reviewer's task of an assignment under review, claimed."""
    db = tmp_path / "data" / "vanthor.db"
    checkout = make_checkout((tmp_path / "checkout-review").resolve())
    (checkout / "src").mkdir()
    before = "x = 1\n"
    (checkout / "src" / "calc.py").write_text(before, encoding="utf-8", newline="\n")
    store, working = approved_assignment(db, checkout)
    stage = store.get_stage(FORGE_SCOPE, working.id, "working")
    assert stage is not None
    wrote = Calls(store, working, task_id=stage.task_id)(
        "repo_write", path="src/calc.py", expected_sha256=content_hash(before), content="x = 2\n"
    )
    assert wrote["written"]
    complete_task(db, FORGE_SCOPE, stage.task_id, "Done.")
    assert store.settle_stage(FORGE_SCOPE, working.id) == "reviewing"
    review = store.get_stage(FORGE_SCOPE, working.id, "reviewing")
    assert review is not None
    agents = SQLiteAgentStore(db)
    reviewer = agents.get_agent(FORGE_SCOPE, "reviewer")
    assert reviewer is not None
    claim = agents.claim(FORGE_SCOPE, review.task_id, worker="w", agent_revision=reviewer.revision)
    assert claim is not None
    return db, store, working, claim


def test_a_stages_task_is_never_run_as_an_ordinary_task_when_its_stage_cant_be_confirmed(
    tmp_path, monkeypatch
):
    """Review L4 of slice 4. A reviewer's task is a check with no tool of
    its own. If the look that says so fails, `prepare` does not answer
    "not a stage's task" (the worker would then run it with the agent's
    own tools and no reservation): it refuses, with a code the queue
    hands back."""
    db, store, working, claim = _claimed_reviewer(tmp_path)
    settings = settings_for(db, VANTHOR_FORGE_RUNS="1")
    registry = ToolRegistry([])

    def broken(*_args: object, **_options: object):
        raise StorageError("the forge tables can't be read")

    for name in ("has_forge_tables", "SQLiteForgeStore"):
        with monkeypatch.context() as patch:
            patch.setattr(forge_run, name, broken)
            with pytest.raises(forge_run.NotRun) as unconfirmed:
                forge_run.prepare(settings, FORGE_SCOPE, claim, registry)
        assert unconfirmed.value.code == "forge_unconfirmed" and unconfirmed.value.hand_back
    # Nothing failed and nothing was recorded: it is looked at again.
    found = store.get_assignment(FORGE_SCOPE, working.id)
    assert found is not None and found.status == "reviewing"
    assert not [kind for kind, _ in _forge_records(db) if kind == "forge.refused"]
    # The worker reads `hand_back` and nothing else to decide that: a
    # refusal that is handed back is not final and not an attempt.
    source = inspect.getsource(worker)
    assert "stage_refused, checking = not exc.hand_back, exc.checking" in source
    assert "attempted=not handed_back" in source


def test_a_reviewers_task_that_is_refused_is_refused_as_a_check(tmp_path, monkeypatch):
    """Review L4 of slice 4, the second way: a refusal before the writing
    store is open (`invalid`) now says that the task was a review's, so
    its end sets off no trigger of the reviewer, like every other refusal
    of a review. A planner's refusal at the same place is no check."""

    def no_key(_path: object) -> bytes:
        raise StorageError("the audit key can't be read")

    for claimed, checking in ((_claimed_reviewer, True), (_claimed_planner, False)):
        db, _store, _assignment, claim = claimed(tmp_path / str(checking))
        with monkeypatch.context() as patch:
            patch.setattr(forge_run.security, "open_argument_key", no_key)
            with pytest.raises(forge_run.NotRun) as refused:
                forge_run.prepare(
                    settings_for(db, VANTHOR_FORGE_RUNS="1"),
                    FORGE_SCOPE,
                    claim,
                    ToolRegistry([]),
                )
        refusal = refused.value
        assert (refusal.code, refusal.checking, refusal.hand_back) == (
            "forge_invalid",
            checking,
            False,
        )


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


def test_the_switch_is_read_in_these_places_and_set_in_none():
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
    # And (slice 6) starting a fix round, the command line's third: with
    # the switch off no coder's task is queued by any command.
    assert readers == {"cli/policy.py": 1, "cli/forge.py": 3, "cli/forge_run.py": 1}
    # Nothing in the source sets the variable or defaults it to on.
    for path in sorted(SRC.rglob("*.py")):
        text = path.read_text(encoding="utf-8")
        assert "forge_runs=True" not in text and "forge_runs = True" not in text, path


def test_the_worker_knows_two_functions_of_forge_and_nothing_else():
    source = inspect.getsource(worker)
    used = set(re.findall(r"forge_run\.(\w+)", source))
    assert used == {
        "prepare",
        "settle_stages",
        "NotRun",
        "StageRun",
        "TOOL_NAMES",
        # ADR-0026: whether an agent names the Claude Code CLI, the word a
        # task of such an agent that is no coder's stage is refused with,
        # and the one call that runs the stage. What that call does (the
        # copy, the process, the files) is ``forge_run``'s and not spelled
        # in the worker.
        "runs_coder_process",
        "CODER_ONLY_CODE",
        "run_coder",
    }
    assert source.count("forge_run.run_coder(") == 1
    assert "coder_process." not in source and "subprocess" not in source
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
    # ADR-0027 permits one scoped read for the revision check. The queue
    # still cannot move a stage or read plans, reviews or assignments.
    references = [
        node.value
        for node in ast.walk(agents_tree)
        if isinstance(node, ast.Constant)
        and isinstance(node.value, str)
        and node.value != ast.get_docstring(agents_tree)
        and "forge_" in node.value.lower()
    ]
    assert references == [
        "SELECT assignment_id FROM forge_stages "
        "WHERE user_id = ? AND workspace_id = ? AND task_id = ?"
    ]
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


def test_the_sentence_of_agents_md_says_what_the_founder_decided():
    """Decision 7 was decided by the founder (2026-12-01): file tools only for an
    approved assignment. The old sentence is gone, the new one names the four
    tools and their limits, and the switch is still documented as off by default."""
    agents_md = (REPO / "AGENTS.md").read_text(encoding="utf-8")
    assert "The model gets no file or knowledge tool." not in agents_md
    assert "PENDING founder decision 7" not in agents_md
    assert "no file tool except\nthe four forge tools" in agents_md
    assert "one claimed task of one approved assignment" in agents_md
    assert "never available to `vanthor run`" in agents_md
    assert "stays off by default (decision 48)" in agents_md


# ================================================================ the review (slice 4)
def test_a_reviewing_run_is_built_with_no_tool_and_as_a_check():
    """Section 18. The third stage's run is a check: what it is shown is
    built by the harness, and nothing is put into its registry. Held to
    the source, so that a later change can't hand a reviewer a file tool
    by building the stage the way the first two are built."""
    function = next(
        node
        for node in ast.walk(ast.parse(inspect.getsource(forge_run)))
        if isinstance(node, ast.FunctionDef) and node.name == "_prepare_review"
    )
    # The code, without the docstring that says what it does not do.
    review = "\n".join(ast.unparse(node) for node in function.body[1:])
    assert "registry" not in {arg.arg for arg in function.args.args}
    for word in ("file_tools", "registry", "register(", "check_base"):
        assert word not in review, word
    assert "tools=frozenset()" in review and "checking=True" in review
    # What is shown is the requirement and the harness's diff, each
    # cleaned before it is framed, and the token comes from the store.
    assert "clean(assignment.requirement)" in review and "review_diff(" in review
    assert "store.record_shown(" in review and "new_verdict_token" not in review
    # The stage is recognised before any tool is looked at or built.
    source = inspect.getsource(forge_run.prepare)
    assert source.index("_prepare_review(") < source.index("file_tools(")
    # And the worker runs it with a checking run's configuration: no tool,
    # no approval, nobody to delegate to, whatever the agent may use.
    run = (SRC / "cli" / "worker.py").read_text(encoding="utf-8")
    assert "if stage is not None and stage.checking:" in run
    assert "config, shown = for_checking(config), stage.shown" in run
    # The file tools know of two stages, and the review is not one.
    from vanthor.memory.forge import STAGES, TOOL_STAGES

    assert set(STAGES) - set(TOOL_STAGES) == {"reviewing"}


def test_only_the_reviewing_run_is_told_the_token_of_a_review():
    sources = {
        path.relative_to(SRC).as_posix(): path.read_text(encoding="utf-8")
        for path in SRC.rglob("*.py")
    }
    # The column is named in the migration and in the Forge store, and
    # nowhere else: no command, no tool and no view of a review reads it.
    assert {name for name, text in sources.items() if "verdict_token" in text} >= {
        "memory/sqlite.py",
        "memory/sqlite_forge.py",
    }
    for name, text in sources.items():
        if name.startswith(("cli/forge.py", "forge/", "agents/", "tools/")):
            assert "verdict_token" not in text, name
            assert "_SQL_REVIEW_MARK" not in text, name
    store = sources["memory/sqlite_forge.py"]
    # Selected in two places: for the run that holds the lease, and where
    # the answer is read. Never returned by a method that looks.
    assert store.count("_SQL_REVIEW_MARK,") == 2
