"""Helpers for the Forge tests: a git checkout made of plain files, and
(slice 2) an approved assignment on one, with its file tools called the way
the runtime calls a tool: through a registry.

Since slice 3 a file is written only for an assignment in ``working``
whose checkout was read again (ADR-0022, decision 43 and section 17), so
:func:`approved_assignment` takes one all the way there by default, through
the store's own steps: the approval that queues the planner's task, that
task completed, the plan stored and approved, the base commit checked.
``working=False`` stops after the approval, as slice 1 left it.

No test here runs git. Which commit a checkout is at is written in two or
three small text files, and these helpers write them the way git does.
"""

from __future__ import annotations

import asyncio
import json
import os
import sqlite3
import tempfile
from contextlib import closing, contextmanager
from datetime import UTC, datetime, timedelta
from decimal import Decimal
from pathlib import Path

from vanthor.forge.tools import file_tools
from vanthor.memory import Scope
from vanthor.memory.agents import AgentConfig, Claim, TaskOutcome
from vanthor.memory.forge import (
    Assignment,
    AssignmentConfig,
    RepoConfig,
    Roles,
    plan_hash,
    requirement_hash,
)
from vanthor.memory.sqlite import MIGRATIONS
from vanthor.memory.sqlite_agents import SQLiteAgentStore
from vanthor.memory.sqlite_forge import SQLiteForgeStore
from vanthor.tools import ToolContext, ToolRegistry
from vanthor.tools.registry import off_loop

COMMIT = "a5288e4e87a593702a0efe596ad27beabfd9a3ce"
OTHER_COMMIT = "0f1e2d3c4b5a69788796a5b4c3d2e1f00f1e2d3c"


def make_checkout(
    root: Path,
    *,
    commit: str = COMMIT,
    branch: str = "main",
    packed: bool = False,
) -> Path:
    """A checkout with its own ``.git`` directory, at ``commit`` on
    ``branch`` (``""``: the commit is checked out directly). ``packed``:
    the branch is in ``packed-refs`` and has no file of its own."""
    git = root / ".git"
    (git / "refs" / "heads").mkdir(parents=True)
    set_head(git, commit=commit, branch=branch, packed=packed)
    return root


def set_head(
    git: Path, *, commit: str = COMMIT, branch: str = "main", packed: bool = False
) -> None:
    if not branch:
        (git / "HEAD").write_text(f"{commit}\n", encoding="utf-8")
        return
    (git / "HEAD").write_text(f"ref: refs/heads/{branch}\n", encoding="utf-8")
    if packed:
        (git / "packed-refs").write_text(
            "# pack-refs with: peeled fully-peeled sorted \n"
            f"{OTHER_COMMIT} refs/heads/another\n"
            f"{commit} refs/heads/{branch}\n"
            f"{OTHER_COMMIT} refs/tags/v1\n"
            f"^{OTHER_COMMIT}\n",
            encoding="utf-8",
        )
        return
    ref = git.joinpath("refs", "heads", *branch.split("/"))
    ref.parent.mkdir(parents=True, exist_ok=True)
    ref.write_text(f"{commit}\n", encoding="utf-8")


def make_worktree(main: Path, root: Path, *, commit: str = COMMIT, branch: str = "work") -> Path:
    """A second checkout of the repository at ``main``, as ``git worktree
    add`` makes one: ``.git`` is a file that names a directory under the
    main repository's ``.git``, and the branch is stored in the main one."""
    private = main / ".git" / "worktrees" / root.name
    private.mkdir(parents=True)
    root.mkdir(parents=True)
    (root / ".git").write_text(f"gitdir: {private}\n", encoding="utf-8")
    (private / "commondir").write_text("../..\n", encoding="utf-8")
    (private / "HEAD").write_text(f"ref: refs/heads/{branch}\n", encoding="utf-8")
    (main / ".git" / "refs" / "heads" / branch).write_text(f"{commit}\n", encoding="utf-8")
    return root


# ---------------------------------------------------------------- slice 2
def _can_link() -> bool:
    """Whether this platform and this account can make a symbolic link.
    Asked once, by making one: on Windows it depends on a privilege, not on
    whether ``os.symlink`` exists."""
    if not hasattr(os, "symlink"):
        return False
    with tempfile.TemporaryDirectory() as directory:
        target = Path(directory) / "target"
        target.mkdir()
        try:
            os.symlink(target, Path(directory) / "link", target_is_directory=True)
        except (OSError, NotImplementedError):
            return False
    return True


