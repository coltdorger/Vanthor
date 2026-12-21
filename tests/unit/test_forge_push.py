"""The stored side of Forge's push (ADR-0022, slice 5, section 20): the
GitHub repository a person linked to a registration, the intent that is
recorded before anything is sent, and the outcome.

Nothing here talks to GitHub, real or fake: these are the store's writes
and what it refuses under its write lock. No test runs a model, opens a
socket or reads the time of day (every store has its clock handed in).
"""

from __future__ import annotations

import pytest
from pydantic import ValidationError

from tests.forge_helpers import (
    COMMIT,
    FORGE_ACTOR,
    FORGE_SCOPE,
    Ticking,
    approved_assignment,
    before_review,
    historical_stages,
)
from tests.unit.test_forge_review import (
    checkout,  # noqa: F401 - a fixture
    db,  # noqa: F401 - a fixture
    raw,
    records,
    reviewed,
    status,
)
from vanthor.core.errors import StorageError
from vanthor.memory import Scope, sqlite_forge
from vanthor.memory.audit import (
    FORGE_PR_OPENED,
    FORGE_PUSH_FAILED,
    FORGE_PUSH_STARTED,
    FORGE_PUSHED,
    FORGE_REFUSED,
    FORGE_REPO_GITHUB,
)
from vanthor.memory.forge import (
    FREE_OF_CHECKOUT,
    MAX_PUSH_ATTEMPTS,
    PUSH_BRANCH_PREFIX,
    PUSH_FAILURES,
    TOKEN_VARIABLE_PATTERN,
    TRANSITIONS,
    Push,
    Remote,
    may_move,
    push_branch,
    why_not_github,
    why_not_token_variable,
)
from vanthor.memory.sqlite import LATEST_VERSION, MIGRATIONS
from vanthor.memory.sqlite_agents import PUSH_VERSION, READABLE_VERSIONS
from vanthor.memory.sqlite_forge import ForgeRefused, SQLiteForgeStore
from vanthor.memory.sqlite_members import put_member, set_four_eyes
from vanthor.security.secrets import HARNESS_TOKEN_VARIABLE, harness_tokens, reserved_variable

OWNER, NAME, VARIABLE = "octo-founder", "vanthor-forge-sandbox", "VANTHOR_SANDBOX_TOKEN"
PATCH, SENT = "ab" * 32, "cd" * 32
COMMIT_MADE = "1234567890abcdef1234567890abcdef12345678"
ACCEPTED = "Looks right.\nVERDICT {token}: accepted"


def mark(store: SQLiteForgeStore, name: str = "sandbox") -> None:
    repo = store.get_repo(FORGE_SCOPE, name)
    assert repo is not None
    store.mark_sandbox(
        FORGE_SCOPE,
        name,
        sandbox=True,
        actor=FORGE_ACTOR,
        confirmation="interactive",
        expected_revision=repo.revision,
    )


def link(store: SQLiteForgeStore, name: str = "sandbox", **changes: str) -> Remote:
    repo = store.get_repo(FORGE_SCOPE, name)
    assert repo is not None
    values = {
        "owner": OWNER,
        "github_name": NAME,
        "token_env": VARIABLE,
        "expected_revision": repo.revision,
    } | changes
    return store.link_github(
        FORGE_SCOPE, name, actor=FORGE_ACTOR, confirmation="interactive", **values
    )


def ready(db, checkout, *, marked: bool = True, linked: bool = True):  # noqa: F811
    """A store and the ID of an assignment that is ``ready``, on a
    repository marked as the sandbox and linked to GitHub."""
    store, assignment_id = reviewed(db, checkout, ACCEPTED)
    if marked:
        mark(store)
    if linked:
        link(store)
    return store, assignment_id


def start(store: SQLiteForgeStore, assignment_id: str, **changes: object) -> Push:
    shown = store.get_remote(FORGE_SCOPE, "sandbox")
    values: dict = {
        "shown": shown,
        "patch_sha256": PATCH,
        "sent_sha256": SENT,
        "files": 1,
        "verdict_shown": "accepted",
        "actor": FORGE_ACTOR,
        "confirmation": "interactive",
    } | changes
    return store.start_push(FORGE_SCOPE, assignment_id, **values)


