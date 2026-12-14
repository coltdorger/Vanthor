"""The members list and the four roles (ADR-0024, section 9; 9.5 is what was built).

What a role may do is one table. The store keeps a list that can always be
changed by somebody, records every change with it, and reads without
creating or migrating anything.
"""

from __future__ import annotations

import sqlite3
from datetime import UTC, datetime
from pathlib import Path

import pytest

from vanthor.core.errors import StorageError
from vanthor.memory import Scope, SQLiteSecurityStore
from vanthor.memory.audit import AuditEntry
from vanthor.memory.members import (
    MAY,
    NEEDS,
    ROLE_FIELD,
    ROLES,
    Member,
    Membership,
    MembersRefused,
    Rules,
    account_key,
    account_of,
    may,
    roles_for,
    same_account,
    why_not_account,
)
from vanthor.memory.sqlite import LATEST_VERSION, MIGRATIONS
from vanthor.memory.sqlite_agents import QUEUED_BY_VERSION, READABLE_VERSIONS
from vanthor.memory.sqlite_members import (
    put_member,
    read_membership,
    remove_member,
    set_audit_keep_days,
    set_four_eyes,
)
from vanthor.memory.sqlite_security import (
    clear_role_in_force,
    role_in_force,
    set_role_in_force,
)

SCOPE = Scope(user_id="local", workspace_id="acme")
OTHER = Scope(user_id="local", workspace_id="home")
COLT, ALICE, BOB = "os:colt", "os:alice", "os:bob"


@pytest.fixture
def db(tmp_path: Path) -> Path:
    return tmp_path / "data" / "vanthor.db"


@pytest.fixture(autouse=True)
def no_role_left_over():
    clear_role_in_force()
    yield
    clear_role_in_force()


def records(db: Path, scope: Scope = SCOPE) -> list[tuple[str, str, dict]]:
    return [
        (record.type, record.actor, record.data)
        for record in SQLiteSecurityStore(db).list_records(scope, limit=200)
    ]


def owner(db: Path, name: str = "colt") -> None:
    put_member(db, SCOPE, name, "owner", actor=f"os:{name}", confirmation="preapproved")


# ================================================================ the table
def test_the_table_of_what_a_role_may_do_is_exactly_the_plan(db):
    assert ROLES == ("owner", "operator", "requester", "auditor")
    assert {need: sorted(roles) for need, roles in MAY.items()} == {
        "open": sorted(ROLES),
        "member": sorted(ROLES),
        "read": ["auditor", "operator", "owner"],
        "report": sorted(ROLES),
        "request": ["owner", "requester"],
        "decide": ["operator", "owner"],
        "work": ["operator", "owner"],
        "audit": ["auditor", "owner"],
        "admin": ["owner"],
    }
    assert set(MAY) == set(NEEDS)
    # An owner may do everything, and an account with no role only what is open.
    assert all(may("owner", need) for need in NEEDS)
    assert [need for need in NEEDS if may(None, need)] == ["open"]
    # An auditor changes nothing: no need that changes or decides is theirs.
    assert not any(may("auditor", need) for need in ("request", "decide", "work", "admin"))
    assert roles_for("decide") == ("owner", "operator")


@pytest.mark.parametrize(
    ("name", "word"),
    [
        ("", "1 to 60"),
        ("x" * 61, "1 to 60"),
        ("two words", "no space"),
        ("tab\there", "no space"),
        ("bell\x07", "printable"),
        ("ACME\\colt", "bare account name"),
        ("colt@box@acme", "one @"),
        ("@acme", "one @"),
        ("colt@", "one @"),
        ("C:colt", "bare account name"),
        ("home/colt", "bare account name"),
        ("unknown", "without a name"),
        ("UNKNOWN", "without a name"),
    ],
)
def test_an_account_name_is_a_bare_printable_name(name, word):
    assert word in (why_not_account(name) or "")


def test_names_a_machine_really_reports_are_accepted():
    # The last is what a machine joined to a directory (sssd, Active
    # Directory) reports as the account's name (decision 133).
    for name in ("colt", "Colt.Dorger", "svc_vanthor", "colt-admin", "Jörg", "user1$",
                 "colt@acme.example"):  # fmt: skip
        assert why_not_account(name) is None, name


