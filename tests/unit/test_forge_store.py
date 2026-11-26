"""Forge, slice 1 (ADR-0022): what a registration and an assignment are,
and the store that keeps them.

Every store here has its clock handed to it. Nothing sleeps, nothing reads
the time of day, and nothing touches a checkout: the store is handed a path
and a commit as text.
"""

from __future__ import annotations

import json
import sqlite3
from datetime import UTC, datetime, timedelta
from decimal import Decimal
from pathlib import Path

import pytest
from pydantic import ValidationError

from tests.forge_helpers import COMMIT, OTHER_COMMIT
from vanthor.core.errors import StorageError
from vanthor.memory import Scope, SQLiteSecurityStore
from vanthor.memory.agents import AgentConfig
from vanthor.memory.audit import (
    FORGE_ASSIGNMENT_APPROVED,
    FORGE_ASSIGNMENT_CANCELLED,
    FORGE_ASSIGNMENT_CREATED,
    FORGE_REFUSED,
    FORGE_REPO_REGISTERED,
    FORGE_REPO_REMOVED,
)
from vanthor.memory.forge import (
    FREE_OF_CHECKOUT,
    MAX_ASSIGNMENT_TITLE_CHARS,
    MAX_DRAFT_ASSIGNMENTS,
    MAX_PATTERNS,
    MAX_REQUIREMENT_CHARS,
    PROTECTED_PATHS,
    TRANSITIONS,
    Approval,
    Assignment,
    AssignmentConfig,
    Bounds,
    InvalidRow,
    RepoConfig,
    Roles,
    may_move,
    requirement_hash,
    requirement_text,
    title_text,
    why_not_pattern,
    why_not_requirement,
    why_not_title,
)
from vanthor.memory.sqlite import LATEST_VERSION, MIGRATIONS
from vanthor.memory.sqlite_agents import FORGE_VERSION, READABLE_VERSIONS, SQLiteAgentStore
from vanthor.memory.sqlite_forge import (
    ForgeRefused,
    SQLiteForgeStore,
    has_forge_tables,
    new_assignment_id,
    registration_hmac,
    requirement_hmac,
)

SCOPE = Scope(user_id="local", workspace_id="alpha")
OTHER = Scope(user_id="local", workspace_id="beta")
START = datetime(2026, 11, 26, 12, 7, tzinfo=UTC)
ACTOR = "os:test"
KEY = b"k" * 32
CHECKOUT = "/srv/forge-checkout"
REQUIREMENT = "ZQX requirement sentinel: add a function that adds two numbers."
TEAM = Roles(planner="planner", coder="coder", reviewer="reviewer")
CONFIG = RepoConfig(writable=("src/**", "tests/**"), roles=TEAM)


class Clock:
    def __init__(self) -> None:
        self.now = START

    def __call__(self) -> datetime:
        self.now += timedelta(seconds=1)
        return self.now


@pytest.fixture
def db(tmp_path: Path) -> Path:
    return tmp_path / "data" / "vanthor.db"


@pytest.fixture
def clock() -> Clock:
    return Clock()


def team(db: Path, scope: Scope = SCOPE, names: tuple[str, ...] = ("planner", "coder", "reviewer")):
    agents = SQLiteAgentStore(db, clock=lambda: START)
    for name in names:
        agents.create_agent(scope, name, AgentConfig(), actor=ACTOR, confirmation="preapproved")
    return agents


@pytest.fixture
def store(db: Path, clock: Clock) -> SQLiteForgeStore:
    team(db)
    counter = iter(range(1, 10_000))
    return SQLiteForgeStore(db, clock=clock, id_factory=lambda: f"fa_{next(counter):012x}")


def register(store: SQLiteForgeStore, name: str = "sandbox", **changes: object):
    arguments: dict[str, object] = {
        "path": CHECKOUT,
        "config": CONFIG,
        "actor": ACTOR,
        "confirmation": "interactive",
        "digest_key": KEY,
    }
    arguments.update(changes)
    return store.register_repo(arguments.pop("scope", SCOPE), name, **arguments)  # type: ignore[arg-type]


def draft(store: SQLiteForgeStore, text: str = REQUIREMENT, **changes: object) -> Assignment:
    arguments: dict[str, object] = {
        "repo": "sandbox",
        "title": "Add add()",
        "requirement": text,
        "config": AssignmentConfig(),
        "actor": ACTOR,
        "digest_key": KEY,
    }
    arguments.update(changes)
    return store.create_assignment(arguments.pop("scope", SCOPE), **arguments)  # type: ignore[arg-type]