def finish(store: SQLiteForgeStore, assignment_id: str, **changes: object) -> Push:
    values: dict = {
        "commit": COMMIT_MADE,
        "pull_number": 7,
        "pull_draft": True,
        "pull_opened": True,
        "actor": FORGE_ACTOR,
    } | changes
    return store.finish_push(FORGE_SCOPE, assignment_id, **values)


def refused(store: SQLiteForgeStore, assignment_id: str, **changes: object) -> ForgeRefused:
    with pytest.raises(ForgeRefused) as caught:
        start(store, assignment_id, **changes)
    return caught.value


def kinds(db) -> list[str]:  # noqa: F811
    return [kind for kind, _data in records(db)]


# ================================================================ the types
def test_the_state_of_slice_5_and_the_one_move_into_it():
    assert may_move("ready", "pushed")
    # Slice 6: what follows a push is what a person's `forge sync` read
    # about the pushed commit, or a cancel.
    assert TRANSITIONS["pushed"] == frozenset({"checks_failed", "checks_passed", "cancelled"})
    # Only out of `ready`: a change set that was not reviewed, or failed,
    # or is still being written, is never pushed. (The two states of a CI
    # result lead back to `pushed` when a later look finds CI running
    # again: the same commit, already pushed, and nothing is sent.)
    assert [state for state, to in TRANSITIONS.items() if "pushed" in to] == [
        "ready",
        "checks_failed",
        "checks_passed",
    ]
    # A pushed assignment keeps its checkout (what follows is slice 6).
    assert "pushed" not in FREE_OF_CHECKOUT
    assert push_branch("fa_0123456789ab") == "vanthor/fa_0123456789ab"
    assert PUSH_BRANCH_PREFIX == "vanthor/"


@pytest.mark.parametrize(
    ("owner", "name"),
    [
        ("", "repo"),
        ("owner", ""),
        ("-owner", "repo"),
        ("owner-", "repo"),
        ("ow--ner", "repo"),
        ("ow/ner", "repo"),
        ("owner", "re/po"),
        ("owner", ".."),
        ("owner", "."),
        ("owner", "a..b"),
        ("owner", "repo.git"),
        ("owner", "re po"),
        ("owner", "repo?x=1"),
        ("owner", "repo#frag"),
        ("owner", "r%2e"),
        ("o" * 40, "repo"),
        ("owner", "r" * 101),
    ],
)
def test_a_github_repository_is_spelled_as_github_spells_one(owner, name):
    assert why_not_github(owner, name) is not None
    assert why_not_github("octo-founder", "vanthor-forge-sandbox") is None
    assert why_not_github("a", "A.b_c-9") is None


@pytest.mark.parametrize(
    "name",
    [
        "ANTHROPIC_API_KEY",
        "GITHUB_TOKEN",
        "GH_TOKEN",
        "VANTHOR_TOKEN",
        "VANTHOR__TOKEN",
        "vanthor_sandbox_token",
        "VANTHOR_SANDBOX_TOKEN ",
        "VANTHOR_SANDBOX_KEY",
        "VANTHOR_DB_PATH",
        "github_pat_ZQ9xTOKENvalueZQ9xZQ9xTOKENvalueZQ9x",
        "",
    ],
)
def test_a_token_variable_has_one_shape_and_is_never_a_value(name):
    said = why_not_token_variable(name)
    assert said is not None and (not name or name not in said)
    assert why_not_token_variable("VANTHOR_SANDBOX_TOKEN") is None


def test_the_broker_removes_every_variable_of_that_shape_and_hands_it_to_no_plugin():
    """The two patterns are one rule, written where each layer may write
    it (``memory`` does not import ``security``)."""
    assert f"^{HARNESS_TOKEN_VARIABLE.pattern}$" == TOKEN_VARIABLE_PATTERN
    assert reserved_variable(VARIABLE)
    value = "github_pat_" + "ZQ9xTOKENvalueZQ9x" * 3
    environ = {VARIABLE: value, "VANTHOR_OTHER_REPO_TOKEN": "second-token-value", "PATH": "/bin"}
    assert harness_tokens(environ) == {value, "second-token-value"}
    assert harness_tokens({"VANTHOR_DB_PATH": "/somewhere/long/enough"}) == frozenset()
    assert harness_tokens({VARIABLE: "short"}) == frozenset()