def test_accounts_are_compared_without_case_and_an_actor_that_is_no_account_is_nobody():
    # Windows reports the spelling an account was created with, and treats
    # every spelling as the same account.
    assert account_key("Colt") == account_key("COLT") == "colt"
    assert account_of("os:Colt") == "Colt"
    assert account_of("os:unknown") is None and account_of("os:") is None
    assert account_of("worker") is None and account_of("schedule") is None
    assert same_account("os:Colt", "os:colt")
    assert not same_account("os:colt", "os:alice")
    # Nothing recorded compares with nobody: a rule that can't compare
    # does not guess.
    for other in ("", "worker", "delegation", "os:unknown"):
        assert not same_account("os:colt", other)
        assert not same_account(other, other)


def test_a_membership_finds_a_role_however_the_account_is_spelled():
    now = datetime(2026, 12, 11, tzinfo=UTC)
    found = Membership(
        members=(
            Member(account="Colt", role="owner", added_at=now),
            Member(account="alice", role="requester", added_at=now),
        )
    )
    assert found.listed and found.owners() == 1
    assert found.role_of("os:colt") == found.role_of("os:COLT") == "owner"
    assert found.role_of("os:alice") == "requester"
    assert found.role_of("os:bob") is None and found.role_of("worker") is None
    assert not Membership().listed and Membership().rules == Rules()


# ================================================================ the store
def test_reading_creates_no_file_and_no_directory(db):
    assert read_membership(db, SCOPE) == Membership()
    assert not db.exists() and not db.parent.exists()


def test_a_database_from_before_the_tables_has_no_list_and_is_not_migrated(db, monkeypatch):
    with monkeypatch.context() as older:
        older.setattr("vanthor.memory.sqlite.LATEST_VERSION", 23)
        older.setattr("vanthor.memory.sqlite.MIGRATIONS", MIGRATIONS[:23])
        SQLiteSecurityStore(db)
    before = db.read_bytes()
    assert read_membership(db, SCOPE) == Membership()
    assert db.read_bytes() == before
    connection = sqlite3.connect(db)
    assert connection.execute("PRAGMA user_version").fetchone() == (23,)
    connection.close()


def test_migration_24_is_this_slices_and_a_version_23_database_is_still_read():
    assert MIGRATIONS[23].version == 24 == QUEUED_BY_VERSION and LATEST_VERSION == 25
    assert {23, 24} <= READABLE_VERSIONS
    text = " ".join(MIGRATIONS[23].statements)
    assert "workspace_members" in text and "workspace_rules" in text and "queued_by" in text
    # It adds. It changes no existing column and removes nothing.
    assert "DROP" not in text.upper() and "DELETE" not in text.upper()


def test_the_first_member_must_be_an_owner(db):
    for role in ("operator", "requester", "auditor"):
        with pytest.raises(MembersRefused, match=r"first member .* must be an owner"):
            put_member(db, SCOPE, "alice", role, actor=COLT, confirmation="preapproved")
    assert not read_membership(db, SCOPE).listed
    found, record = put_member(db, SCOPE, "colt", "owner", actor=COLT, confirmation="interactive")
    assert [(m.account, m.role, m.added_by) for m in found.members] == [("colt", "owner", COLT)]
    assert record is not None and record.type == "members.added"
    assert record.data == {
        "account": "colt",
        "role": "owner",
        "confirmation": "interactive",
        "members": 1,
    }


def test_a_change_and_its_record_are_one_write_and_the_same_thing_twice_is_nothing(db):
    owner(db)
    found, record = put_member(db, SCOPE, "alice", "requester", actor=COLT, confirmation="x")
    assert record is not None and len(found.members) == 2
    again, nothing = put_member(db, SCOPE, "ALICE", "requester", actor=COLT, confirmation="x")
    assert nothing is None and again == found
    changed, record = put_member(db, SCOPE, "Alice", "operator", actor=COLT, confirmation="x")
    assert record is not None and record.type == "members.changed"
    assert record.data["was"] == "requester" and record.data["role"] == "operator"
    # One account, once, under the spelling it was added with.
    assert [(m.account, m.role) for m in changed.members] == [
        ("alice", "operator"),
        ("colt", "owner"),
    ]
    assert [kind for kind, _actor, _data in records(db)] == [
        "members.added",
        "members.added",
        "members.changed",
    ]
    assert SQLiteSecurityStore(db).verify(SCOPE).ok


