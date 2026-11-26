"""Helpers for the Forge tests: a git checkout made of plain files, and
(slice 2) an approved assignment on one, with its file tools called the way
the runtime calls a tool: through a registry.

No test here runs git. Which commit a checkout is at is written in two or
three small text files, and these helpers write them the way git does.
"""

from __future__ import annotations

import asyncio
import json
import os
import tempfile
from datetime import UTC, datetime, timedelta
from pathlib import Path

from vanthor.forge.tools import file_tools
from vanthor.memory import Scope
from vanthor.memory.agents import AgentConfig
from vanthor.memory.forge import (
    Assignment,
    AssignmentConfig,
    RepoConfig,
    Roles,
    requirement_hash,
)
from vanthor.memory.sqlite_agents import SQLiteAgentStore
from vanthor.memory.sqlite_forge import SQLiteForgeStore
from vanthor.tools import ToolContext, ToolRegistry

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
) -> tuple[SQLiteForgeStore, Assignment]:
    """A store, and one assignment a person approved on ``checkout``."""
    agents = SQLiteAgentStore(db, clock=lambda: FORGE_START)
    for agent in _TEAM:
        if agents.get_agent(scope, agent) is None:
            agents.create_agent(
                scope, agent, AgentConfig(), actor=FORGE_ACTOR, confirmation="preapproved"
            )
    store = SQLiteForgeStore(db, clock=Ticking(), digest_key=FORGE_KEY)
    repo = store.register_repo(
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
        config=AssignmentConfig(),
        actor=FORGE_ACTOR,
    )
    revisions = {}
    for agent in _TEAM:
        found = agents.get_agent(scope, agent)
        assert found is not None
        revisions[agent] = found.revision
    done = store.approve(
        scope,
        draft.id,
        expected_hash=requirement_hash(draft.requirement),
        expected_repo_revision=repo.revision,
        expected_agent_revisions=revisions,
        base_commit=COMMIT,
        base_branch="main",
        actor=FORGE_ACTOR,
        confirmation="interactive",
    )
    return store, done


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
        task_id: str = "task-1",
        scope: Scope | None = None,
    ) -> None:
        self.registry = ToolRegistry(
            file_tools(
                store,
                assignment,
                data_directory=store.path.parent,
                task_id=task_id,
                write=write,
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