# ================================================================ migration 19
def test_migration_19_adds_two_tables_and_has_no_place_for_a_token():
    assert LATEST_VERSION == 26 and PUSH_VERSION == 19 and {18, 19} <= READABLE_VERSIONS
    migration = MIGRATIONS[18]
    statements = [" ".join(s.split()) for s in migration.statements]
    assert migration.version == 19 and statements[-1] == "PRAGMA user_version = 19"
    assert [s.split("(")[0].strip() for s in statements[:-1]] == [
        "CREATE TABLE forge_remotes",
        "CREATE TABLE forge_pushes",
    ]
    # No column a token could be put in: the one that mentions a token
    # holds a variable's name.
    columns = [
        column.split()[0]
        for statement in statements[:-1]
        for column in statement.split("(", 1)[1].split(",")
        if column.strip() and not column.strip().startswith("PRIMARY")
    ]
    assert [column for column in columns if "token" in column or "secret" in column] == [
        "token_env"
    ]
    assert not any(word in " ".join(columns) for word in ("password", "credential", "authoriz"))


def test_a_look_at_a_version_18_database_finds_no_link_and_no_push(db, checkout, monkeypatch):  # noqa: F811
    """Section 20.9: migration 19 adds two tables and changes none. A
    version 18 database is read as it is, and a look never brings it up
    to date."""
    with historical_stages(db, monkeypatch, 18):
        _store, assignment = approved_assignment(db, checkout, working=False, start=True)
    assert raw(db, "PRAGMA user_version") == [(18,)]
    schema = raw(db, "SELECT type, name, sql FROM sqlite_master ORDER BY name")
    looking = SQLiteForgeStore(db, read_only=True)
    assert looking.get_remote(FORGE_SCOPE, "sandbox") is None
    assert looking.get_push(FORGE_SCOPE, assignment.id) is None
    assert looking.get_assignment(FORGE_SCOPE, assignment.id) is not None
    assert raw(db, "PRAGMA user_version") == [(18,)]
    assert raw(db, "SELECT type, name, sql FROM sqlite_master ORDER BY name") == schema
    SQLiteForgeStore(db)
    assert raw(db, "PRAGMA user_version") == [(LATEST_VERSION,)]
    after = raw(db, "SELECT type, name, sql FROM sqlite_master ORDER BY name")
    # Nothing that was there changed.
    assert [row for row in after if "forge_remotes" not in row[1] and "forge_pushes" not in row[1]]
    assert before_review(after) == before_review(schema)
    assert {"forge_remotes", "forge_pushes"} <= {row[1] for row in after}


# ================================================================ the link
def test_a_link_stores_names_and_never_a_value(db, checkout):  # noqa: F811
    store, _assignment = approved_assignment(db, checkout, working=False)
    assert store.get_remote(FORGE_SCOPE, "sandbox") is None
    repo = store.get_repo(FORGE_SCOPE, "sandbox")
    linked = link(store)
    assert (linked.slug, linked.token_env, linked.status) == (
        f"{OWNER}/{NAME}",
        VARIABLE,
        "linked",
    )
    assert linked.repo_revision == repo.revision and linked.linked_to(repo)
    # Linking is not a change of the registration: an approval's revision
    # still holds, and the mark is untouched.
    assert store.get_repo(FORGE_SCOPE, "sandbox") == repo
    kind, data = records(db)[-1]
    assert kind == FORGE_REPO_GITHUB
    assert data == {
        "repo": "sandbox",
        "linked": True,
        "github": f"{OWNER}/{NAME}",
        "token_env": VARIABLE,
        "revision": repo.revision,
        "confirmation": "interactive",
    }
    assert raw(db, "SELECT repo, owner, name, token_env, status FROM forge_remotes") == [
        ("sandbox", OWNER, NAME, VARIABLE, "linked")
    ]


def test_another_workspace_sees_no_link(db, checkout):  # noqa: F811
    store, _assignment = approved_assignment(db, checkout, working=False)
    link(store)
    assert store.get_remote(Scope(user_id="local", workspace_id="beta"), "sandbox") is None


@pytest.mark.parametrize(
    "changes",
    [
        {"owner": "ow/ner"},
        {"github_name": "../other"},
        {"github_name": "x.git"},
        {"token_env": "ANTHROPIC_API_KEY"},
        {"token_env": "github_pat_" + "Z" * 40},
        {"expected_revision": "not-the-revision"},
    ],
)
def test_a_link_that_is_not_spelled_or_not_of_what_was_shown_stores_nothing(db, checkout, changes):  # noqa: F811
    store, _assignment = approved_assignment(db, checkout, working=False)
    before = kinds(db)
    with pytest.raises(StorageError) as caught:
        link(store, **changes)
    assert "github_pat_" not in caught.value.message
    assert store.get_remote(FORGE_SCOPE, "sandbox") is None and kinds(db) == before