def test_only_an_owner_changes_a_list_and_the_store_asks_again_under_the_lock(db):
    owner(db)
    put_member(db, SCOPE, "alice", "operator", actor=COLT, confirmation="x")
    for actor in (ALICE, BOB, "os:unknown", "worker"):
        with pytest.raises(MembersRefused, match="only an owner changes"):
            put_member(db, SCOPE, "bob", "auditor", actor=actor, confirmation="x")
        with pytest.raises(MembersRefused, match="only an owner changes"):
            remove_member(db, SCOPE, "alice", actor=actor, confirmation="x")
        with pytest.raises(MembersRefused, match="only an owner changes"):
            set_four_eyes(db, SCOPE, True, actor=actor, confirmation="x")
        with pytest.raises(MembersRefused, match="only an owner changes"):
            set_audit_keep_days(db, SCOPE, 30, actor=actor, confirmation="x")
    assert len(read_membership(db, SCOPE).members) == 2
    assert len(records(db)) == 2


def test_a_list_keeps_an_owner_while_anyone_else_is_on_it(db):
    owner(db)
    put_member(db, SCOPE, "alice", "operator", actor=COLT, confirmation="x")
    with pytest.raises(MembersRefused, match="only owner"):
        remove_member(db, SCOPE, "colt", actor=COLT, confirmation="x")
    with pytest.raises(MembersRefused, match="only owner"):
        put_member(db, SCOPE, "colt", "auditor", actor=COLT, confirmation="x")
    # With a second owner, the first can go.
    put_member(db, SCOPE, "alice", "owner", actor=COLT, confirmation="x")
    found, record = remove_member(db, SCOPE, "COLT", actor=COLT, confirmation="x")
    assert record is not None and [m.account for m in found.members] == ["alice"]


def test_removing_the_last_member_leaves_no_list_and_no_four_eyes_rule(db):
    owner(db)
    assert set_four_eyes(db, SCOPE, True, actor=COLT, confirmation="not_required") is not None
    assert read_membership(db, SCOPE).rules.four_eyes
    found, record = remove_member(db, SCOPE, "colt", actor=COLT, confirmation="interactive")
    assert record is not None and not found.listed and not found.rules.four_eyes
    assert record.data == {
        "account": "colt",
        "was": "owner",
        "confirmation": "interactive",
        "members": 0,
        "four_eyes": "cleared",
    }
    # As before the list existed: anyone starts a new one.
    put_member(db, SCOPE, "bob", "owner", actor=BOB, confirmation="x")
    # Removing somebody who is not there is nothing.
    assert remove_member(db, SCOPE, "nobody", actor=BOB, confirmation="x")[1] is None


def test_the_four_eyes_rule_needs_a_list_and_is_recorded(db):
    with pytest.raises(MembersRefused, match="no members list"):
        set_four_eyes(db, SCOPE, True, actor=COLT, confirmation="x")
    owner(db)
    assert set_four_eyes(db, SCOPE, False, actor=COLT, confirmation="x") is None
    record = set_four_eyes(db, SCOPE, True, actor=COLT, confirmation="not_required")
    assert record is not None and record.type == "members.four_eyes"
    assert record.data == {"four_eyes": True, "confirmation": "not_required"}
    assert set_four_eyes(db, SCOPE, True, actor=COLT, confirmation="x") is None
    off = set_four_eyes(db, SCOPE, False, actor=COLT, confirmation="interactive")
    assert off is not None and off.data["four_eyes"] is False


def test_a_list_belongs_to_one_workspace(db):
    owner(db)
    set_four_eyes(db, SCOPE, True, actor=COLT, confirmation="x")
    assert read_membership(db, OTHER) == Membership()
    assert records(db, OTHER) == []


def test_the_retention_statement_is_stored_recorded_and_enforces_nothing(db):
    store = SQLiteSecurityStore(db)
    for index in range(3):
        store.append(SCOPE, AuditEntry(type="policy.changed", actor=COLT, data={"n": index}))
    record = set_audit_keep_days(db, SCOPE, 1, actor=COLT, confirmation="interactive")
    assert record is not None and record.type == "audit.retention"
    assert record.data == {"keep_days": 1, "enforced": False, "confirmation": "interactive"}
    assert read_membership(db, SCOPE).rules.audit_keep_days == 1
    assert set_audit_keep_days(db, SCOPE, 1, actor=COLT, confirmation="x") is None
    cleared = set_audit_keep_days(db, SCOPE, None, actor=COLT, confirmation="preapproved")
    assert cleared is not None and cleared.data == {
        "keep_days": None,
        "enforced": False,
        "confirmation": "preapproved",
        "was": 1,
    }
    # Every record is still there, and the four-eyes rule was not touched.
    assert store.verify(SCOPE).records == 5
    for days in (0, -1, 36_501):
        with pytest.raises(MembersRefused, match="between 1 and 36500"):
            set_audit_keep_days(db, SCOPE, days, actor=COLT, confirmation="x")