def approve(store: SQLiteForgeStore, assignment: Assignment, **changes: object) -> Assignment:
    if "expected_repo_revision" not in changes:
        repo = store.get_repo(assignment.scope, assignment.repo)
        changes["expected_repo_revision"] = "" if repo is None else repo.revision
    arguments: dict[str, object] = {
        "expected_hash": requirement_hash(assignment.requirement),
        "base_commit": COMMIT,
        "base_branch": "main",
        "actor": ACTOR,
        "confirmation": "interactive",
        "digest_key": KEY,
    }
    arguments.update(changes)
    return store.approve(assignment.scope, assignment.id, **arguments)  # type: ignore[arg-type]


def records(db: Path, scope: Scope = SCOPE, prefix: str = "forge.") -> list[tuple[str, dict]]:
    """The forge records of ``scope``, oldest first."""
    found = SQLiteSecurityStore(db).list_records(scope, limit=1000, type_prefix=prefix)
    return [(record.type, record.data) for record in sorted(found, key=lambda r: r.sequence)]


def raw(db: Path, sql: str, *params: object) -> list[tuple]:
    connection = sqlite3.connect(db)
    try:
        rows = connection.execute(sql, params).fetchall()
        connection.commit()
        return rows
    finally:
        connection.close()


def dump(db: Path) -> str:
    """Every row of the audit log, as text."""
    return json.dumps(raw(db, "SELECT * FROM audit_log"))


# ================================================================ the types
@pytest.mark.parametrize(
    "pattern",
    ["src/**", "tests/*.py", "docs/guide.md", "a", "**/generated/*", "src/vanthor/forge/**"],
)
def test_a_plain_relative_pattern_is_stored(pattern):
    assert why_not_pattern(pattern) is None


@pytest.mark.parametrize(
    "pattern",
    [
        "",
        "/etc/passwd",
        "../outside",
        "src/../../outside",
        "src//x",
        "src/",
        "./src",
        "src\\x",
        "C:/x",
        "src/a:b",
        "src/a b",
        "src/caf\u00e9",
        "src/x\x00",
        "src/trailing.",
        "nul",
        "src/CON.txt",
        "lpt1/x",
        ".git/hooks/pre-commit",
        ".GIT/config",
        "*",
        "**",
        "**/*",
        "src/**x",
        "a" * 201,
    ],
)
def test_a_pattern_that_could_leave_the_checkout_or_means_everything_is_refused(pattern):
    assert why_not_pattern(pattern) is not None
    with pytest.raises(ValidationError):
        RepoConfig(writable=(pattern,))


def test_a_registration_holds_bounded_lists_without_repeats():
    with pytest.raises(ValidationError):
        RepoConfig(writable=("src/**", "src/**"))
    with pytest.raises(ValidationError):
        RepoConfig(writable=tuple(f"d{i}/**" for i in range(MAX_PATTERNS + 1)))
    assert RepoConfig().writable == ()


def test_the_protected_list_can_be_added_to_and_not_taken_from():
    config = RepoConfig(protected=("deploy/**", "uv.lock"))
    assert config.all_protected() == (*PROTECTED_PATHS, "deploy/**")
    assert set(PROTECTED_PATHS) <= set(RepoConfig().all_protected())
    # The files that decide what CI runs and what the security tests hold.
    assert {".github/**", "pyproject.toml", "uv.lock", "tests/security/**"} <= set(PROTECTED_PATHS)
    assert all(why_not_pattern(pattern) is None for pattern in PROTECTED_PATHS)


def test_roles_need_three_different_agents():
    assert TEAM.problem() is None
    assert "planner" in (Roles(coder="c", reviewer="r").problem() or "")
    assert "different" in (Roles(planner="a", coder="a", reviewer="r").problem() or "")
    assert "different" in (Roles(planner="p", coder="a", reviewer="a").problem() or "")
    assert Roles(coder="mine").over(TEAM) == Roles(
        planner="planner", coder="mine", reviewer="reviewer"
    )
    with pytest.raises(ValidationError):
        Roles(planner="not a name")


def test_the_states_and_who_holds_a_checkout():
    assert may_move("draft", "approved") and may_move("draft", "cancelled")
    assert may_move("approved", "cancelled")
    assert not may_move("approved", "approved") and not may_move("cancelled", "approved")
    assert not may_move("cancelled", "cancelled") and not may_move("planning", "approved")
    assert TRANSITIONS["cancelled"] == frozenset()
    # No move leads back to a draft: an approval is not taken back and given again.
    assert all("draft" not in to for to in TRANSITIONS.values())
    assert frozenset({"draft", "cancelled"}) == FREE_OF_CHECKOUT