def test_a_link_that_stands_is_not_rewritten_and_taking_it_away_asks_nothing(db, checkout):  # noqa: F811
    store, _assignment = approved_assignment(db, checkout, working=False)
    link(store)
    with pytest.raises(StorageError, match="linked to octo-founder/vanthor-forge-sandbox already"):
        link(store, github_name="another")
    assert store.unlink_github(FORGE_SCOPE, "sandbox", actor=FORGE_ACTOR) is True
    assert store.unlink_github(FORGE_SCOPE, "sandbox", actor=FORGE_ACTOR) is False
    assert store.unlink_github(FORGE_SCOPE, "no-such", actor=FORGE_ACTOR) is False
    gone = store.get_remote(FORGE_SCOPE, "sandbox")
    assert gone is not None and gone.status == "unlinked"
    assert records(db)[-1] == (
        FORGE_REPO_GITHUB,
        {"repo": "sandbox", "linked": False, "confirmation": "not_asked"},
    )
    # And it can be linked again, to something else: two visible steps.
    assert link(store, github_name="another").slug == f"{OWNER}/another"


def test_a_name_registered_again_has_no_link(db, checkout):  # noqa: F811
    """A link is of one registration. A name removed and registered again
    may be another directory: nothing is pushed for it until a person
    links it."""
    store, _assignment = approved_assignment(db, checkout, working=False, approve=False)
    link(store)
    first = store.get_repo(FORGE_SCOPE, "sandbox")
    store.remove_repo(FORGE_SCOPE, "sandbox", actor=FORGE_ACTOR)
    again = store.register_repo(
        FORGE_SCOPE,
        "sandbox",
        path=first.path,
        config=first.config,
        actor=FORGE_ACTOR,
        confirmation="interactive",
    )
    stale = store.get_remote(FORGE_SCOPE, "sandbox")
    assert stale is not None and stale.status == "linked" and not stale.linked_to(again)
    assert link(store).linked_to(again)


def test_a_removed_repository_is_not_linked(db, checkout):  # noqa: F811
    store, _assignment = approved_assignment(db, checkout, working=False, approve=False)
    revision = store.get_repo(FORGE_SCOPE, "sandbox").revision
    store.remove_repo(FORGE_SCOPE, "sandbox", actor=FORGE_ACTOR)
    with pytest.raises(StorageError, match="not registered"):
        store.link_github(
            FORGE_SCOPE,
            "sandbox",
            owner=OWNER,
            github_name=NAME,
            token_env=VARIABLE,
            expected_revision=revision,
            actor=FORGE_ACTOR,
            confirmation="interactive",
        )


# ================================================================ the intent
def test_the_intent_is_a_row_and_a_record_and_moves_nothing(db, checkout):  # noqa: F811
    store, assignment_id = ready(db, checkout)
    assert store.get_push(FORGE_SCOPE, assignment_id) is None
    started = start(store, assignment_id)
    assert (started.status, started.attempts, started.commit, started.pull_number) == (
        "started",
        1,
        "",
        0,
    )
    assert started.branch == f"vanthor/{assignment_id}" and started.remote == f"{OWNER}/{NAME}"
    assert (started.base_commit, started.base_branch) == (COMMIT, "main")
    # The assignment is still ready: nothing has happened yet.
    assert status(store, assignment_id) == "ready"
    kind, data = records(db)[-1]
    assert kind == FORGE_PUSH_STARTED
    assert data == {
        "assignment": assignment_id,
        "repo": "sandbox",
        "github": f"{OWNER}/{NAME}",
        "branch": f"vanthor/{assignment_id}",
        "base_commit": COMMIT,
        "base_branch": "main",
        "files": 1,
        "patch_sha256": PATCH,
        "sent_sha256": SENT,
        "verdict_shown": "accepted",
        "attempt": 1,
        "confirmation": "interactive",
    }