# The tests of links run wherever a link can be made, and only there.
LINKS = _can_link()
# Windows keeps no POSIX mode, and translates "\n" in a file opened as text:
# every fixture here writes its files with ``newline="\n"`` or as bytes.
WINDOWS = os.name == "nt"

FORGE_SCOPE = Scope(user_id="local", workspace_id="alpha")
FORGE_START = datetime(2026, 11, 26, 12, 7, tzinfo=UTC)
FORGE_KEY = b"k" * 32
FORGE_ACTOR = "os:test"
_TEAM = ("planner", "coder", "reviewer")


class Ticking:
    """A clock that is handed in: a second later every time it is asked."""

    def __init__(self) -> None:
        self.now = FORGE_START

    def __call__(self) -> datetime:
        self.now += timedelta(seconds=1)
        return self.now


def approved_assignment(
    db: Path,
    checkout: Path,
    *,
    writable: tuple[str, ...] = ("src/**", "tests/**"),
    protected: tuple[str, ...] = (),
    unreadable: tuple[str, ...] = (),
    scope: Scope = FORGE_SCOPE,
    name: str = "sandbox",
    working: bool = True,
    start: bool = False,
    cost_limit: Decimal | None = None,
    approve: bool = True,
) -> tuple[SQLiteForgeStore, Assignment]:
    """A store, and one assignment a person approved on ``checkout``
    (``approve=False``: the draft, for a test that approves it itself with
    :func:`approve_draft`). With
    ``working`` (the default) its plan is approved too and its checkout was
    found at the base commit: the state in which a file may be written.
    ``start`` without ``working``: stopped in ``planning``, with the
    planner's task queued."""
    agents = SQLiteAgentStore(db, clock=lambda: FORGE_START)
    for agent in _TEAM:
        if agents.get_agent(scope, agent) is None:
            agents.create_agent(
                scope, agent, AgentConfig(), actor=FORGE_ACTOR, confirmation="preapproved"
            )
    store = SQLiteForgeStore(db, clock=Ticking(), digest_key=FORGE_KEY)
    store.register_repo(
        scope,
        name,
        path=str(checkout),
        config=RepoConfig(
            writable=writable,
            protected=protected,
            unreadable=unreadable,
            roles=Roles(planner="planner", coder="coder", reviewer="reviewer"),
        ),
        actor=FORGE_ACTOR,
        confirmation="interactive",
    )
    draft = store.create_assignment(
        scope,
        repo=name,
        title="Add add()",
        requirement="Add a function that adds two numbers.",
        config=AssignmentConfig(cost_limit=cost_limit),
        actor=FORGE_ACTOR,
    )
    if not approve:
        return store, draft
    done = approve_draft(db, store, draft, start=working or start)
    if not working:
        return store, done
    return store, to_working(db, store, done)


def approve_draft(
    db: Path,
    store: SQLiteForgeStore,
    draft: Assignment,
    *,
    start: bool = False,
    sandbox_shown: bool = False,
) -> Assignment:
    """Approve ``draft`` as a person's command does: with the registration
    and the agents as they are stored now. ``sandbox_shown``: the person
    was shown that the repository is marked as the sandbox (decision 5)."""
    scope = draft.scope
    agents = SQLiteAgentStore(db, clock=lambda: FORGE_START)
    repo = store.get_repo(scope, draft.repo)
    assert repo is not None
    revisions = {}
    for agent in _TEAM:
        found = agents.get_agent(scope, agent)
        assert found is not None
        revisions[agent] = found.revision
    return store.approve(
        scope,
        draft.id,
        expected_hash=requirement_hash(draft.requirement),
        expected_repo_revision=repo.revision,
        expected_agent_revisions=revisions,
        base_commit=COMMIT,
        base_branch="main",
        actor=FORGE_ACTOR,
        confirmation="interactive",
        start=start,
        sandbox_shown=sandbox_shown,
    )


PLAN = "1. Add add() to src/calc.py.\n2. Test it."