def test_a_stored_row_that_can_not_be_read_is_an_error_never_an_empty_list(db):
    owner(db)
    connection = sqlite3.connect(db)
    connection.execute("UPDATE workspace_members SET added_at = 'not a time'")
    connection.commit()
    connection.close()
    with pytest.raises(StorageError, match=r"members list .* can't be read"):
        read_membership(db, SCOPE)


def test_the_database_refuses_a_fifth_role_and_a_second_row_for_one_account(db):
    owner(db)
    connection = sqlite3.connect(db)
    row = ("local", "acme", "x", "x", "admin", "2026-12-11T00:00:00+00:00", "os:x")
    with pytest.raises(sqlite3.IntegrityError):
        connection.execute("INSERT INTO workspace_members VALUES (?, ?, ?, ?, ?, ?, ?)", row)
    with pytest.raises(sqlite3.IntegrityError):
        connection.execute(
            "INSERT INTO workspace_members VALUES (?, ?, ?, ?, ?, ?, ?)",
            ("local", "acme", "colt", "COLT", "auditor", row[5], "os:x"),
        )
    with pytest.raises(sqlite3.IntegrityError):
        connection.execute(
            "INSERT INTO workspace_rules VALUES ('local', 'acme', 2, NULL, 'x', 'x')"
        )
    connection.close()


# ================================================================ the role in a record
def test_a_record_carries_the_role_its_actor_acts_in_and_no_other_record_does(db):
    store = SQLiteSecurityStore(db)
    entry = AuditEntry(type="policy.changed", actor=COLT, data={"tool": "calculator"})
    assert ROLE_FIELD not in store.append(SCOPE, entry).data
    set_role_in_force(COLT, SCOPE, "operator")
    assert role_in_force() == (COLT, SCOPE, "operator")
    assert store.append(SCOPE, entry).data == {"tool": "calculator", ROLE_FIELD: "operator"}
    # Another actor, and the same account in another workspace: not theirs.
    for scope, actor in ((SCOPE, "worker"), (SCOPE, "runtime"), (SCOPE, ALICE), (OTHER, COLT)):
        written = store.append(scope, AuditEntry(type="policy.changed", actor=actor, data={}))
        assert ROLE_FIELD not in written.data, (scope, actor)
    clear_role_in_force()
    assert ROLE_FIELD not in store.append(SCOPE, entry).data
    # The role is part of what is hashed: the chain verifies with it.
    assert store.verify(SCOPE).ok


def test_a_record_at_the_size_bound_is_kept_without_the_role_rather_than_lost(db):
    store = SQLiteSecurityStore(db)
    set_role_in_force(COLT, SCOPE, "owner")
    full = AuditEntry(type="policy.changed", actor=COLT, data={"k": "x" * 3990})
    assert ROLE_FIELD not in store.append(SCOPE, full).data
    assert store.verify(SCOPE).ok


# ================================================================ review fixes
def test_an_account_is_compared_in_one_unicode_form_and_eszett_is_ss():
    composed, combining = "J\u00f6rg", "Jo\u0308rg"
    assert composed != combining and account_key(composed) == account_key(combining)
    assert same_account(f"os:{composed}", f"os:{combining.upper()}")
    # Decision 133: the accepted cost of `casefold`, like case itself.
    assert account_key("stra\u00dfe") == account_key("STRASSE") == "strasse"
    assert account_key("Colt@ACME.example") == "colt@acme.example"
    assert not same_account("os:colt@acme.example", "os:colt")


def test_a_database_of_a_newer_vanthor_has_a_list_that_is_not_read(db):
    import sqlite3

    owner(db)
    connection = sqlite3.connect(db)
    connection.execute("PRAGMA user_version = 99")
    connection.commit()
    connection.close()
    with pytest.raises(StorageError, match=r"schema version 99.*upgrade VANTHOR"):
        read_membership(db, SCOPE)