def test_the_outcome_moves_the_assignment_and_is_two_records_in_one_write(db, checkout):  # noqa: F811
    store, assignment_id = ready(db, checkout)
    start(store, assignment_id)
    done = finish(store, assignment_id)
    assert (done.status, done.commit, done.pull_number) == ("pushed", COMMIT_MADE, 7)
    assert done.pull_draft is True and done.pull_opened is True and done.finished_at is not None
    assert status(store, assignment_id) == "pushed"
    (pushed, pushed_data), (opened, opened_data) = records(db)[-2:]
    assert (pushed, opened) == (FORGE_PUSHED, FORGE_PR_OPENED)
    assert pushed_data == {
        "assignment": assignment_id,
        "github": f"{OWNER}/{NAME}",
        "branch": f"vanthor/{assignment_id}",
        "commit": COMMIT_MADE,
        "base_commit": COMMIT,
        "files": 1,
        "patch_sha256": PATCH,
        "sent_sha256": SENT,
        "verdict_shown": "accepted",
        "attempts": 1,
    }
    assert opened_data == {
        "assignment": assignment_id,
        "github": f"{OWNER}/{NAME}",
        "number": 7,
        "draft": True,
        "opened": True,
    }
    # Once: a second outcome, and a second start, are refused.
    with pytest.raises(StorageError, match="no push of assignment"):
        finish(store, assignment_id)
    assert refused(store, assignment_id).reason == "already_pushed"
    # The checkout is still the assignment's: a second one is not approved
    # on it until a person cancels this one.
    assert raw(db, "SELECT checkout != '' FROM forge_assignments") == [(1,)]
    assert store.cancel(FORGE_SCOPE, assignment_id, actor=FORGE_ACTOR) is True
    assert records(db)[-1][1]["was"] == "pushed"


def test_nothing_is_recorded_as_pushed_that_was_not_started(db, checkout):  # noqa: F811
    store, assignment_id = ready(db, checkout)
    with pytest.raises(StorageError, match="no push of assignment"):
        finish(store, assignment_id)
    assert status(store, assignment_id) == "ready" and FORGE_PUSHED not in kinds(db)


@pytest.mark.parametrize(
    "changes",
    [{"commit": "not a commit"}, {"commit": "ab" * 32}, {"pull_number": 0}, {"pull_number": -3}],
)
def test_an_outcome_without_a_commit_and_a_number_is_not_one(db, checkout, changes):  # noqa: F811
    store, assignment_id = ready(db, checkout)
    start(store, assignment_id)
    with pytest.raises(StorageError):
        finish(store, assignment_id, **changes)
    assert status(store, assignment_id) == "ready"
    assert store.get_push(FORGE_SCOPE, assignment_id).status == "started"


def test_a_push_of_an_assignment_cancelled_meanwhile_is_not_recorded_as_done(db, checkout):  # noqa: F811
    """The calls were under way and a person cancelled. The row stays
    `started`: the log says a push may have happened, and not that the
    assignment was pushed."""
    store, assignment_id = ready(db, checkout)
    start(store, assignment_id)
    store.cancel(FORGE_SCOPE, assignment_id, actor=FORGE_ACTOR)
    with pytest.raises(StorageError, match="not ready any more"):
        finish(store, assignment_id)
    assert status(store, assignment_id) == "cancelled"
    assert store.get_push(FORGE_SCOPE, assignment_id).status == "started"
    assert FORGE_PUSHED not in kinds(db) and FORGE_PR_OPENED not in kinds(db)
    assert refused(store, assignment_id).reason == "not_ready"


# ================================================================ a push that did not finish
def test_a_failed_attempt_is_a_record_of_one_word_and_the_push_goes_on(db, checkout):  # noqa: F811
    store, assignment_id = ready(db, checkout)
    start(store, assignment_id)
    store.fail_push(
        FORGE_SCOPE,
        assignment_id,
        reason="server_error",
        step="pull_request",
        http_status=502,
        actor=FORGE_ACTOR,
    )
    assert records(db)[-1] == (
        FORGE_PUSH_FAILED,
        {
            "assignment": assignment_id,
            "reason": "server_error",
            "step": "pull_request",
            "http_status": 502,
        },
    )
    failed = store.get_push(FORGE_SCOPE, assignment_id)
    assert (failed.status, failed.last_failure, failed.attempts) == ("started", "server_error", 1)
    assert status(store, assignment_id) == "ready"
    again = start(store, assignment_id)
    assert (again.attempts, again.last_failure, again.started_at) == (2, "", failed.started_at)
    assert records(db)[-1][1]["attempt"] == 2
    assert finish(store, assignment_id).attempts == 2


