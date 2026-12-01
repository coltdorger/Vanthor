"""The sandbox mark (ADR-0022, decision 5 as the founder decided it on
2026-12-01: "yes, sandbox repo only", and decisions 94 to 97): what the
store keeps of it, and the one function that reads it.

A hosted model provider may be sent what an agent reads of one repository
only: the one a person marked as the sandbox. These tests hold the stored
side of that. Nothing here runs a model, opens a socket or reads the time
of day: every store has its clock handed in.
"""

from __future__ import annotations

from datetime import datetime

import pytest

from tests.unit.test_forge_store import (
    ACTOR,
    CHECKOUT,
    CONFIG,
    OTHER,
    SCOPE,
    approve,
    clock,  # noqa: F401 - a fixture
    db,  # noqa: F401 - a fixture
    draft,
    raw,
    records,
    register,
    store,  # noqa: F401 - a fixture
    team,
)
from vanthor.core.errors import StorageError
from vanthor.memory import SQLiteSecurityStore
from vanthor.memory.audit import (
    FORGE_ASSIGNMENT_APPROVED,
    FORGE_REPO_REGISTERED,
    FORGE_REPO_REMOVED,
    FORGE_REPO_SANDBOX,
)
from vanthor.memory.forge import Approval, ForgeRepo, RepoConfig, hosted_allowed
from vanthor.memory.sqlite_forge import SQLiteForgeStore


def mark(store: SQLiteForgeStore, name: str = "sandbox", *, sandbox: bool = True, scope=SCOPE):  # noqa: F811
    return store.mark_sandbox(
        scope,
        name,
        sandbox=sandbox,
        actor=ACTOR,
        confirmation="interactive" if sandbox else "not_asked",
    )


def is_sandbox(store: SQLiteForgeStore, name: str = "sandbox", scope=SCOPE) -> bool:  # noqa: F811
    repo = store.get_repo(scope, name)
    assert repo is not None
    return repo.config.sandbox


# ================================================================ the default
def test_no_repository_is_the_sandbox_unless_a_person_marked_it(store):  # noqa: F811
    """Not by its name either: these tests call their repository
    "sandbox", like the rest of the suite, and that marks nothing."""
    assert RepoConfig().sandbox is False
    repo = register(store)
    assert repo.name == "sandbox" and repo.config.sandbox is False
    # A row stored before the mark existed has no such key, and reads as
    # not marked.
    assert RepoConfig.model_validate_json('{"writable": ["src/**"]}').sandbox is False
    old = {
        "base_commit": "a" * 40,
        "checkout": CHECKOUT,
        "repo_revision": "r1",
        "protected": [],
    }
    assert Approval.model_validate(old).sandbox is False


# ================================================================ marking
def test_marking_stores_the_mark_and_its_record_in_one_write(store, db):  # noqa: F811
    before = register(store)
    assert mark(store) is True
    after = store.get_repo(SCOPE, "sandbox")
    assert after is not None and after.config.sandbox is True
    # Nothing else of the registration changed. Not the revision either:
    # an assignment that is under way is not refused as
    # `registration_changed` because of the mark (decision 96).
    assert after.config == CONFIG.model_copy(update={"sandbox": True})
    assert (after.revision, after.path, after.status) == (before.revision, CHECKOUT, "registered")
    assert after.updated_at > before.updated_at and after.created_at == before.created_at
    assert records(db)[-1] == (
        FORGE_REPO_SANDBOX,
        {"repo": "sandbox", "sandbox": True, "confirmation": "interactive"},
    )
    # Marking again changes nothing and records nothing.
    assert mark(store) is False
    assert [kind for kind, _ in records(db)] == [FORGE_REPO_REGISTERED, FORGE_REPO_SANDBOX]
    # Clearing is a record too, and is also said once.
    assert mark(store, sandbox=False) is True and is_sandbox(store) is False
    assert mark(store, sandbox=False) is False
    assert records(db)[-1] == (
        FORGE_REPO_SANDBOX,
        {"repo": "sandbox", "sandbox": False, "confirmation": "not_asked"},
    )
    cleared = store.get_repo(SCOPE, "sandbox")
    assert cleared is not None and cleared.revision == before.revision
    assert cleared.config == CONFIG
    # Who did it is on the record, and the chain holds.
    found = SQLiteSecurityStore(db).list_records(SCOPE, limit=10, type_prefix="forge.repo.sandbox")
    assert {record.actor for record in found} == {ACTOR}
    assert SQLiteSecurityStore(db).verify(SCOPE).ok


def test_a_workspace_has_at_most_one_sandbox(store, db):  # noqa: F811
    register(store)
    register(store, "second", path="/srv/second")
    assert mark(store) is True
    with pytest.raises(StorageError, match="repository sandbox is the sandbox") as refused:
        mark(store, "second")
    # It names the way out, and moved nothing.
    assert "`vanthor forge repo sandbox sandbox --clear`" in refused.value.message
    assert is_sandbox(store) is True and is_sandbox(store, "second") is False
    # Cleared first, the other can be marked: two visible steps.
    assert mark(store, sandbox=False) is True and mark(store, "second") is True
    assert is_sandbox(store) is False and is_sandbox(store, "second") is True
    # Another workspace has its own.
    team(db, OTHER)
    register(store, scope=OTHER, path="/srv/other")
    assert mark(store, scope=OTHER) is True
    assert is_sandbox(store, scope=OTHER) is True and is_sandbox(store) is False
    # A row that can't be read is nobody's sandbox, and stands in no way.
    assert mark(store, "second", sandbox=False) is True
    raw(db, "UPDATE forge_repos SET config = 'not json' WHERE name = 'second'")
    assert mark(store) is True