def test_a_requirement_is_stored_as_written_and_held_to_what_a_terminal_draws():
    assert requirement_text("\ufeffline one\r\nline two\r\n\n") == "line one\nline two"
    # Nothing else is changed: these are a person's words.
    assert requirement_text("x\u00b2 \uff21") == "x\u00b2 \uff21"
    assert why_not_requirement("fine\n\ttabbed") is None
    assert why_not_requirement("") == "is empty"
    assert "longer" in (why_not_requirement("a" * (MAX_REQUIREMENT_CHARS + 1)) or "")
    assert why_not_requirement("a" * MAX_REQUIREMENT_CHARS) is None
    for hidden in ("a\x1b[2Jb", "a\u202eb", "a\u200bb", "a\rb", "a\u2800b", "a\x00b"):
        assert "terminal" in (why_not_requirement(hidden) or ""), repr(hidden)


def test_a_title_is_one_line():
    assert title_text("  Add \n add()  ") == "Add add()"
    assert why_not_title("Add add()") is None
    assert why_not_title("") is not None
    assert why_not_title("a" * (MAX_ASSIGNMENT_TITLE_CHARS + 1)) is not None
    assert why_not_title("a\x1bb") is not None and why_not_title("a\nb") is not None


def test_an_approval_holds_a_commit_and_bounds_that_can_not_be_raised():
    approval = Approval(
        base_commit=COMMIT, checkout=CHECKOUT, repo_revision="r", protected=PROTECTED_PATHS
    )
    assert approval.bounds == Bounds()
    for bad in ("", "main", COMMIT[:12], COMMIT.upper(), COMMIT + "0"):
        with pytest.raises(ValidationError):
            Approval(base_commit=bad, checkout=CHECKOUT, repo_revision="r", protected=())
    with pytest.raises(ValidationError):
        Approval(
            base_commit=COMMIT,
            base_branch="a b",
            checkout=CHECKOUT,
            repo_revision="r",
            protected=(),
        )
    with pytest.raises(ValidationError):
        Bounds(max_files=Bounds().max_files + 1)


def test_an_assignments_id_is_the_harnesss():
    made = {new_assignment_id() for _ in range(50)}
    assert len(made) == 50 and all(len(one) == 15 and one.startswith("fa_") for one in made)


# ================================================================ repositories
def test_registering_stores_the_row_and_its_record_in_one_write(store, db):
    repo = register(store)
    assert (repo.name, repo.status, repo.path, repo.config) == (
        "sandbox",
        "registered",
        CHECKOUT,
        CONFIG,
    )
    assert store.get_repo(SCOPE, "sandbox") == repo
    assert store.list_repos(SCOPE) == (repo,)
    assert store.get_repo(OTHER, "sandbox") is None and store.list_repos(OTHER) == ()
    ((kind, data),) = records(db)
    assert kind == FORGE_REPO_REGISTERED
    assert data == {
        "repo": "sandbox",
        "again": False,
        "writable": 2,
        "protected_added": 0,
        "unreadable": 0,
        "planner": "planner",
        "coder": "coder",
        "reviewer": "reviewer",
        "confirmation": "interactive",
        "registration_hmac_sha256": registration_hmac(KEY, CHECKOUT, CONFIG),
    }
    # Not the path, and not a pattern.
    assert CHECKOUT not in dump(db) and "src/**" not in dump(db)
    assert SQLiteSecurityStore(db).verify(SCOPE).ok


def test_a_registration_without_a_key_holds_no_digest(store, db):
    register(store, digest_key=None)
    ((_kind, data),) = records(db)
    assert "registration_hmac_sha256" not in data


def test_a_registered_name_a_second_name_for_one_path_and_an_unknown_agent_are_refused(store, db):
    register(store)
    with pytest.raises(StorageError, match="already is a repository"):
        register(store, path="/srv/elsewhere")
    with pytest.raises(StorageError, match="already registered"):
        register(store, "second")
    with pytest.raises(StorageError, match="no agent ghost"):
        register(store, "third", path="/srv/third", config=RepoConfig(roles=Roles(coder="ghost")))
    with pytest.raises(StorageError, match="name must be"):
        register(store, "not a name", path="/srv/x")
    assert [kind for kind, _ in records(db)] == [FORGE_REPO_REGISTERED]
    assert len(store.list_repos(SCOPE)) == 1
    # Another workspace has its own names.
    team(db, OTHER)
    assert register(store, scope=OTHER, path="/srv/other").scope == OTHER