def test_a_failure_holds_only_words_of_the_fixed_sets(db, checkout):  # noqa: F811
    store, assignment_id = ready(db, checkout)
    start(store, assignment_id)
    before = kinds(db)
    # A word or a step that is not one of the harness's own is never
    # written as it was handed in. The failure is still recorded, under
    # the words for "this was not what was expected" (review of slice 6,
    # L4: slice 5 dropped the record, and a failure that leaves no trace
    # is the worse of the two. `fail_sync` does the same).
    for reason, step, kept in (
        ("GitHub said: Bearer github_pat_x", "blob", ("invalid_response", "blob")),
        ("server_error", "a step with spaces", ("server_error", "unknown")),
        ("server_error", "X" * 40, ("server_error", "unknown")),
    ):
        store.fail_push(
            FORGE_SCOPE,
            assignment_id,
            reason=reason,  # type: ignore[arg-type]
            step=step,
            actor=FORGE_ACTOR,
        )
        kind, data = records(db)[-1]
        assert (kind, data["reason"], data["step"]) == (FORGE_PUSH_FAILED, *kept)
        assert (
            "github_pat" not in str(data) and "spaces" not in str(data) and "XXX" not in str(data)
        )
    assert kinds(db) == [*before, FORGE_PUSH_FAILED, FORGE_PUSH_FAILED, FORGE_PUSH_FAILED]
    failed = store.get_push(FORGE_SCOPE, assignment_id)
    assert failed is not None and failed.last_failure in PUSH_FAILURES
    assert "unauthorized" in PUSH_FAILURES and "not_recorded" in PUSH_FAILURES
    # No status outside 100 to 599 is kept, and none is needed.
    store.fail_push(
        FORGE_SCOPE, assignment_id, reason="timeout", step="blob", http_status=0, actor=FORGE_ACTOR
    )
    assert records(db)[-1][1] == {"assignment": assignment_id, "reason": "timeout", "step": "blob"}
    # A failure of a push that was never started changes nothing.
    other, other_id = SQLiteForgeStore(db, clock=Ticking()), "fa_ffffffffffff"
    other.fail_push(FORGE_SCOPE, other_id, reason="timeout", step="blob", actor=FORGE_ACTOR)
    assert records(db)[-1][1]["assignment"] == assignment_id


def test_a_push_goes_on_only_as_it_was_begun(db, checkout):  # noqa: F811
    store, assignment_id = ready(db, checkout)
    start(store, assignment_id)
    for changes in ({"patch_sha256": "ef" * 32}, {"sent_sha256": "ef" * 32}):
        error = refused(store, assignment_id, **changes)
        assert error.reason == "patch_changed"
    assert records(db)[-1] == (
        FORGE_REFUSED,
        {"assignment": assignment_id, "what": "push", "reason": "patch_changed"},
    )
    assert store.get_push(FORGE_SCOPE, assignment_id).attempts == 1
    # Linked to another repository since: not the push that was started.
    store.unlink_github(FORGE_SCOPE, "sandbox", actor=FORGE_ACTOR)
    link(store, github_name="another")
    assert refused(store, assignment_id).reason == "patch_changed"


def test_a_push_is_not_started_for_ever(db, checkout):  # noqa: F811
    store, assignment_id = ready(db, checkout)
    for _attempt in range(MAX_PUSH_ATTEMPTS):
        start(store, assignment_id)
    assert refused(store, assignment_id).reason == "too_many_attempts"
    assert store.get_push(FORGE_SCOPE, assignment_id).attempts == MAX_PUSH_ATTEMPTS


# ================================================================ what the intent refuses
def test_pending_batch_blocks_even_a_ready_push(db, checkout):  # noqa: F811
    store, assignment_id = ready(db, checkout)
    raw(
        db,
        "UPDATE forge_write_intents SET batch_id = 'bad', writes = '[' WHERE assignment_id = ?",
        assignment_id,
    )
    assert refused(store, assignment_id).reason == "invalid"
    assert store.get_push(FORGE_SCOPE, assignment_id) is None
    assert not store.reconcile(
        FORGE_SCOPE,
        assignment_id,
        checkout=str(checkout),
        read=lambda _: pytest.fail("a corrupt intent must not reach the filesystem"),
    )