# The claims the helpers hold, by task: a file tool works only for the run
# that holds the lease of its stage's task (ADR-0022, section 17.11, L1), so
# a test that calls a tool needs the claim a worker would have.
_CLAIMS: dict[tuple[str, str], Claim] = {}


def claim_task(db: Path, scope: Scope, task_id: str) -> Claim:
    """Claim a queued task as a worker does, and keep the claim. The same
    claim is handed back for a task these helpers already hold."""
    key = (str(db), task_id)
    if key in _CLAIMS:
        return _CLAIMS[key]
    agents = SQLiteAgentStore(db, clock=lambda: FORGE_START + timedelta(days=1))
    task = agents.get_task(scope, task_id)
    assert task is not None
    agent = agents.get_agent(scope, task.agent_id)
    assert agent is not None
    held = agents.claim(scope, task_id, worker="w", agent_revision=agent.revision)
    assert held is not None
    _CLAIMS[key] = held
    return held


def forget_claim(db: Path, task_id: str) -> None:
    """Drop a claim these helpers hold: its run is over."""
    _CLAIMS.pop((str(db), task_id), None)


def lease_of(db: Path, task_id: str) -> str:
    """The lease token of a claim these helpers hold, or ``""``."""
    held = _CLAIMS.get((str(db), task_id))
    return "" if held is None else held.lease_token


def complete_task(db: Path, scope: Scope, task_id: str, result: str | None = PLAN) -> None:
    """Claim a queued task and end it as completed with ``result``, as the
    worker does after a run. No model and no run: the queue's own writes."""
    agents = SQLiteAgentStore(db, clock=lambda: FORGE_START + timedelta(days=1))
    held = claim_task(db, scope, task_id)
    _CLAIMS.pop((str(db), task_id), None)
    done = agents.finish(
        scope, task_id, held.lease_token, TaskOutcome(state="completed", result=result)
    )
    assert done.accepted


def to_working(
    db: Path, store: SQLiteForgeStore, assignment: Assignment, *, commit: str = COMMIT
) -> Assignment:
    """Take an assignment in ``planning`` to ``working`` with its base
    commit checked, through the store's own steps."""
    scope = assignment.scope
    planning = store.get_stage(scope, assignment.id, "planning")
    assert planning is not None
    complete_task(db, scope, planning.task_id)
    assert store.settle_stage(scope, assignment.id) == "plan_ready"
    coder = SQLiteAgentStore(db).get_agent(scope, assignment.config.roles.coder)
    assert coder is not None
    store.approve_plan(
        scope,
        assignment.id,
        expected_hash=plan_hash(PLAN),
        expected_coder_revision=coder.revision,
        base_commit=commit,
        actor=FORGE_ACTOR,
        confirmation="interactive",
    )
    queued = store.get_stage(scope, assignment.id, "working")
    assert queued is not None
    # The coder's task is claimed, as the worker would have it when it
    # builds the tools: the claim is kept for `Calls`.
    claim_task(db, scope, queued.task_id)
    assert store.check_base(scope, assignment.id, task_id=queued.task_id, commit=commit)
    found = store.get_assignment(scope, assignment.id)
    assert found is not None and found.status == "working"
    return found


class Calls:
    """The file tools of one assignment, in a registry, called as the
    runtime calls a tool: arguments validated, the handler run with a
    timeout, the result as JSON."""

    def __init__(
        self,
        store: SQLiteForgeStore,
        assignment: Assignment,
        *,
        write: bool = True,
        task_id: str | None = None,
        lease_token: str | None = None,
        scope: Scope | None = None,
    ) -> None:
        # By default the run a worker would have: the task of the stage
        # the assignment is in, under the claim the helpers hold for it.
        get_stage = getattr(store, "get_stage", None)
        stage = (
            get_stage(assignment.scope, assignment.id, assignment.status)
            if get_stage is not None and assignment.status in ("planning", "working")
            else None
        )
        if task_id is None:
            task_id = "task-1" if stage is None else stage.task_id
        if lease_token is None:
            held = _CLAIMS.get((str(store.path), task_id))
            lease_token = "" if held is None else held.lease_token
        # The task the tools were built for: what a row and a record name.
        self.task_id = task_id
        self.registry = ToolRegistry(
            file_tools(
                store,
                assignment,
                data_directory=store.path.parent,
                task_id=task_id,
                lease_token=lease_token,
                write=write,
                # As the worker builds them (cli/forge_run.py): a write
                # runs in a thread that is told when its caller left.
                off_loop=off_loop,
            )
        )
        scope = scope or assignment.scope
        self.context = ToolContext(
            execution_id="exec-1",
            tool_call_id="call-1",
            user_id=scope.user_id,
            workspace_id=scope.workspace_id,
        )

    def __call__(self, name: str, **arguments: object) -> dict:
        outcome = self.registry.validate(name, arguments, frozenset(self.registry.names()))
        if not outcome.ok:
            return {"error": {"code": outcome.error_code, "message": outcome.error}}
        assert outcome.tool is not None and outcome.arguments is not None
        result = asyncio.run(self.registry.execute(outcome.tool, outcome.arguments, self.context))
        return json.loads(result.content)

    def read_hash(self, path: str) -> str:
        return str(self("repo_read", path=path)["sha256"])