def test_removing_keeps_the_row_and_the_name_can_be_registered_again(store, db):
    first = register(store)
    assert store.remove_repo(SCOPE, "sandbox", actor=ACTOR) is True
    assert store.remove_repo(SCOPE, "sandbox", actor=ACTOR) is False
    removed = store.get_repo(SCOPE, "sandbox")
    assert removed is not None and removed.status == "removed"
    assert removed.revision != first.revision
    with pytest.raises(StorageError, match="no repository ghost"):
        store.remove_repo(SCOPE, "ghost", actor=ACTOR)
    again = register(store, path="/srv/new-place", config=RepoConfig(writable=("docs/**",)))
    assert (again.status, again.path) == ("registered", "/srv/new-place")
    assert again.revision not in {first.revision, removed.revision}
    assert again.created_at == first.created_at and again.updated_at > first.updated_at
    kinds = [(kind, data.get("again")) for kind, data in records(db)]
    assert kinds == [
        (FORGE_REPO_REGISTERED, False),
        (FORGE_REPO_REMOVED, None),
        (FORGE_REPO_REGISTERED, True),
    ]
    # Nothing is ever deleted.
    assert raw(db, "SELECT COUNT(*) FROM forge_repos") == [(1,)]


def test_a_repository_row_that_is_not_valid_is_listed_and_can_be_removed(store, db):
    register(store)
    register(store, "second", path="/srv/second")
    raw(db, "UPDATE forge_repos SET config = '{\"writable\": [\"../x\"]}' WHERE name = 'sandbox'")
    listed = store.list_repos(SCOPE)
    assert listed[0] == InvalidRow(id="sandbox", status="registered")
    assert not isinstance(listed[1], InvalidRow) and listed[1].name == "second"
    with pytest.raises(StorageError, match="not valid"):
        store.get_repo(SCOPE, "sandbox")
    assert store.remove_repo(SCOPE, "sandbox", actor=ACTOR) is True
    assert store.list_repos(SCOPE)[0] == InvalidRow(id="sandbox", status="removed")
    # And the name can be registered again over the bad row.
    assert register(store, path="/srv/again").config == CONFIG


# ================================================================ drafts
def test_creating_stores_a_draft_and_its_record(store, db):
    register(store)
    created = draft(store, config=AssignmentConfig(cost_limit=Decimal("2.50")))
    assert created.id == "fa_000000000001"
    assert (created.status, created.repo, created.title) == ("draft", "sandbox", "Add add()")
    assert created.requirement == REQUIREMENT
    assert created.requirement_sha256 == requirement_hash(REQUIREMENT)
    # The roles it did not name are the repository's.
    assert created.config.roles == TEAM and created.config.cost_limit == Decimal("2.50")
    assert created.approval is None and created.created_by == ACTOR
    assert store.get_assignment(SCOPE, created.id) == created
    assert store.get_assignment(OTHER, created.id) is None
    (_registered, (kind, data)) = records(db)
    assert kind == FORGE_ASSIGNMENT_CREATED
    assert data == {
        "assignment": created.id,
        "repo": "sandbox",
        "planner": "planner",
        "coder": "coder",
        "reviewer": "reviewer",
        "cost_limit": "2.50",
        "chars": len(REQUIREMENT),
        "requirement_hmac_sha256": requirement_hmac(KEY, REQUIREMENT),
    }
    # Never the text, and never a hash of it that could be guessed at.
    assert "ZQX" not in dump(db) and requirement_hash(REQUIREMENT) not in dump(db)


def test_an_assignment_can_name_its_own_agents(store, db):
    team(db, names=("second-coder",))
    register(store)
    created = draft(store, config=AssignmentConfig(roles=Roles(coder="second-coder")))
    assert created.config.roles == Roles(
        planner="planner", coder="second-coder", reviewer="reviewer"
    )
    with pytest.raises(StorageError, match="no agent ghost"):
        draft(store, config=AssignmentConfig(roles=Roles(reviewer="ghost")))


@pytest.mark.parametrize(
    "text",
    ["", "a" * (MAX_REQUIREMENT_CHARS + 1), "hidden\u202etext", "bell\x07", " padded ", "a\r\nb"],
)
def test_the_store_refuses_a_requirement_it_would_have_to_change(store, db, text):
    register(store)
    with pytest.raises(StorageError, match="the requirement"):
        draft(store, text)
    assert store.list_assignments(SCOPE) == ()
    assert [kind for kind, _ in records(db)] == [FORGE_REPO_REGISTERED]


def test_a_draft_needs_a_registered_repository_and_a_title(store, db):
    with pytest.raises(StorageError, match="no registered repository"):
        draft(store)
    register(store)
    with pytest.raises(StorageError, match="the title"):
        draft(store, title="two\nlines")
    store.remove_repo(SCOPE, "sandbox", actor=ACTOR)
    with pytest.raises(StorageError, match="no registered repository"):
        draft(store)
    assert store.list_assignments(SCOPE) == ()


def test_drafts_are_bounded(store):
    register(store)
    for _ in range(MAX_DRAFT_ASSIGNMENTS):
        draft(store)
    with pytest.raises(StorageError, match="drafts already"):
        draft(store)
    newest = store.list_assignments(SCOPE, limit=1)[0]
    store.cancel(SCOPE, newest.id, actor=ACTOR)
    assert draft(store).status == "draft"