def test_four_eyes_is_answered_before_the_state_of_the_batch(db, checkout):  # noqa: F811
    """Who may, then what state it is in. An account the four-eyes rule
    turns away is told that, whether a write of the assignment was
    interrupted or not (R12 of the Phase 1 review): the refusal names the
    rule and says nothing of the batch. Another account is told of the
    batch."""
    store, assignment_id = ready(db, checkout)
    put_member(db, FORGE_SCOPE, "test", "owner", actor=FORGE_ACTOR, confirmation="x")
    put_member(db, FORGE_SCOPE, "other", "owner", actor=FORGE_ACTOR, confirmation="x")
    set_four_eyes(db, FORGE_SCOPE, True, actor=FORGE_ACTOR, confirmation="x")
    assert store.get_assignment(FORGE_SCOPE, assignment_id).created_by == FORGE_ACTOR
    raw(
        db,
        "UPDATE forge_write_intents SET batch_id = 'bad', writes = '[' WHERE assignment_id = ?",
        assignment_id,
    )
    held = refused(store, assignment_id)
    assert held.reason == "four_eyes"
    assert "four-eyes rule" in str(held) and "batch" not in str(held)
    other = refused(store, assignment_id, actor="os:other")
    assert other.reason == "invalid" and "Forge write batch" in str(other)
    assert store.get_push(FORGE_SCOPE, assignment_id) is None


def test_only_a_ready_assignment_is_pushed(db, checkout):  # noqa: F811
    store, working = approved_assignment(db, checkout)
    mark(store)
    link(store)
    error = refused(store, working.id)
    assert error.reason == "not_ready" and "working" in error.message
    assert store.get_push(FORGE_SCOPE, working.id) is None
    assert records(db)[-1] == (
        FORGE_REFUSED,
        {"assignment": working.id, "what": "push", "reason": "not_ready"},
    )
    with pytest.raises(StorageError, match="there is no assignment"):
        start(store, "fa_ffffffffffff")


def test_only_the_sandbox_repository_is_pushed(db, checkout):  # noqa: F811
    """Decision 101: until decision 4 is answered, the mark is what says
    "this is the repository the founder allowed a push to"."""
    store, assignment_id = ready(db, checkout, marked=False)
    error = refused(store, assignment_id)
    assert error.reason == "not_sandbox" and "decision 4" in error.message
    assert store.get_push(FORGE_SCOPE, assignment_id) is None
    mark(store)
    assert start(store, assignment_id).status == "started"
    # And the mark is read again when a push goes on.
    store.mark_sandbox(
        FORGE_SCOPE, "sandbox", sandbox=False, actor=FORGE_ACTOR, confirmation="not_asked"
    )
    assert refused(store, assignment_id).reason == "not_sandbox"


def test_a_push_needs_the_link_that_was_shown(db, checkout):  # noqa: F811
    store, assignment_id = ready(db, checkout, linked=False)
    shown = Remote(
        repo="sandbox",
        owner=OWNER,
        name=NAME,
        token_env=VARIABLE,
        repo_revision=store.get_repo(FORGE_SCOPE, "sandbox").revision,
        status="linked",
        created_at=Ticking()(),
        updated_at=Ticking()(),
    )
    assert refused(store, assignment_id, shown=shown).reason == "not_linked"
    link(store, github_name="another")
    # Linked to something else than the person was shown, between the
    # question and the answer.
    assert refused(store, assignment_id, shown=shown).reason == "link_changed"
    for other in (
        shown.model_copy(update={"owner": "someone-else"}),
        shown.model_copy(update={"token_env": "VANTHOR_OTHER_TOKEN"}),
    ):
        assert refused(store, assignment_id, shown=other).reason == "link_changed"
    store.unlink_github(FORGE_SCOPE, "sandbox", actor=FORGE_ACTOR)
    assert refused(store, assignment_id, shown=shown).reason == "not_linked"
    assert store.get_push(FORGE_SCOPE, assignment_id) is None


def test_a_repository_registered_again_or_removed_is_not_pushed(db, checkout):  # noqa: F811
    store, assignment_id = ready(db, checkout)
    repo = store.get_repo(FORGE_SCOPE, "sandbox")
    store.remove_repo(FORGE_SCOPE, "sandbox", actor=FORGE_ACTOR)
    assert refused(store, assignment_id).reason == "repo_removed"
    store.register_repo(
        FORGE_SCOPE,
        "sandbox",
        path=repo.path,
        config=repo.config.model_copy(update={"sandbox": False}),
        actor=FORGE_ACTOR,
        confirmation="interactive",
    )
    assert refused(store, assignment_id).reason == "registration_changed"