def test_only_a_registered_repository_that_can_be_read_is_marked(store, db):  # noqa: F811
    with pytest.raises(StorageError, match="no repository ghost"):
        mark(store, "ghost")
    register(store)
    store.remove_repo(SCOPE, "sandbox", actor=ACTOR)
    for wanted in (True, False):
        with pytest.raises(StorageError, match="not registered"):
            mark(store, sandbox=wanted)
    register(store, "second", path="/srv/second")
    raw(db, "UPDATE forge_repos SET config = 'not json' WHERE name = 'second'")
    with pytest.raises(StorageError, match="not valid"):
        mark(store, "second")
    assert FORGE_REPO_SANDBOX not in [kind for kind, _ in records(db)]
    # A store that only looks can't mark.
    reader = SQLiteForgeStore(db, read_only=True)
    register(store, "third", path="/srv/third")
    with pytest.raises(StorageError):
        mark(reader, "third")
    assert is_sandbox(store, "third") is False


def test_a_registration_does_not_carry_the_mark(store, db):  # noqa: F811
    """Decision 95. A registration is consent to a directory and its
    patterns. The mark is consent about what the directory holds, with a
    question of its own. So no registration sets it, and a name that is
    registered again (perhaps for another directory) starts without it."""
    with pytest.raises(StorageError, match="does not mark a repository as the sandbox"):
        register(store, config=CONFIG.model_copy(update={"sandbox": True}))
    assert store.get_repo(SCOPE, "sandbox") is None and records(db) == []
    register(store)
    mark(store)
    store.remove_repo(SCOPE, "sandbox", actor=ACTOR)
    again = register(store, path="/srv/another-directory")
    assert again.status == "registered" and again.config.sandbox is False
    assert [kind for kind, _ in records(db)] == [
        FORGE_REPO_REGISTERED,
        FORGE_REPO_SANDBOX,
        FORGE_REPO_REMOVED,
        FORGE_REPO_REGISTERED,
    ]
    # And while it is removed, another repository can be the sandbox: the
    # removed row's stale document is in nobody's way.
    store.remove_repo(SCOPE, "sandbox", actor=ACTOR)
    register(store, "second", path="/srv/second")
    assert mark(store, "second") is True


# ================================================================ the approval
@pytest.mark.parametrize(
    ("marked", "shown", "stored"),
    [
        (True, True, True),
        # Marked between the sheet and the yes: the person was not shown it.
        (True, False, False),
        # Cleared between the sheet and the yes: the row does not have it.
        (False, True, False),
        (False, False, False),
    ],
)
def test_an_approval_stores_the_mark_only_as_shown_and_as_stored(
    store,  # noqa: F811
    db,  # noqa: F811
    marked,
    shown,
    stored,
):
    """The mark does not change the registration's revision, so the
    revision can't bind it. The approval is told what the person was
    shown, and keeps the mark only if the row has it under the write lock
    too: never more than was shown, never more than is stored."""
    register(store)
    if marked:
        mark(store)
    approved = approve(store, draft(store), sandbox_shown=shown)
    assert approved.approval is not None and approved.approval.sandbox is stored
    kind, data = records(db)[-1]
    assert kind == FORGE_ASSIGNMENT_APPROVED
    # Named in the record only where it is so.
    assert data.get("sandbox") == (True if stored else None)
    assert ("sandbox" in data) is stored


def test_an_approval_is_narrow_unless_it_is_told_the_mark_was_shown(store):  # noqa: F811
    register(store)
    mark(store)
    approved = approve(store, draft(store))
    assert approved.approval is not None and approved.approval.sandbox is False


# ================================================================ the one reader
def _pair(*, now: bool, approved: bool, status: str = "registered", revision: str = "r1"):
    repo = ForgeRepo(
        name="throwaway",
        scope=SCOPE,
        status=status,  # type: ignore[arg-type]
        path=CHECKOUT,
        config=RepoConfig(sandbox=now),
        revision="r1",
        created_at=datetime(2026, 12, 1, 9, 0),
        updated_at=datetime(2026, 12, 1, 9, 0),
    )
    approval = Approval(
        base_commit="a" * 40,
        checkout=CHECKOUT,
        repo_revision=revision,
        protected=(),
        sandbox=approved,
    )
    return repo, approval


def test_hosted_is_allowed_only_marked_now_approved_as_marked_and_of_this_registration():
    repo, approval = _pair(now=True, approved=True)
    assert hosted_allowed(repo, approval) is True
    # Before there is an approval (gate 1): the mark as it is.
    assert hosted_allowed(repo, None) is True
    # Cleared since: no, whatever the approval holds.
    repo, approval = _pair(now=False, approved=True)
    assert hosted_allowed(repo, approval) is False and hosted_allowed(repo, None) is False
    # Marked since the approval: an assignment under way is not widened.
    repo, approval = _pair(now=True, approved=False)
    assert hosted_allowed(repo, approval) is False
    # Another registration of the name.
    repo, approval = _pair(now=True, approved=True, revision="r0")
    assert hosted_allowed(repo, approval) is False
    # A removed repository.
    repo, approval = _pair(now=True, approved=True, status="removed")
    assert hosted_allowed(repo, approval) is False and hosted_allowed(repo, None) is False
    assert hosted_allowed(*_pair(now=False, approved=False)) is False