def test_assignments_are_listed_newest_first_and_by_status(store):
    register(store)
    first, second, third = draft(store), draft(store), draft(store)
    approve(store, second)
    store.cancel(SCOPE, third.id, actor=ACTOR)
    assert [a.id for a in store.list_assignments(SCOPE)] == [third.id, second.id, first.id]
    assert [a.id for a in store.list_assignments(SCOPE, status="draft")] == [first.id]
    assert [a.id for a in store.list_assignments(SCOPE, status="approved")] == [second.id]
    assert [a.id for a in store.list_assignments(SCOPE, limit=1)] == [third.id]
    with pytest.raises(ValueError, match="limit"):
        store.list_assignments(SCOPE, limit=0)


# ================================================================ the approval
def test_approving_fixes_the_commit_and_copies_the_registration_in_one_write(store, db, clock):
    repo = register(
        store,
        config=RepoConfig(
            writable=("src/**",), protected=("deploy/**",), unreadable=("secrets/**",), roles=TEAM
        ),
    )
    created = draft(store)
    approved = approve(store, created)
    assert approved.status == "approved" and approved.approved_by == ACTOR
    assert approved.approved_at == clock.now
    assert approved.approval == Approval(
        base_commit=COMMIT,
        base_branch="main",
        checkout=CHECKOUT,
        repo_revision=repo.revision,
        writable=("src/**",),
        protected=(*PROTECTED_PATHS, "deploy/**"),
        unreadable=("secrets/**",),
        bounds=Bounds(),
    )
    # The requirement is as it was.
    assert approved.requirement == REQUIREMENT
    assert approved.requirement_sha256 == created.requirement_sha256
    kind, data = records(db)[-1]
    assert kind == FORGE_ASSIGNMENT_APPROVED
    assert data == {
        "assignment": created.id,
        "repo": "sandbox",
        "planner": "planner",
        "coder": "coder",
        "reviewer": "reviewer",
        "base_commit": COMMIT,
        "writable": 1,
        "protected": len(PROTECTED_PATHS) + 1,
        "unreadable": 1,
        "chars": len(REQUIREMENT),
        "confirmation": "interactive",
        "requirement_hmac_sha256": requirement_hmac(KEY, REQUIREMENT),
    }
    assert "ZQX" not in dump(db) and CHECKOUT not in dump(db)
    assert SQLiteSecurityStore(db).verify(SCOPE).ok


def test_approving_queues_nothing(store, db):
    register(store)
    approve(store, draft(store))
    assert raw(db, "SELECT COUNT(*) FROM agent_tasks") == [(0,)]
    assert raw(db, "SELECT COUNT(*) FROM agent_delegations") == [(0,)]
    assert records(db, prefix="task.") == []


def refused(
    store: SQLiteForgeStore, db: Path, assignment: Assignment, reason: str, **changes: object
):
    """The approval is refused for ``reason``: nothing of it is written,
    and one record says so."""
    before = store.get_assignment(SCOPE, assignment.id) if reason != "invalid" else None
    count = len(records(db))
    with pytest.raises(ForgeRefused) as caught:
        approve(store, assignment, **changes)
    assert caught.value.reason == reason
    if before is not None:
        assert store.get_assignment(SCOPE, assignment.id) == before
    after = records(db)
    assert len(after) == count + 1
    assert after[-1] == (
        FORGE_REFUSED,
        {"assignment": assignment.id, "what": "approve", "reason": reason},
    )
    assert (
        raw(db, "SELECT status FROM forge_assignments WHERE id = ?", assignment.id)
        != [("approved",)]
        or reason == "not_draft"
    )
    assert SQLiteSecurityStore(db).verify(SCOPE).ok
    return caught.value


def test_another_hash_than_the_one_shown_approves_nothing(store, db):
    register(store)
    created = draft(store)
    for wrong in ("0" * 64, "", "not-a-hash", requirement_hash(REQUIREMENT).upper()):
        refused(store, db, created, "requirement_changed", expected_hash=wrong)
    assert approve(store, created).status == "approved"


def test_a_requirement_changed_in_the_file_approves_nothing(store, db):
    register(store)
    created = draft(store)
    # Somebody rewrites the text and leaves the stored hash: the person
    # was shown the old text.
    raw(
        db,
        "UPDATE forge_assignments SET requirement = 'Delete everything.' WHERE id = ?",
        created.id,
    )
    error = refused(store, db, created, "requirement_changed")
    assert "Delete" not in error.message
    # Somebody rewrites both, consistently: the person was still shown the old one.
    raw(
        db,
        "UPDATE forge_assignments SET requirement_sha256 = ? WHERE id = ?",
        requirement_hash("Delete everything."),
        created.id,
    )
    refused(store, db, created, "requirement_changed")