@pytest.mark.parametrize(
    "changes",
    [
        {"patch_sha256": "short"},
        {"sent_sha256": "XY" * 32},
        {"verdict_shown": "approved by the reviewer, ship it"},
        {"verdict_shown": ""},
        {"files": 0},
    ],
)
def test_an_intent_holds_only_hashes_counts_and_a_word_of_the_five(db, checkout, changes):  # noqa: F811
    store, assignment_id = ready(db, checkout)
    assert refused(store, assignment_id, **changes).reason == "invalid"
    assert store.get_push(FORGE_SCOPE, assignment_id) is None


@pytest.mark.parametrize("word", ["accepted", "rejected", "unsure", "none", "not fully shown"])
def test_a_rejected_change_set_can_be_pushed_and_the_word_is_kept(db, checkout, word):  # noqa: F811
    """Decision 13: a verdict decides nothing. The word a person was shown
    above the diff is in the row and in both records."""
    store, assignment_id = ready(db, checkout)
    assert start(store, assignment_id, verdict_shown=word).verdict_shown == word
    finish(store, assignment_id)
    assert records(db)[-2][1]["verdict_shown"] == word


def test_an_assignment_approved_off_a_branch_is_not_pushed(db, checkout):  # noqa: F811
    """A pull request needs a branch to be opened against. A row that
    names none (a commit checked out directly) is refused by the store
    too, whatever the command checked."""
    store, assignment_id = ready(db, checkout)
    document = raw(db, "SELECT approval FROM forge_assignments")[0][0]
    raw(
        db,
        "UPDATE forge_assignments SET approval = ?",
        document.replace('"base_branch":"main"', '"base_branch":""'),
    )
    assert refused(store, assignment_id).reason == "invalid"


# ================================================================ what the source is held to
def _sql(name: str) -> str:
    return " ".join(str(getattr(sqlite_forge, name)).split())


def test_the_statements_of_a_push_name_the_state_they_leave_and_delete_nothing():
    assert _sql("_SQL_PUSHED") == (
        "UPDATE forge_assignments SET status = 'pushed' "
        "WHERE user_id = ? AND workspace_id = ? AND id = ? AND status = 'ready'"
    )
    for name in ("_SQL_PUSH_AGAIN", "_SQL_PUSH_FAILED", "_SQL_PUSH_DONE"):
        assert _sql(name).endswith("AND status = 'started'"), name
    # What a push that goes on may change: the count and the last failure.
    assert _sql("_SQL_PUSH_AGAIN").startswith(
        "UPDATE forge_pushes SET attempts = attempts + 1, last_failure = '' WHERE"
    )
    assert _sql("_SQL_PUSH_FAILED").startswith("UPDATE forge_pushes SET last_failure = ? WHERE")
    assert "'started'" in _sql("_SQL_INSERT_PUSH") and "'linked'" in _sql("_SQL_INSERT_REMOTE")
    source = sqlite_forge.__dict__
    statements = {
        name: " ".join(str(value).split())
        for name, value in source.items()
        if name.startswith("_SQL_")
        and ("PUSH" in name or "REMOTE" in name or "LINK" in name)
        # A list of columns is a part of a statement, not one.
        and not name.endswith("_COLUMNS")
    }
    assert len(statements) >= 10
    for name, statement in statements.items():
        assert not statement.startswith(("DELETE", "DROP", "ALTER", "REPLACE")), name
        assert "user_id" in statement and "workspace_id" in statement, name


def test_a_push_and_a_link_are_what_they_say():
    with pytest.raises(ValidationError):
        Push(
            assignment_id="fa_0123456789ab",
            status="started",
            remote=f"{OWNER}/{NAME}",
            # Not one of VANTHOR's own branches.
            branch="main",
            base_commit=COMMIT,
            base_branch="main",
            patch_sha256=PATCH,
            files=1,
            verdict_shown="none",
            sent_sha256=SENT,
            attempts=1,
            started_at=Ticking()(),
        )
    with pytest.raises(ValidationError):
        Remote(
            repo="sandbox",
            owner=OWNER,
            name=NAME,
            token_env="github_pat_" + "Z" * 40,
            repo_revision="r",
            status="linked",
            created_at=Ticking()(),
            updated_at=Ticking()(),
        )