def refused(result: dict) -> str:
    """The message of a refusal, or ``""`` for a result that is none."""
    error = result.get("error")
    return "" if error is None else str(error["message"])


@contextmanager
def historical_stages(db, monkeypatch, version):
    """Seed a historical database with today's Forge writer, then remove
    its temporary revision column before the compatibility test begins."""
    with monkeypatch.context() as patch:
        patch.setattr("vanthor.memory.sqlite.MIGRATIONS", MIGRATIONS[:version])
        patch.setattr("vanthor.memory.sqlite.LATEST_VERSION", version)
        patch.setattr("vanthor.memory.sqlite_agents.LATEST_VERSION", version)
        patch.setattr("vanthor.memory.sqlite_agents.STAGE_REVISION_VERSION", version)
        SQLiteForgeStore(db)
        with closing(sqlite3.connect(db)) as connection:
            connection.execute(MIGRATIONS[24].statements[0])
            connection.execute(MIGRATIONS[25].statements[0])
        yield
        with closing(sqlite3.connect(db)) as connection:
            connection.execute("DROP TABLE forge_write_intents")
            connection.execute("ALTER TABLE forge_stages DROP COLUMN agent_revision")


def before_review(schema):
    """The rows of ``sqlite_master`` as they were before migration 18
    (ADR-0022, slice 4): without the table of reviews, without the ledger's
    index by assignment, and with the ledger's table as it was before its one
    new column. A test that says "nothing existing changed" compares this.

    And before migration 19 (slice 5, section 20.9), which only adds: without
    the tables of linked GitHub repositories and of pushes. And before
    migration 20 (slice 6, section 21), which only adds too: without the
    tables of CI outcomes and of fix rounds.

    And before migration 21 (ADR-0024, slice 3, section 13.4), which adds one
    column and nothing else: with the table of usage lines as it was before
    a line could name its route.

    And before migration 22 (ADR-0024, slice 4, section 19), which only adds:
    without the assistant's tables and the table of the local-only mark.

    And before migration 24 (ADR-0024, slice 8, section 9.5), which adds two
    tables and one column: without the members list and the workspace's
    rules, and with the table of tasks as it was before a task said who
    queued it. Migration 25 adds the stage's agent revision.

    And before migration 27 (ADR-0031), which only adds: without the table
    of a task's recorded tool calls."""
    columns = {
        "forge_stages": " agent_revision TEXT NOT NULL DEFAULT '',",
        "usage_runs": " assignment_id TEXT NOT NULL DEFAULT '',",
        "usage_models": " route TEXT NOT NULL DEFAULT '',",
        "agent_tasks": " queued_by TEXT NOT NULL DEFAULT '',",
    }
    return [
        (kind, name, sql.replace(columns[name], "") if name in columns and sql else sql)
        for kind, name, sql in schema
        if "forge_write_intents" not in name
        and "agent_task_effects" not in name
        and "forge_reviews" not in name
        and name != "usage_runs_by_assignment"
        and "forge_remotes" not in name
        and "forge_checks" not in name
        and "forge_rounds" not in name
        and "forge_pushes" not in name
        and not name.startswith(("assistant_", "sqlite_autoindex_assistant_"))
        and "workspace_marks" not in name
        and "workspace_members" not in name
        and "workspace_rules" not in name
    ]