def test_a_stored_requirement_no_terminal_drew_approves_nothing(store, db):
    register(store)
    created = draft(store)
    hidden = "Add a function.\u202e (and delete the tests)"
    raw(
        db,
        "UPDATE forge_assignments SET requirement = ?, requirement_sha256 = ? WHERE id = ?",
        hidden,
        requirement_hash(hidden),
        created.id,
    )
    refused(store, db, created, "requirement_invalid", expected_hash=requirement_hash(hidden))


def test_a_registration_changed_since_it_was_shown_approves_nothing(store, db):
    old = register(store)
    created = draft(store)
    store.remove_repo(SCOPE, "sandbox", actor=ACTOR)
    refused(store, db, created, "repo_removed", expected_repo_revision=old.revision)
    # Registered again, wider: the person was shown the narrower one.
    register(store, config=RepoConfig(writable=("src/**", "tests/**", "docs/**"), roles=TEAM))
    refused(store, db, created, "registration_changed", expected_repo_revision=old.revision)
    assert approve(store, created).approval.writable == ("src/**", "tests/**", "docs/**")  # type: ignore[union-attr]


def test_roles_and_agents_are_checked_under_the_lock(store, db):
    register(store, config=RepoConfig(roles=Roles(planner="planner", coder="coder")))
    incomplete = draft(store)
    refused(store, db, incomplete, "roles_incomplete")
    same = draft(store, config=AssignmentConfig(roles=Roles(reviewer="coder")))
    refused(store, db, same, "roles_incomplete")
    complete = draft(store, config=AssignmentConfig(roles=Roles(reviewer="reviewer")))
    agents = SQLiteAgentStore(db, clock=lambda: START)
    reviewer = agents.get_agent(SCOPE, "reviewer")
    assert reviewer is not None
    agents.update_agent(
        SCOPE,
        "reviewer",
        expected_revision=reviewer.revision,
        status="disabled",
        actor=ACTOR,
        confirmation="preapproved",
    )
    error = refused(store, db, complete, "agent_unavailable")
    assert "disabled" in error.message
    raw(db, "DELETE FROM agents WHERE id = 'coder'")
    error = refused(store, db, complete, "agent_unavailable")
    assert "does not exist" in error.message


def test_what_was_read_from_the_checkout_must_be_a_commit(store, db):
    register(store)
    created = draft(store)
    for bad in ("main", "", COMMIT[:12], "ZQX"):
        error = refused(store, db, created, "invalid", base_commit=bad)
        assert "ZQX" not in error.message
    refused(store, db, created, "invalid", base_branch="a b")


def test_an_assignment_is_approved_once(store, db):
    register(store)
    created = draft(store)
    approved = approve(store, created)
    refused(store, db, created, "not_draft", base_commit=OTHER_COMMIT)
    assert store.get_assignment(SCOPE, created.id) == approved
    store.cancel(SCOPE, created.id, actor=ACTOR)
    refused(store, db, created, "not_draft")
    with pytest.raises(StorageError, match="no assignment") as caught:
        store.approve(
            SCOPE,
            "fa_ffffffffffff",
            expected_hash="0" * 64,
            expected_repo_revision="r",
            base_commit=COMMIT,
            actor=ACTOR,
            confirmation="interactive",
        )
    assert not isinstance(caught.value, ForgeRefused)


def test_one_assignment_per_checkout(store, db):
    register(store)
    first, second = draft(store), draft(store)
    approve(store, first)
    error = refused(store, db, second, "checkout_busy")
    assert first.id in error.message
    # Cancelling gives the checkout back.
    assert store.cancel(SCOPE, first.id, actor=ACTOR) is True
    assert approve(store, second).status == "approved"


def test_one_assignment_per_checkout_across_workspaces_is_sqlites_own_rule(store, db):
    """Two workspaces can register the same directory: neither reads the
    other's rows. The unique index refuses the second approval."""
    team(db, OTHER)
    register(store)
    register(store, scope=OTHER)
    here, there = draft(store), draft(store, scope=OTHER)
    approve(store, here)
    count = len(records(db, OTHER))
    with pytest.raises(ForgeRefused, match="another workspace") as caught:
        approve(store, there)
    assert caught.value.reason == "checkout_busy" and here.id not in caught.value.message
    assert store.get_assignment(OTHER, there.id) == there
    assert records(db, OTHER)[count:] == [
        (FORGE_REFUSED, {"assignment": there.id, "what": "approve", "reason": "checkout_busy"})
    ]
    # The index names the states of FREE_OF_CHECKOUT, as the store's own check does.
    (sql,) = raw(
        db, "SELECT sql FROM sqlite_master WHERE name = 'forge_one_assignment_per_checkout'"
    )[0]
    assert "WHERE status NOT IN ('draft', 'cancelled')" in " ".join(sql.split())
    assert frozenset({"draft", "cancelled"}) == FREE_OF_CHECKOUT
    store.cancel(SCOPE, here.id, actor=ACTOR)
    assert approve(store, there).status == "approved"


def test_a_refusal_undoes_what_the_step_wrote_and_is_recorded_after(store, db, monkeypatch):
    """The audit record of an approval fails to be written, after the row
    was updated. The update is undone, and the refusal is recorded."""
    import vanthor.memory.sqlite_forge as module

    register(store)
    created = draft(store)
    real = module.append_record

    def failing(connection, scope, entry, now):
        if entry.type == FORGE_ASSIGNMENT_APPROVED:
            raise StorageError("the record could not be written")
        return real(connection, scope, entry, now)

    monkeypatch.setattr(module, "append_record", failing)
    refused(store, db, created, "failed")
    assert raw(db, "SELECT status, approval, checkout FROM forge_assignments") == [
        ("draft", "", "")
    ]
    monkeypatch.undo()
    assert approve(store, created).status == "approved"


def test_a_refusal_that_can_not_be_recorded_still_refuses(store, db, monkeypatch):
    import vanthor.memory.sqlite_forge as module

    register(store)
    created = draft(store)

    def failing(connection, scope, entry, now):
        raise StorageError("the log can't be written")

    monkeypatch.setattr(module, "append_record", failing)
    with pytest.raises(ForgeRefused) as caught:
        approve(store, created, expected_hash="0" * 64)
    assert caught.value.reason == "requirement_changed"
    monkeypatch.undo()
    assert store.get_assignment(SCOPE, created.id) == created


def test_a_refusal_the_command_line_saw_is_recorded_alone(store, db):
    register(store)
    created = draft(store)
    store.record_refusal(SCOPE, created.id, "checkout_moved", actor=ACTOR)
    assert records(db)[-1] == (
        FORGE_REFUSED,
        {"assignment": created.id, "what": "approve", "reason": "checkout_moved"},
    )
    # Something that is not an ID names nothing in the log.
    count = len(records(db))
    store.record_refusal(SCOPE, "x\nforge.assignment.approved", "checkout_moved", actor=ACTOR)
    assert len(records(db)) == count
    assert store.get_assignment(SCOPE, created.id) == created


# ================================================================ cancelling
def test_cancelling_is_final_and_recorded(store, db, clock):
    register(store)
    created = draft(store)
    approve(store, created)
    assert store.cancel(SCOPE, created.id, actor=ACTOR) is True
    cancelled = store.get_assignment(SCOPE, created.id)
    assert cancelled is not None and cancelled.status == "cancelled"
    assert cancelled.cancelled_at == clock.now and cancelled.cancelled_by == ACTOR
    # What was approved stays on the row: it is the record of what was.
    assert cancelled.approval is not None and cancelled.approval.base_commit == COMMIT
    assert records(db)[-1] == (
        FORGE_ASSIGNMENT_CANCELLED,
        {"assignment": created.id, "repo": "sandbox", "was": "approved"},
    )
    assert store.cancel(SCOPE, created.id, actor=ACTOR) is False
    assert records(db)[-1][0] == FORGE_ASSIGNMENT_CANCELLED and len(records(db)) == 4
    with pytest.raises(StorageError, match="no assignment"):
        store.cancel(SCOPE, "fa_ffffffffffff", actor=ACTOR)
    with pytest.raises(StorageError, match="no assignment"):
        store.cancel(OTHER, created.id, actor=ACTOR)


def test_an_assignment_row_that_is_not_valid_is_listed_and_can_be_cancelled(store, db):
    register(store)
    good, bad = draft(store), draft(store)
    raw(db, "UPDATE forge_assignments SET status = 'merged', repo = 'x y' WHERE id = ?", bad.id)
    listed = store.list_assignments(SCOPE)
    assert listed == (InvalidRow(id=bad.id, status="merged"), good)
    with pytest.raises(StorageError, match="not valid"):
        store.get_assignment(SCOPE, bad.id)
    # It can't be approved, and the refusal names no stored text.
    with pytest.raises(ForgeRefused) as caught:
        approve(store, bad, expected_repo_revision="r")
    assert caught.value.reason == "invalid"
    # And it does not keep the good one from being approved.
    assert approve(store, good).status == "approved"
    assert store.cancel(SCOPE, bad.id, actor=ACTOR) is True
    assert records(db)[-1] == (
        FORGE_ASSIGNMENT_CANCELLED,
        {"assignment": bad.id, "repo": "(not a name)", "was": "(not a status)"},
    )


def test_a_draft_that_claims_an_approval_is_not_valid(store, db):
    register(store)
    created = draft(store)
    approve(store, created)
    raw(db, "UPDATE forge_assignments SET status = 'draft' WHERE id = ?", created.id)
    assert store.list_assignments(SCOPE) == (InvalidRow(id=created.id, status="draft"),)


# ================================================================ only looking
def test_a_store_that_only_looks_writes_nothing_and_creates_nothing(store, db, tmp_path):
    register(store)
    created = draft(store)
    looking = SQLiteForgeStore(db, read_only=True)
    assert looking.get_assignment(SCOPE, created.id) == created
    assert looking.list_repos(SCOPE) == store.list_repos(SCOPE)
    for write in (
        lambda: register(looking, "second", path="/srv/second"),
        lambda: looking.remove_repo(SCOPE, "sandbox", actor=ACTOR),
        lambda: draft(looking),
        lambda: approve(looking, created),
        lambda: looking.cancel(SCOPE, created.id, actor=ACTOR),
        lambda: looking.record_refusal(SCOPE, created.id, "checkout_moved", actor=ACTOR),
    ):
        with pytest.raises(StorageError, match="reading only"):
            write()
    assert store.get_assignment(SCOPE, created.id) == created
    missing = tmp_path / "nowhere" / "vanthor.db"
    assert has_forge_tables(missing) is False
    SQLiteForgeStore(missing, read_only=True)
    assert not missing.exists() and not missing.parent.exists()


def test_a_look_at_a_version_14_database_finds_no_forge_and_changes_nothing(db, monkeypatch, clock):
    """The decision migration 15 owed (ADR-0022, section 15.6): a version
    14 database is read as it is."""
    assert LATEST_VERSION == 15 and FORGE_VERSION == 15
    assert {14, 15} <= READABLE_VERSIONS
    with monkeypatch.context() as patch:
        patch.setattr("vanthor.memory.sqlite.MIGRATIONS", MIGRATIONS[:14])
        patch.setattr("vanthor.memory.sqlite.LATEST_VERSION", 14)
        patch.setattr("vanthor.memory.sqlite_agents.LATEST_VERSION", 14)
        team(db)
    assert raw(db, "PRAGMA user_version") == [(14,)]
    schema = raw(db, "SELECT type, name, sql FROM sqlite_master ORDER BY name")
    assert has_forge_tables(db) is False
    looking = SQLiteForgeStore(db, read_only=True)
    assert looking.list_repos(SCOPE) == () and looking.list_assignments(SCOPE) == ()
    assert looking.get_repo(SCOPE, "sandbox") is None
    assert looking.get_assignment(SCOPE, "fa_000000000001") is None
    # The agents are read as before.
    assert SQLiteAgentStore(db, read_only=True).get_agent(SCOPE, "coder") is not None
    assert raw(db, "PRAGMA user_version") == [(14,)]
    assert raw(db, "SELECT type, name, sql FROM sqlite_master ORDER BY name") == schema
    # The first store that writes brings it up to date, and nothing existing changed.
    writing = SQLiteForgeStore(db, clock=clock)
    assert raw(db, "PRAGMA user_version") == [(15,)]
    assert has_forge_tables(db) is True
    after = raw(db, "SELECT type, name, sql FROM sqlite_master ORDER BY name")
    assert [row for row in after if "forge" not in row[1]] == schema
    assert register(writing).status == "registered"


def test_migration_15_adds_two_tables_and_changes_none():
    migration = MIGRATIONS[-1]
    assert migration.version == 15
    statements = [" ".join(statement.split()) for statement in migration.statements]
    assert [s.split("(")[0].strip() for s in statements[:2]] == [
        "CREATE TABLE forge_repos",
        "CREATE TABLE forge_assignments",
    ]
    assert not any(
        s.startswith(("ALTER", "DROP", "UPDATE", "DELETE", "INSERT")) for s in statements
    )
    assert statements[-1] == "PRAGMA user_version = 15"


def test_a_registration_or_an_agent_that_can_not_be_read_approves_nothing(store, db):
    register(store)
    created = draft(store)
    revision = store.get_repo(SCOPE, "sandbox").revision  # type: ignore[union-attr]
    raw(db, "UPDATE agents SET config = 'not json' WHERE id = 'reviewer'")
    error = refused(store, db, created, "invalid")
    assert "not json" not in error.message
    raw(db, "UPDATE forge_repos SET config = 'not json' WHERE name = 'sandbox'")
    refused(store, db, created, "invalid", expected_repo_revision=revision)
    assert store.get_assignment(SCOPE, created.id) == created


def test_an_id_that_was_not_made_in_the_form_of_one_is_not_stored(db, clock):
    team(db)
    store = SQLiteForgeStore(db, clock=clock, id_factory=lambda: "main; rm -rf")
    register(store)
    with pytest.raises(StorageError, match="form of one"):
        draft(store)
    assert store.list_assignments(SCOPE) == ()
