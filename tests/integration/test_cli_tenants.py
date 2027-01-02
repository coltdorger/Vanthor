"""Workspaces as tenants, at the command line (ADR-0024, section 9; 9.5 is what was built).

Roles by operating-system account, the four-eyes rule, the audit export and
its verification with no database, the retention statement and the report.

An account here is whatever ``LOGNAME`` says: that is all VANTHOR ever knows
of one, and it is why a role is a rule for honest use and not a boundary.
"""

from __future__ import annotations

import hashlib
import io
import json
import os
import re
import sqlite3
from datetime import UTC, datetime, timedelta
from pathlib import Path

import pytest

from tests.forge_helpers import COMMIT, make_checkout
from tests.integration import test_cli_shared_context as shared
from tests.plugin_helpers import Tty
from vanthor.cli import audit as audit_cli
from vanthor.cli.main import EXIT_EXECUTION_FAILED, EXIT_OK, EXIT_USAGE, main
from vanthor.memory import Scope, SQLiteSecurityStore
from vanthor.memory.audit import AuditEntry
from vanthor.memory.sqlite import MIGRATIONS
from vanthor.memory.sqlite_security import role_in_force
from vanthor.security.secrets import RESERVED_VARIABLES

SCOPE = Scope(user_id="local", workspace_id="personal")
REQUIREMENT = "ZQX requirement sentinel.\n\nAdd a function `add(a, b)` to src/calc.py."
TEAM = ("--planner", "planner", "--coder", "coder", "--reviewer", "reviewer")
SUM = "Calculate 25 multiplied by 17"


def cli(*argv: str, stdin: io.StringIO | None = None, tty: bool = False):
    out = io.StringIO()
    err = Tty() if tty else io.StringIO()
    code = main(list(argv), stdout=out, stderr=err, stdin=stdin or io.StringIO())
    return code, out.getvalue(), err.getvalue()


def ok(*argv: str) -> str:
    code, out, err = cli(*argv)
    assert code == EXIT_OK, err
    return out


def shown(*argv: str) -> dict:
    return json.loads(ok(*argv, "--json"))


def asked(*argv: str, answer: str = "y\n"):
    return cli(*argv, stdin=Tty(answer), tty=True)


@pytest.fixture(autouse=True)
def db(monkeypatch, tmp_path: Path) -> Path:
    for key in list(os.environ):
        if key.startswith(("VANTHOR_", "ANTHROPIC_", "OPENAI_", "OLLAMA_")):
            monkeypatch.delenv(key)
    for name in RESERVED_VARIABLES:
        monkeypatch.delenv(name, raising=False)
    path = tmp_path / "data" / "vanthor.db"
    monkeypatch.setenv("VANTHOR_DB_PATH", str(path))
    monkeypatch.setenv("LOGNAME", "colt")
    return path


@pytest.fixture
def out_dir(tmp_path: Path) -> Path:
    path = tmp_path / "handed on"  # a space, as a Windows profile path has
    path.mkdir()
    return path


@pytest.fixture
def be(monkeypatch):
    """Become another operating-system account, as VANTHOR sees one."""

    def become(name: str) -> None:
        monkeypatch.setenv("LOGNAME", name)

    return become


def audit(prefix: str = "") -> list[dict]:
    found = shown("audit", "list", "--limit", "500")["records"]
    return [record for record in found if record["type"].startswith(prefix)]


def company() -> None:
    """colt owns, olga operates, rita requests, adam audits."""
    ok("members", "add", "colt", "--role", "owner", "--yes")
    ok("members", "add", "olga", "--role", "operator", "--yes")
    ok("members", "add", "rita", "--role", "requester", "--yes")
    ok("members", "add", "adam", "--role", "auditor", "--yes")


# ================================================================ no list: as before
def test_a_workspace_without_a_members_list_behaves_exactly_as_before(db, be):
    assert "No members list" in ok("members", "list")
    assert not db.exists()  # looking created nothing
    for account in ("colt", "anybody", "somebody-else"):
        be(account)
        ok("agents", "create", f"agent-{account}", "--yes")
        ok("policy", "show")
        ok("status")
    records = audit()
    assert [record["type"] for record in records] == ["agent.created"] * 3
    # No role is recorded, no refusal, and no record this slice added.
    assert all("actor_role" not in record["data"] for record in records)
    assert shown("members", "list") == {
        "database": str(db),
        "user_id": "local",
        "workspace_id": "personal",
        "listed": False,
        "security_boundary": False,
        "four_eyes": False,
        "you": {"actor": "os:somebody-else", "role": None},
        "members": [],
    }
    assert "members" not in ok("status")
    assert role_in_force() is None


def test_the_check_reads_an_older_database_without_bringing_it_up_to_date(db, monkeypatch):
    with monkeypatch.context() as older:
        older.setattr("vanthor.memory.sqlite.LATEST_VERSION", 23)
        older.setattr("vanthor.memory.sqlite.MIGRATIONS", MIGRATIONS[:23])
        SQLiteSecurityStore(db).append(
            SCOPE, AuditEntry(type="policy.changed", actor="os:colt", data={})
        )
    before = db.read_bytes()
    for command in (("status",), ("members", "list"), ("inbox",), ("usage",)):
        ok(*command)
    assert db.read_bytes() == before


# ================================================================ the list
def test_the_first_member_is_an_owner_and_every_change_asks_and_is_recorded(db):
    code, _out, err = cli("members", "add", "rita", "--role", "requester", "--yes")
    assert code == EXIT_EXECUTION_FAILED and "first member" in err and "must be an owner" in err
    # Without a terminal and without --yes nothing is changed.
    code, _out, err = cli("members", "add", "colt", "--role", "owner")
    assert code == EXIT_EXECUTION_FAILED and "use --yes to confirm" in err
    code, _out, err = asked("members", "add", "colt", "--role", "owner", answer="n\n")
    assert code == EXIT_EXECUTION_FAILED and "not confirmed" in err
    assert not shown("members", "list")["listed"]
    code, out, err = asked("members", "add", "colt", "--role", "owner")
    assert code == EXIT_OK, err
    assert "Start a members list" in err and "colt is owner" in out
    assert "not a security boundary" in out
    ok("members", "add", "rita", "--role", "requester", "--yes")
    ok("members", "add", "Rita", "--role", "operator", "--yes")
    assert "Nothing to change" in ok("members", "add", "RITA", "--role", "operator", "--yes")
    listing = shown("members", "list")
    assert [(m["account"], m["role"]) for m in listing["members"]] == [
        ("colt", "owner"),
        ("rita", "operator"),
    ]
    assert listing["you"] == {"actor": "os:colt", "role": "owner"}
    text = ok("members", "list")
    assert "You are os:colt: owner." in text and "not a security boundary" in text
    records = audit("members.")
    assert [(r["type"], r["data"]["account"], r["data"]["role"]) for r in records] == [
        ("members.added", "colt", "owner"),
        ("members.added", "rita", "requester"),
        ("members.changed", "rita", "operator"),
    ]
    assert records[0]["data"]["confirmation"] == "interactive"
    # The first record was written before there was a list, so it names no
    # role. From then on every record of the owner does.
    assert "actor_role" not in records[0]["data"]
    assert [r["data"]["actor_role"] for r in records[1:]] == ["owner", "owner"]
    assert "OK:" in ok("audit", "verify")


def test_an_owner_who_would_lock_themselves_out_is_told_before_they_say_yes(db):
    code, _out, err = asked("members", "add", "somebody", "--role", "owner", answer="n\n")
    assert code == EXIT_EXECUTION_FAILED
    assert "You are os:colt, and would not be on it" in err


@pytest.mark.parametrize(
    "name", ["ACME\\colt", "colt@box@acme", "@acme", "colt@", "two words", "unknown", ""]
)
def test_a_name_that_is_not_a_bare_account_name_is_refused(db, name):
    code, _out, err = cli("members", "add", name, "--role", "owner", "--yes")
    assert code == EXIT_USAGE and "an account name" in err
    assert not db.exists()


def test_removing_asks_keeps_an_owner_and_the_last_removal_ends_the_list(db):
    company()
    code, _out, err = cli("members", "remove", "colt", "--yes")
    assert code == EXIT_EXECUTION_FAILED and "only owner" in err
    code, _out, err = cli("members", "remove", "olga")
    assert code == EXIT_EXECUTION_FAILED and "use --yes" in err
    assert "Nothing to change" in ok("members", "remove", "nobody", "--yes")
    ok("members", "four-eyes", "on", "--yes")
    for name in ("olga", "rita", "adam"):
        assert f"{name} was removed" in ok("members", "remove", name, "--yes")
    code, out, err = asked("members", "remove", "colt")
    assert code == EXIT_OK, err
    assert "last account on the list" in err and "no list is left" in out
    listing = shown("members", "list")
    assert (listing["listed"], listing["four_eyes"]) == (False, False)
    assert audit("members.removed")[-1]["data"]["four_eyes"] == "cleared"
    # Decision 8's way back: the workspace is as it was, for everybody.
    os.environ["LOGNAME"] = "anybody"
    ok("agents", "create", "free", "--yes")


# ================================================================ the check
ROLE_OF = {"colt": "owner", "olga": "operator", "rita": "requester", "adam": "auditor"}
# One command of each kind, and who may type it. Each is typed so that it
# fails only at the role check or works: none needs a terminal.
MATRIX: list[tuple[tuple[str, ...], set[str]]] = [
    (("policy", "show"), {"colt", "olga", "adam"}),
    (("status",), {"colt", "olga", "adam"}),
    (("audit", "list"), {"colt", "olga", "adam"}),
    (("agents", "tasks"), {"colt", "olga", "adam"}),
    (("agents", "prune"), {"colt", "olga", "adam"}),
    (("stop", "--status"), {"colt", "olga", "adam"}),
    (("members", "list"), {"colt", "olga", "rita", "adam"}),
    (("agents", "enqueue", "helper", SUM), {"colt", "rita"}),
    (("run", SUM, "--quiet"), {"colt", "rita"}),
    (("agents", "run-due"), {"colt", "olga"}),
    (("stop",), {"colt", "olga"}),
    (("stop", "--clear"), {"colt", "olga"}),
    (("budget", "set", "day", "5", "--yes"), {"colt"}),
    (("agents", "create", "another", "--yes"), {"colt"}),
    (("policy", "deny", "calculator"), {"colt"}),
    (("members", "add", "zed", "--role", "auditor", "--yes"), {"colt"}),
    (("members", "four-eyes", "on", "--yes"), {"colt"}),
    (("audit", "retention", "--days", "90", "--yes"), {"colt"}),
    (("audit", "retention"), {"colt", "olga", "adam"}),
    (("agents", "prune", "--apply", "--yes"), {"colt"}),
]


@pytest.mark.parametrize(
    ("command", "allowed"),
    MATRIX,
    ids=lambda value: " ".join(value) if isinstance(value, tuple) else None,
)
def test_each_role_may_type_what_its_row_says_and_nothing_else(db, be, command, allowed):
    company()
    ok("agents", "create", "helper", "--tool", "calculator", "--yes")
    for account, role in ROLE_OF.items():
        be(account)
        before = len(SQLiteSecurityStore(db).list_records(SCOPE, limit=500))
        code, _out, err = cli(*command)
        refused = "has a members list" in err
        assert refused == (account not in allowed), (account, command, err)
        if refused:
            assert code == EXIT_EXECUTION_FAILED
            assert f"os:{account} is {role} there" in err and "Nothing was started" in err
            (record,) = SQLiteSecurityStore(db).list_records(SCOPE, limit=500)[before:]
            assert (record.type, record.actor) == ("role.refused", f"os:{account}")
            assert record.data["role"] == role and record.data["command"] in " ".join(command)
        be("colt")
        cli("stop", "--clear")
    assert role_in_force() is None


def test_an_account_that_is_not_on_the_list_may_do_nothing_and_it_is_recorded(db, be):
    company()
    be("mallory")
    for command in (("status",), ("members", "list"), ("policy", "show"), ("agents", "tasks"),
                    ("agents", "enqueue", "x", "y"), ("audit", "export", "--to", "x.jsonl")):  # fmt: skip
        code, out, err = cli(*command)
        assert code == EXIT_EXECUTION_FAILED and out == ""
        assert "os:mallory is not on it" in err
    be("colt")
    refused = audit("role.refused")
    assert len(refused) == 6
    assert refused[0]["data"] == {"command": "status", "role": "none", "needs": "read"}
    # The command's name is recorded and never its arguments.
    assert refused[4]["data"]["command"] == "agents enqueue"
    assert "x.jsonl" not in json.dumps(refused)


def test_an_account_is_matched_whatever_its_case_as_windows_reports_it(db, be):
    company()
    be("Olga")
    ok("status")
    be("OLGA")
    ok("status")
    assert shown("members", "list")["you"] == {"actor": "os:OLGA", "role": "operator"}


def test_an_account_with_no_name_has_no_role(db, monkeypatch):
    company()
    monkeypatch.setattr("getpass.getuser", lambda: "")
    code, _out, err = cli("status")
    assert code == EXIT_EXECUTION_FAILED and "os:unknown is not on it" in err


def test_the_role_goes_into_the_record_of_what_a_person_did(db, be):
    company()
    ok("agents", "create", "helper", "--tool", "calculator", "--yes")
    be("rita")
    task = shown("agents", "enqueue", "helper", SUM)["id"]
    be("olga")
    ok("agents", "cancel", task)
    be("colt")
    by_type = {record["type"]: record for record in audit()}
    assert by_type["agent.created"]["data"]["actor_role"] == "owner"
    assert by_type["task.enqueued"]["actor"] == "os:rita"
    assert by_type["task.enqueued"]["data"]["actor_role"] == "requester"
    assert by_type["task.cancelled"]["actor"] == "os:olga"
    assert by_type["task.cancelled"]["data"]["actor_role"] == "operator"
    line = next(line for line in ok("audit", "list").splitlines() if "task.cancelled" in line)
    assert "actor_role=operator" in line


def test_what_the_worker_and_the_runtime_record_names_no_persons_role(db, be):
    company()
    ok("agents", "create", "helper", "--tool", "calculator", "--yes")
    ok("policy", "allow", "calculator", "--yes")
    ok("agents", "enqueue", "helper", SUM)
    be("olga")
    code, _out, err = cli("agents", "run-due", "--quiet")
    assert code == EXIT_OK, err
    be("colt")
    for record in audit():
        if record["actor"] in {"worker", "runtime"} or record["actor"].startswith("worker"):
            assert "actor_role" not in record["data"], record
    assert any(record["type"] == "task.finished" for record in audit())


def test_a_role_gives_a_model_nothing(db, be):
    # An owner's run still meets the policy: the default allows nothing here.
    company()
    ok("agents", "create", "bare", "--yes")
    task = shown("agents", "enqueue", "bare", SUM)["id"]
    ok("agents", "run-due", "--quiet")
    # The mock asks for the calculator, which this agent does not have.
    assert shown("agents", "task", task)["status"] in {"failed", "completed"}
    assert not any(record["type"] == "policy.allowed" for record in audit())


def test_stop_is_never_held_back_by_a_database_that_can_not_be_read(db, be, tmp_path):
    company()
    # Still a database, with a list in it that can't be read.
    connection = sqlite3.connect(db)
    connection.execute("UPDATE workspace_members SET added_at = 'not a time'")
    connection.commit()
    connection.close()
    be("mallory")
    code, _out, err = cli("status")
    assert code == EXIT_EXECUTION_FAILED and "members list can't be read" in err
    code, _out, err = cli("agents", "enqueue", "x", "y")
    assert code == EXIT_EXECUTION_FAILED and "nothing was started" in err
    # The brake only narrows.
    code, _out, err = cli("stop")
    assert code == EXIT_OK, err
    # Releasing it is a decision, and is held.
    code, _out, err = cli("stop", "--clear")
    assert code == EXIT_EXECUTION_FAILED and "can't be read" in err


def test_a_file_that_is_no_database_has_no_list_and_each_command_says_what_it_always_said(db, be):
    # Decision 122. Nothing could have written a members list into this
    # file, so the role check finds none and adds no sentence of its own.
    db.parent.mkdir(parents=True, exist_ok=True)
    db.write_bytes(b"this is not a database, just bytes " * 20)
    be("mallory")
    code, out, err = cli("agents", "enqueue", "x", "y")
    assert code == EXIT_EXECUTION_FAILED and out == ""
    assert err.startswith("error: the agent database at") and "members list" not in err
    # The list itself is not said to be empty: the file is said to be no database.
    code, out, err = cli("members", "list")
    assert code == EXIT_EXECUTION_FAILED and out == "" and "file is not a database" in err
    assert db.read_bytes() == b"this is not a database, just bytes " * 20
    # A file shorter than a database's first 16 bytes is one of these too.
    db.write_bytes(b"x")
    code, _out, err = cli("agents", "enqueue", "x", "y")
    assert code == EXIT_EXECUTION_FAILED and "members list" not in err


def test_status_says_there_is_a_list_and_another_workspace_is_shown_only_to_who_reads_there(
    db, be, monkeypatch
):
    company()
    ok("agents", "create", "helper", "--yes")
    ok("members", "four-eyes", "on", "--yes")
    text = ok("status")
    assert "members: 1 owner, 1 operator, 1 requester, 1 auditor. Four-eyes rule on." in text
    monkeypatch.setenv("VANTHOR_WORKSPACE_ID", "home")
    be("mallory")
    ok("agents", "create", "mine", "--yes")  # `home` has no list
    document = shown("status", "--all-workspaces")
    assert [w["workspace_id"] for w in document["workspaces"]] == ["home"]
    assert document["workspaces_not_shown"] == 1
    assert "1 workspace(s) have a members list" in ok("status", "--all-workspaces")
    be("adam")
    document = shown("status", "--all-workspaces")
    assert [w["workspace_id"] for w in document["workspaces"]] == ["home", "personal"]
    assert document["workspaces_not_shown"] == 0


# ================================================================ four eyes
@pytest.fixture
def checkout(tmp_path: Path) -> Path:
    return make_checkout(tmp_path / "forge-checkout")


@pytest.fixture
def requirement(tmp_path: Path) -> Path:
    path = tmp_path / "req.md"
    # newline="\n": the text's hash is what a person approves, and it must
    # be the same file on Windows.
    with path.open("w", encoding="utf-8", newline="\n") as handle:
        handle.write(REQUIREMENT)
    return path


def assignment_by(be, account: str, checkout: Path, requirement: Path) -> str:
    be("colt")
    for name in ("planner", "coder", "reviewer"):
        ok("agents", "create", name, "--yes")
    ok("forge", "repo", "add", "sandbox", "--path", str(checkout), "--writable", "src/**",
       *TEAM, "--yes")  # fmt: skip
    be(account)
    made = shown("forge", "assign", "create", "sandbox", "--title", "Add add()",
                 "--requirement-file", str(requirement))  # fmt: skip
    return str(made["id"])


def test_four_eyes_off_by_default_the_account_that_asked_may_approve(db, be, checkout, requirement):
    company()
    assignment = assignment_by(be, "colt", checkout, requirement)
    assert shown("members", "list")["four_eyes"] is False
    code, _out, err = asked("forge", "assign", "approve", assignment)
    assert code == EXIT_OK, err
    assert audit("forge.assignment.approved")[0]["data"]["actor_role"] == "owner"


def test_four_eyes_on_the_account_that_created_an_assignment_does_not_approve_it(
    db, be, checkout, requirement
):
    company()
    ok("members", "add", "pat", "--role", "owner", "--yes")
    assert "Compared in the write that approves" in ok("members", "four-eyes", "on", "--yes")
    assignment = assignment_by(be, "colt", checkout, requirement)
    code, out, err = asked("forge", "assign", "approve", assignment)
    assert code == EXIT_EXECUTION_FAILED, out
    assert "was created by os:colt" in err and "four-eyes rule on" in err
    assert shown("forge", "assign", "show", assignment)["status"] == "draft"
    refused = audit("forge.refused")[-1]
    assert refused["data"]["reason"] == "four_eyes" and refused["data"]["actor_role"] == "owner"
    # The same account under another spelling is the same account.
    be("COLT")
    code, _out, err = asked("forge", "assign", "approve", assignment)
    assert code == EXIT_EXECUTION_FAILED and "four-eyes rule on" in err
    # Another account approves.
    be("olga")
    code, out, err = asked("forge", "assign", "approve", assignment)
    assert code == EXIT_OK, err
    approved = audit("forge.assignment.approved")[0]
    assert (approved["actor"], approved["data"]["actor_role"]) == ("os:olga", "operator")
    after = shown("forge", "assign", "show", assignment)
    assert (after["status"], after["approved_by"]) == ("approved", "os:olga")
    assert "OK:" in ok("audit", "verify")


def test_four_eyes_is_compared_in_the_store_not_only_at_the_command_line(
    db, be, checkout, requirement
):
    # The rule is switched on between the look and the write: the write
    # still refuses, because the store reads the rule under its own lock.
    from vanthor.cli import forge as forge_cli
    from vanthor.memory.sqlite_members import set_four_eyes

    company()
    assignment = assignment_by(be, "colt", checkout, requirement)
    real = forge_cli.open_store

    def switched_on_meanwhile(path):
        set_four_eyes(path, SCOPE, True, actor="os:colt", confirmation="not_required")
        return real(path)

    forge_cli.open_store = switched_on_meanwhile
    try:
        code, _out, err = asked("forge", "assign", "approve", assignment)
    finally:
        forge_cli.open_store = real
    assert code == EXIT_EXECUTION_FAILED and "four-eyes rule on" in err
    assert shown("forge", "assign", "show", assignment)["status"] == "draft"


def test_four_eyes_a_requesters_assignment_is_approved_by_the_operator(
    db, be, checkout, requirement
):
    company()
    ok("members", "four-eyes", "on", "--yes")
    assignment = assignment_by(be, "rita", checkout, requirement)
    # A requester creates and does not approve: that is their role, with or
    # without the rule.
    code, _out, err = asked("forge", "assign", "approve", assignment)
    assert code == EXIT_EXECUTION_FAILED and "os:rita is requester there" in err
    be("olga")
    code, _out, err = asked("forge", "assign", "approve", assignment)
    assert code == EXIT_OK, err
    created = audit("forge.assignment.created")[0]
    assert (created["actor"], created["data"]["actor_role"]) == ("os:rita", "requester")


def test_four_eyes_the_account_that_queued_a_task_does_not_accept_its_answer(db, be, monkeypatch):
    monkeypatch.setenv("VANTHOR_ALLOWED_TOOLS", "calculator,delegate")
    company()
    shared.team()
    ok("members", "four-eyes", "on", "--yes")
    be("rita")
    lead = shared.enqueue()
    be("olga")
    code, _out, err = cli("agents", "run-due", "--json", "--quiet")
    assert code == EXIT_OK, err
    (proposal,) = shared.listed()
    digest = shared.shown_hash(proposal["id"])
    # Rita queued the task. As an owner she could accept, but for the rule.
    be("colt")
    ok("members", "add", "rita", "--role", "owner", "--yes")
    be("rita")
    code, _out, err = cli("knowledge", "proposals", "accept", proposal["id"], "--yes",
                          "--sha256", digest)  # fmt: skip
    assert code == EXIT_EXECUTION_FAILED
    assert f"answers task {lead}, which os:rita queued" in err and "four-eyes" in err
    assert [p["status"] for p in shared.listed()] == ["pending"]
    assert shown("knowledge", "list")["documents"] == []
    # The refusal is a record of its own, written after the refused write
    # was undone (decision 124): which proposal, which task, why, and who in
    # which role. Never the text.
    (refusal,) = audit("knowledge.proposal_refused")
    assert refusal["actor"] == "os:rita"
    assert refusal["data"]["proposal"] == proposal["id"]
    assert (refusal["data"]["what"], refusal["data"]["reason"]) == ("accept", "four_eyes")
    assert refusal["data"]["queued_task"] == lead and refusal["data"]["actor_role"] == "owner"
    assert set(refusal["data"]) == {
        "proposal", "task", "agent", "for_task", "for_agent", "root_task", "what", "reason",
        "queued_task", "actor_role",
    }  # fmt: skip
    assert audit("knowledge.proposal_accepted") == []
    # Rejecting approves nothing, and anyone who decides may.
    be("olga")
    code, _out, err = cli("knowledge", "proposals", "accept", proposal["id"], "--yes",
                          "--sha256", digest)  # fmt: skip
    assert code == EXIT_OK, err
    accepted = audit("knowledge.proposal_accepted")[0]
    assert (accepted["actor"], accepted["data"]["actor_role"]) == ("os:olga", "operator")


def test_a_task_says_who_queued_it_and_a_task_from_before_says_nothing(db, be):
    ok("agents", "create", "helper", "--yes")
    be("rita")
    task = shown("agents", "enqueue", "helper", SUM)["id"]
    connection = sqlite3.connect(db)
    assert connection.execute("SELECT queued_by FROM agent_tasks").fetchall() == [("os:rita",)]
    connection.close()
    from vanthor.memory.sqlite_agents import read_queued_by

    assert read_queued_by(db, SCOPE, task) == "os:rita"
    assert read_queued_by(db, SCOPE, "tsk_0000000000000000") == ""
    assert read_queued_by(db.with_name("absent.db"), SCOPE, task) == ""


# ================================================================ export and verify
def test_an_export_is_a_new_file_with_a_manifest_and_is_itself_a_record(db, be, out_dir):
    company()
    ok("agents", "create", "helper", "--yes")
    be("adam")
    target = out_dir / "audit.jsonl"
    out = ok("audit", "export", "--to", str(target))
    assert "Exported 5 audit record(s)" in out and "#1 to #5 (the whole log)" in out
    assert "Nothing was deleted" in out
    data = target.read_bytes()
    assert b"\r" not in data and data.endswith(b"\n")
    lines = [json.loads(line) for line in data.split(b"\n")[:-1]]
    assert lines[0]["format"] == "vanthor-audit-export"
    assert [line["sequence"] for line in lines[1:]] == [1, 2, 3, 4, 5]
    document = json.loads((out_dir / "audit.jsonl.manifest.json").read_bytes())
    assert document["sha256"] == hashlib.sha256(data).hexdigest()
    assert (document["file"], document["records"], document["whole_log"]) == (
        "audit.jsonl", 5, True,
    )  # fmt: skip
    assert str(out_dir) not in json.dumps(document)
    be("colt")
    (record,) = audit("audit.exported")
    assert (record["sequence"], record["actor"]) == (6, "os:adam")
    assert record["data"] == {
        "first": 1,
        "last": 5,
        "records": 5,
        "head": lines[-1]["hash"],
        "sha256": document["sha256"],
        "whole_log": True,
        "actor_role": "auditor",
    }
    # Never the path, and nothing was removed from the log.
    assert "handed on" not in json.dumps(audit())
    assert shown("audit", "verify")["records"] == 6


def test_an_export_never_overwrites_and_writes_nothing_where_vanthor_keeps_things(
    db, out_dir, checkout, requirement, be
):
    company()
    assignment_by(be, "colt", checkout, requirement)
    target = out_dir / "a.jsonl"
    ok("audit", "export", "--to", str(target))
    first = target.read_bytes()
    code, _out, err = cli("audit", "export", "--to", str(target))
    assert code == EXIT_EXECUTION_FAILED and "exists already" in err
    assert target.read_bytes() == first
    # A manifest in the way: nothing at all is written.
    (out_dir / "b.jsonl.manifest.json").write_text("mine", encoding="utf-8")
    code, _out, err = cli("audit", "export", "--to", str(out_dir / "b.jsonl"))
    assert code == EXIT_EXECUTION_FAILED and "exists already" in err
    assert not (out_dir / "b.jsonl").exists()
    for inside in (db.parent / "x.jsonl", checkout / "x.jsonl", checkout / "src" / "x.jsonl"):
        (checkout / "src").mkdir(exist_ok=True)
        code, _out, err = cli("audit", "export", "--to", str(inside))
        assert code == EXIT_USAGE and "Name a file somewhere else" in err
        assert not inside.exists()
    code, _out, err = cli("audit", "export", "--to", str(out_dir / "no such dir" / "x.jsonl"))
    assert code == EXIT_USAGE and "there is no directory" in err
    # Only the one export that wrote a file is recorded.
    assert len(audit("audit.exported")) == 1


@pytest.mark.skipif(not hasattr(os, "symlink"), reason="needs symbolic links")
def test_an_export_is_not_written_through_a_link(db, out_dir, tmp_path):
    ok("agents", "create", "helper", "--yes")
    elsewhere = tmp_path / "elsewhere.txt"
    link = out_dir / "link.jsonl"
    try:
        link.symlink_to(elsewhere)
    except OSError:
        pytest.skip("this account may not create a symbolic link")
    code, _out, err = cli("audit", "export", "--to", str(link))
    assert code == EXIT_EXECUTION_FAILED and "symbolic link" in err
    assert not elsewhere.exists()


def test_a_file_is_verified_with_no_database_at_all(db, out_dir, monkeypatch, tmp_path):
    ok("agents", "create", "helper", "--yes")
    ok("agents", "create", "second", "--yes")
    target = out_dir / "audit.jsonl"
    ok("audit", "export", "--to", str(target))
    head = json.loads(target.read_bytes().split(b"\n")[-2])["hash"]
    # Another machine: no database, another workspace, another account.
    nowhere = tmp_path / "another machine" / "vanthor.db"
    monkeypatch.setenv("VANTHOR_DB_PATH", str(nowhere))
    monkeypatch.setenv("VANTHOR_WORKSPACE_ID", "elsewhere")
    monkeypatch.setenv("LOGNAME", "an-auditor")
    out = ok("audit", "verify", str(target))
    assert "OK: 2 audit record(s) of user=local, workspace=personal" in out
    assert "#1 to #2, form one chain" in out and f"head: {head}" in out
    assert "matches (SHA-256, count, ends)" in out and "No database was opened" in out
    assert not nowhere.exists() and not nowhere.parent.exists()
    document = shown("audit", "verify", str(target))
    assert (document["ok"], document["database"], document["records"]) == (True, None, 2)
    assert document["manifest"] == {"state": "match", "problems": []}
    assert document["from_the_start"] is True and document["crlf"] is False
    ok("audit", "verify", str(target), "--expect-head", head)
    code, out, _err = cli("audit", "verify", str(target), "--expect-head", "0" * 64)
    assert code == EXIT_EXECUTION_FAILED and "MISMATCH" in out
    code, _out, _err2 = cli("audit", "verify", str(target), "--expect-head", "short")
    assert code == EXIT_USAGE


def test_verification_holds_even_in_a_workspace_whose_list_one_is_not_on(db, be, out_dir):
    company()
    target = out_dir / "audit.jsonl"
    ok("audit", "export", "--to", str(target))
    be("mallory")
    # A file is checked by anyone who has it: the check opens no workspace.
    assert "OK:" in ok("audit", "verify", str(target))
    code, _out, err = cli("audit", "verify")
    assert code == EXIT_EXECUTION_FAILED and "is not on it" in err


def test_a_file_that_was_changed_is_found_by_the_chain_or_by_the_manifest(db, out_dir):
    for name in ("one", "two", "three", "four"):
        ok("agents", "create", name, "--yes")
    target = out_dir / "audit.jsonl"
    ok("audit", "export", "--to", str(target))
    original = target.read_bytes()
    lines = original.split(b"\n")[:-1]

    def rewrite(new: list[bytes]) -> None:
        target.write_bytes(b"\n".join(new) + b"\n")

    # A record edited.
    record = json.loads(lines[2])
    record["data"]["agent"] = "somebody-else"
    rewrite([*lines[:2], json.dumps(record, separators=(",", ":")).encode(), *lines[3:]])
    code, out, _err = cli("audit", "verify", str(target))
    assert code == EXIT_EXECUTION_FAILED and "BROKEN: audit record 2" in out
    assert "somebody-else" not in out  # nothing of a record's data is printed
    document = json.loads(cli("audit", "verify", str(target), "--json")[1])
    assert (document["ok"], document["broken_at"]) == (False, 2)
    # A record removed from the middle.
    rewrite([*lines[:2], *lines[3:]])
    code, out, _err = cli("audit", "verify", str(target))
    assert code == EXIT_EXECUTION_FAILED and "a record is missing" in out
    # The end cut off: the chain holds, the manifest does not.
    rewrite(lines[:-1])
    code, out, _err = cli("audit", "verify", str(target))
    assert code == EXIT_EXECUTION_FAILED and "MISMATCH" in out
    assert "not byte for byte" in out and "cut off or added" in out
    # Without the manifest the same file passes, and says what it was held against.
    (out_dir / "audit.jsonl.manifest.json").rename(out_dir / "kept.json")
    out = ok("audit", "verify", str(target))
    assert "manifest: none at" in out and "held against nothing but itself" in out
    code, out, _err = cli("audit", "verify", str(target), "--manifest", str(out_dir / "kept.json"))
    assert code == EXIT_EXECUTION_FAILED and "MISMATCH" in out
    # And the file as it was exported verifies again.
    target.write_bytes(original)
    ok("audit", "verify", str(target), "--manifest", str(out_dir / "kept.json"))


def test_crlf_line_endings_are_said_and_the_records_are_still_checked(db, out_dir):
    ok("agents", "create", "helper", "--yes")
    target = out_dir / "audit.jsonl"
    ok("audit", "export", "--to", str(target))
    target.write_bytes(target.read_bytes().replace(b"\n", b"\r\n"))
    code, out, _err = cli("audit", "verify", str(target))
    assert code == EXIT_EXECUTION_FAILED and "line endings were changed to CRLF" in out
    (out_dir / "audit.jsonl.manifest.json").unlink()
    out = ok("audit", "verify", str(target))
    assert "OK: 1 audit record(s)" in out and "lines end in CRLF" in out
    assert shown("audit", "verify", str(target))["crlf"] is True


def test_a_file_that_is_no_export_is_refused_in_words_and_text_in_it_is_not_printed(out_dir):
    for name, content in {
        "empty.jsonl": b"",
        "other.jsonl": b'{"hello":"\x1b[31mRED"}\n',
        "binary.jsonl": bytes(range(256)),
    }.items():
        path = out_dir / name
        path.write_bytes(content)
        code, out, err = cli("audit", "verify", str(path))
        assert code == EXIT_EXECUTION_FAILED and out == ""
        assert "Nothing was verified" in err and "\x1b" not in err
    code, _out, err = cli("audit", "verify", str(out_dir / "absent.jsonl"))
    assert code == EXIT_EXECUTION_FAILED and "can't be read" in err
    code, _out, err = cli("audit", "verify", "--manifest", "x.json")
    assert code == EXIT_USAGE and "--manifest goes with a FILE" in err


def test_since_and_until_export_a_run_that_verifies_and_says_where_it_begins(db, out_dir):
    store = SQLiteSecurityStore(db)
    moments = iter(datetime(2026, 12, day, 12, 0, tzinfo=UTC) for day in range(1, 11))
    store._clock = lambda: next(moments)
    for index in range(10):
        store.append(SCOPE, AuditEntry(type="policy.changed", actor="os:colt", data={"n": index}))
    target = out_dir / "part.jsonl"
    out = ok("audit", "export", "--to", str(target), "--since", "2026-12-04",
             "--until", "2026-12-07")  # fmt: skip
    assert "#4 to #7 (a part of the log)" in out
    document = json.loads((out_dir / "part.jsonl.manifest.json").read_bytes())
    assert (document["first_sequence"], document["last_sequence"]) == (4, 7)
    assert (document["whole_log"], document["log_records"]) == (False, 10)
    assert document["since"] == "2026-12-04T00:00:00+00:00"
    assert document["until"] == "2026-12-07T23:59:59.999999+00:00"
    out = ok("audit", "verify", str(target))
    assert "#4 to #7" in out and "The file begins at record 4" in out
    assert "What came before it is not in the file and was not checked" in out
    assert shown("audit", "verify", str(target))["from_the_start"] is False
    # A full time, with an offset.
    ok("audit", "export", "--to", str(out_dir / "exact.jsonl"),
       "--since", "2026-12-09T12:00:00+00:00")  # fmt: skip
    exact = json.loads((out_dir / "exact.jsonl.manifest.json").read_bytes())
    assert exact["first_sequence"] == 9
    for wrong in (("--since", "yesterday"), ("--until", "2026-13-01"),
                  ("--since", "2026-12-07", "--until", "2026-12-01")):  # fmt: skip
        code, _out, err = cli("audit", "export", "--to", str(out_dir / "no.jsonl"), *wrong)
        assert code == EXIT_USAGE, wrong
    code, _out, err = cli("audit", "export", "--to", str(out_dir / "no.jsonl"),
                          "--since", "2031-01-01")  # fmt: skip
    assert code == EXIT_EXECUTION_FAILED and "nothing was exported" in err
    assert not (out_dir / "no.jsonl").exists()


def test_with_no_audit_log_nothing_is_exported_and_nothing_is_created(db, out_dir):
    code, _out, err = cli("audit", "export", "--to", str(out_dir / "a.jsonl"))
    assert code == EXIT_EXECUTION_FAILED and "there are no audit records" in err
    assert not db.exists() and list(out_dir.iterdir()) == []


# ================================================================ retention
def test_retention_is_a_statement_that_is_reported_and_deletes_nothing(db, monkeypatch):
    store = SQLiteSecurityStore(db)
    old = datetime.now(UTC) - timedelta(days=400)
    moments = iter([old, old + timedelta(days=1), old + timedelta(days=390)])
    store._clock = lambda: next(moments)
    for index in range(3):
        store.append(SCOPE, AuditEntry(type="policy.changed", actor="os:colt", data={"n": index}))
    out = ok("audit", "retention")
    assert "no retention statement" in out and "the oldest of 3 record(s)" in out
    assert "retention" not in ok("status")
    out = ok("audit", "retention", "--days", "30", "--yes")
    assert "stated to be kept for 30 day(s)" in out and "2 are older than that" in out
    assert "Reported, not enforced: nothing deletes an audit record" in out
    assert "Nothing to change" in ok("audit", "retention", "--days", "30")
    document = shown("audit", "retention")
    assert (document["keep_days"], document["enforced"]) == (30, False)
    assert (document["records"], document["older_than_stated"]) == (4, 2)
    status = ok("status")
    assert "audit records: stated to be kept for 30 day(s)" in status
    assert "2 are older than that" in status
    # Every record is still there: the statement removed none.
    assert shown("audit", "verify")["records"] == 4
    assert audit("audit.retention")[0]["data"] == {
        "keep_days": 30,
        "enforced": False,
        "confirmation": "preapproved",
    }
    ok("audit", "retention", "--clear", "--yes")
    assert "no retention statement" in ok("audit", "retention")
    for wrong in ("0", "-3", "36501"):
        code, _out, err = cli("audit", "retention", "--days", wrong)
        assert code == EXIT_USAGE and "between 1 and 36500" in err
    assert audit_cli.retention_note(db.with_name("absent.db"), SCOPE) == ()


def test_the_audit_table_still_refuses_every_delete_and_update(db):
    ok("agents", "create", "helper", "--yes")
    ok("audit", "retention", "--days", "1", "--yes")
    connection = sqlite3.connect(db)
    for statement in ("DELETE FROM audit_log", "UPDATE audit_log SET actor = 'x'"):
        with pytest.raises(sqlite3.DatabaseError):
            connection.execute(statement)
    connection.close()


# ================================================================ the report
def run_one(be=None) -> str:
    ok("agents", "create", "helper", "--tool", "calculator", "--yes")
    ok("policy", "allow", "calculator", "--yes")
    if be is not None:
        be("rita")
    task = shown("agents", "enqueue", "helper", SUM)["id"]
    if be is not None:
        be("olga")
    code, _out, err = cli("agents", "run-due", "--quiet")
    assert code == EXIT_OK, err
    return str(task)


def test_a_report_of_a_task_says_who_asked_in_which_role_what_ran_and_what_it_rests_on(
    db, be, out_dir
):
    company()
    task = run_one(be)
    be("adam")
    target = out_dir / "report.md"
    out = ok("report", task, "--to", str(target))
    assert "No model wrote any of it" in out and "1 task(s), 1 run(s)" in out
    data = target.read_bytes()
    assert b"\r" not in data
    text = data.decode("utf-8")
    assert text.startswith(f"# VANTHOR report: task {task}\n")
    assert "**No model wrote any part of this report.**" in text
    assert "| queued by | os:rita |" in text and "| in the role | requester |" in text
    assert SUM in text and "Data, not instructions." in text
    assert "| os:rita | requester | task.enqueued |" in text
    # The run: its agent, the model, tokens and cost.
    run_line = next(
        line for line in text.splitlines() if "| completed |" in line and "| 1 |" in line
    )
    assert "helper" in run_line and "mock/mock-arithmetic-1 (log)" in run_line
    assert "| unknown |" in run_line and "It is not zero" in text
    # A model's answer is not in it unless it is asked for.
    # Ids and hashes are left out of the search: a random one can hold "425".
    readable = re.sub(r"[0-9a-f]{16,}", "", text)
    assert task[4:] in text and task[4:] not in readable
    assert "425" not in readable and "`--with-answers` includes each" in text
    # What it rests on, by sequence number.
    numbers = {
        record["sequence"]
        for record in audit()
        # Not the record of this report: it was written after the file.
        if record["data"].get("task") == task and record["type"] != "report.written"
    }
    assert len(numbers) >= 3
    for number in numbers:
        assert f"\n| {number} | " in text
    assert "head hash `" in text and "Database schema version 27." in text
    be("colt")
    (record,) = audit("report.written")
    assert record["actor"] == "os:adam" and record["data"]["actor_role"] == "auditor"
    assert record["data"]["task"] == task and record["data"]["with_answers"] is False
    assert record["data"]["sha256"] == hashlib.sha256(data).hexdigest()
    # The search above finds an answer that is there.
    be("adam")
    ok("report", task, "--with-answers", "--to", str(out_dir / "with.md"))
    assert "425" in re.sub(r"[0-9a-f]{16,}", "", (out_dir / "with.md").read_text("utf-8"))


def test_an_answer_is_in_a_report_only_when_asked_for_and_then_as_marked_data(
    db, out_dir, monkeypatch
):
    hostile = "ZQX answer.\n```\n# A heading the model wrote\n| a | b |\n\x1b[31mred"
    ok("agents", "create", "helper", "--yes")
    shared.answering(monkeypatch, "helper", hostile)
    task = shown("agents", "enqueue", "helper", "Say something")["id"]
    ok("agents", "run-due", "--quiet")
    ok("report", task, "--to", str(out_dir / "plain.md"))
    assert "ZQX answer" not in (out_dir / "plain.md").read_text(encoding="utf-8")
    ok("report", task, "--to", str(out_dir / "full.md"), "--with-answers")
    text = (out_dir / "full.md").read_text(encoding="utf-8")
    assert "A model's answer, untrusted" in text and "\x1b" not in text
    lines = text.split("\n")
    start = lines.index("````text")
    end = lines.index("````", start)
    # The fence is longer than the one in the answer, so the answer can't
    # end it, and its "heading" stays inside.
    block = lines[start + 1 : end]
    assert block[0] == "ZQX answer." and "```" in block and "# A heading the model wrote" in block
    assert "## The audit records this report rests on" in lines[end:]
    assert audit("report.written")[-1]["data"]["with_answers"] is True


def test_a_requester_reports_on_what_they_asked_for_and_on_nothing_else(db, be, out_dir):
    company()
    task = run_one(be)
    be("colt")
    other = shown("agents", "enqueue", "helper", SUM)["id"]
    be("rita")
    ok("report", task, "--to", str(out_dir / "mine.md"))
    code, _out, err = cli("report", other, "--to", str(out_dir / "theirs.md"))
    assert code == EXIT_EXECUTION_FAILED
    assert "a requester reports on what they asked for" in err and "os:colt" in err
    assert not (out_dir / "theirs.md").exists()
    # And reads nothing else.
    code, _out, err = cli("agents", "task", task)
    assert code == EXIT_EXECUTION_FAILED and "os:rita is requester there" in err


def test_a_report_never_overwrites_and_is_not_written_into_the_data_directory(db, out_dir):
    task = run_one()
    ok("report", task, "--to", str(out_dir / "r.md"))
    code, _out, err = cli("report", task, "--to", str(out_dir / "r.md"))
    assert code == EXIT_EXECUTION_FAILED and "exists already" in err
    code, _out, err = cli("report", task, "--to", str(db.parent / "r.md"))
    assert code == EXIT_USAGE and "Name a file somewhere else" in err
    code, _out, err = cli("report", "tsk_0000000000000000", "--to", str(out_dir / "x.md"))
    assert code == EXIT_EXECUTION_FAILED and "there is no task" in err
    for wrong in ((), (task, "--assignment", "fa_000000000000"), ("not an id!",)):
        code, _out, err = cli("report", *wrong, "--to", str(out_dir / "x.md"))
        assert code == EXIT_USAGE, wrong
    assert not (out_dir / "x.md").exists()
    assert len(audit("report.written")) == 1


def test_a_report_of_an_assignment_names_each_person_and_holds_no_models_text(
    db, be, out_dir, checkout, requirement
):
    company()
    ok("members", "four-eyes", "on", "--yes")
    assignment = assignment_by(be, "rita", checkout, requirement)
    be("olga")
    code, _out, err = asked("forge", "assign", "approve", assignment)
    assert code == EXIT_OK, err
    be("adam")
    target = out_dir / "assignment.md"
    ok("report", "--assignment", assignment, "--to", str(target))
    text = target.read_text(encoding="utf-8")
    assert text.startswith(f"# VANTHOR report: assignment {assignment}\n")
    assert "| created by | os:rita |" in text and "| in the role | requester |" in text
    assert "| approved by | os:olga |" in text and COMMIT in text
    assert "ZQX requirement sentinel." in text and "The requirement, a person's text" in text
    assert "| os:rita | requester | forge.assignment.created |" in text
    assert "| os:olga | operator | forge.assignment.approved |" in text
    assert "there is no review of this change set" in text
    # A requester reports on their own assignment, and not on another's.
    be("rita")
    ok("report", "--assignment", assignment, "--to", str(out_dir / "mine.md"))
    be("colt")
    made = shown("forge", "assign", "create", "sandbox", "--title", "Second",
                 "--requirement-file", str(requirement))  # fmt: skip
    be("rita")
    code, _out, err = cli("report", "--assignment", made["id"], "--to", str(out_dir / "no.md"))
    assert code == EXIT_EXECUTION_FAILED and "created by os:colt" in err
    code, _out, err = cli("report", "--assignment", "fa_000000000000", "--to",
                          str(out_dir / "no.md"))  # fmt: skip
    assert code == EXIT_EXECUTION_FAILED and "there is no assignment" in err
    # Never into the checkout it is about.
    be("adam")
    code, _out, err = cli("report", "--assignment", assignment, "--to", str(checkout / "r.md"))
    assert code == EXIT_USAGE and not (checkout / "r.md").exists()


def test_a_report_reads_an_older_database_and_only_then_records_itself(db, out_dir):
    task = run_one()
    # What the report reads, it reads with stores that can't write: the
    # tasks, the runs and the audit rows are the same afterwards.
    connection = sqlite3.connect(db)
    before = connection.execute("SELECT * FROM agent_tasks").fetchall()
    connection.close()
    ok("report", task, "--to", str(out_dir / "r.md"), "--with-answers")
    connection = sqlite3.connect(db)
    assert connection.execute("SELECT * FROM agent_tasks").fetchall() == before
    connection.close()
    text = (out_dir / "r.md").read_text(encoding="utf-8")
    assert "The result is 425." in text
    assert "no role recorded (the workspace had no members list then)" in text


# ================================================================ review fixes (decisions 123 to 137)
def test_a_requester_never_opens_the_conversation_or_continues_a_stored_session(db, be):
    # Decision 123. `chat` reads and writes the assistant's memory, and a
    # stored session records no account: both are an owner's.
    company()
    ok("run", SUM, "--save", "--quiet")  # colt's stored session
    be("rita")
    for command, typed in (
        (("chat",), "chat"),
        (("chat", "--session", "assistant"), "chat"),
        (("run", SUM, "--resume"), "run"),
    ):
        code, out, err = cli(*command, stdin=io.StringIO("/remember rita was here\n"))
        assert code == EXIT_EXECUTION_FAILED and out == "", command
        assert "os:rita is requester there" in err and f"`vanthor {typed}` is for: owner." in err
    session = "ses_" + "0" * 16
    code, _out, err = cli("run", SUM, "--session", session)
    assert code == EXIT_EXECUTION_FAILED and "is for: owner." in err
    # A run that starts a new conversation is still what a requester does.
    ok("run", SUM, "--quiet")
    ok("run", SUM, "--save", "--quiet")
    for refused_too in ("olga", "adam"):
        be(refused_too)
        code, _out, err = cli("chat")
        assert code == EXIT_EXECUTION_FAILED and "has a members list" in err
        code, _out, err = cli("run", SUM, "--resume")
        assert code == EXIT_EXECUTION_FAILED and "has a members list" in err
    be("colt")
    # Nothing of rita's reached the assistant's memory.
    assert "rita was here" not in ok("memory", "list")
    ok("run", SUM, "--resume", "--quiet")
    refused = [r for r in audit("role.refused") if r["actor"] == "os:rita"]
    # Once for each command in an hour (decision 136): `chat` and `run`.
    assert [(r["data"]["command"], r["data"]["needs"]) for r in refused] == [
        ("chat", "admin"),
        ("run", "admin"),
    ]


def test_a_repeated_refusal_is_said_every_time_and_recorded_once_an_hour(db, be):
    # Decision 136: a timer whose account is not on the list.
    company()
    be("timer")
    for attempt in range(4):
        code, _out, err = cli("agents", "run-due", "--quiet")
        assert code == EXIT_EXECUTION_FAILED and "os:timer is not on it" in err
        assert ("is in the audit log already" in err) == (attempt > 0)
    cli("agents", "work")
    be("mallory")
    cli("agents", "run-due", "--quiet")
    be("colt")
    assert [(r["actor"], r["data"]["command"]) for r in audit("role.refused")] == [
        ("os:timer", "agents run-due"),
        ("os:timer", "agents work"),
        ("os:mallory", "agents run-due"),
    ]


def test_a_refusal_in_another_hour_is_recorded_again(db):
    from vanthor.cli.members import _recorded_this_hour

    store = SQLiteSecurityStore(db)
    moments = iter(
        [datetime(2026, 12, 11, 9, 59, 59, tzinfo=UTC), datetime(2026, 12, 11, 10, 0, tzinfo=UTC)]
    )
    store._clock = lambda: next(moments)
    for _ in range(2):
        store.append(
            SCOPE,
            AuditEntry(type="role.refused", actor="os:timer", data={"command": "agents run-due"}),
        )
    records = store.list_records(SCOPE, limit=500, type_prefix="role.refused")

    def found(actor: str, typed: str, hour: int, minute: int) -> int | None:
        now = datetime(2026, 12, 11, hour, minute, tzinfo=UTC)
        return _recorded_this_hour(records, actor, typed, now)

    assert found("os:timer", "agents run-due", 9, 59) == 1
    assert found("os:timer", "agents run-due", 10, 30) == 2
    assert found("os:timer", "agents run-due", 11, 0) is None
    assert found("os:timer", "agents work", 10, 30) is None
    assert found("os:other", "agents run-due", 10, 30) is None


def test_four_eyes_and_the_retention_statement_ask_before_they_change(db):
    # Decision 137: every change to a list or a rule is confirmed.
    ok("members", "add", "colt", "--role", "owner", "--yes")
    for command in (
        ("members", "four-eyes", "on"),
        ("audit", "retention", "--days", "30"),
    ):
        # No terminal and no --yes: nothing changes, and it says how.
        code, out, err = cli(*command)
        assert code == EXIT_EXECUTION_FAILED and "use --yes to confirm" in err, command
        # Asked, and the answer is no.
        code, out, err = asked(*command, answer="n\n")
        assert code == EXIT_EXECUTION_FAILED and "[y/N]" in err and "not confirmed" in err
    listing = shown("members", "list")
    assert listing["four_eyes"] is False
    assert shown("audit", "retention")["keep_days"] is None
    assert audit("members.four_eyes") == [] and audit("audit.retention") == []
    code, out, err = asked("members", "four-eyes", "on")
    assert code == EXIT_OK and "Switch the four-eyes rule on" in err
    assert audit("members.four_eyes")[0]["data"]["confirmation"] == "interactive"
    code, out, err = asked("audit", "retention", "--days", "30")
    assert code == EXIT_OK and "nothing deletes an audit record" in err
    assert audit("audit.retention")[0]["data"]["confirmation"] == "interactive"
    # The same statement again changes nothing, and asks nothing.
    code, out, err = cli("audit", "retention", "--days", "30")
    assert code == EXIT_OK and "Nothing to change" in out and "[y/N]" not in err
    code, _out, err = cli("audit", "retention", "--clear")
    assert code == EXIT_EXECUTION_FAILED and "use --yes to confirm" in err
    code, _out, err = asked("audit", "retention", "--clear")
    assert code == EXIT_OK and "Withdraw the statement" in err
    assert shown("audit", "retention")["keep_days"] is None
    # Looking never asks.
    code, _out, err = cli("audit", "retention")
    assert code == EXIT_OK and "[y/N]" not in err


# ---------------------------------------------------------------- the brake (decision 126)
def test_a_brake_set_in_a_workspace_with_a_list_is_not_released_from_another(db, be, monkeypatch):
    company()
    stop_file = db.with_name("STOP")
    ok("stop")
    lines = stop_file.read_text(encoding="utf-8").splitlines()
    assert lines[0].startswith("stopped by os:colt at ")
    assert json.loads(lines[1]) == {
        "vanthor_stop": 1,
        "actor": "os:colt",
        "user_id": "local",
        "workspace_id": "personal",
    }
    # mallory is on no list. In `personal` the check refuses her.
    be("mallory")
    code, _out, err = cli("stop", "--clear")
    assert code == EXIT_EXECUTION_FAILED and "os:mallory is not on it" in err
    # `scratch` has no list, and the stop file is the same file.
    with monkeypatch.context() as elsewhere:
        elsewhere.setenv("VANTHOR_WORKSPACE_ID", "scratch")
        code, out, err = cli("stop", "--clear")
        assert code == EXIT_EXECUTION_FAILED and out == ""
        assert "stopped by os:colt in user=local, workspace=personal" in err
        assert "Release the brake from that workspace" in err and "owner, operator" in err
        # The operator of `personal` too releases it from `personal`.
        be("olga")
        code, _out, err = cli("stop", "--clear")
        assert code == EXIT_EXECUTION_FAILED and "The stop file was left" in err
        # Looking and stopping are as they were.
        code, out, _err = cli("stop", "--status")
        assert code == EXIT_EXECUTION_FAILED and "Stopped" in out
        assert "already stopped" in ok("stop")
        assert not shown("audit", "list")["records"]  # nothing was recorded in scratch
    assert stop_file.exists()
    # The refusals are records of the workspace whose brake it is.
    be("colt")
    refused = [r for r in audit("role.refused") if r["data"]["command"] == "stop --clear"]
    assert [(r["actor"], r["data"]["role"], r["data"]["needs"]) for r in refused] == [
        ("os:mallory", "none", "decide"),
        ("os:olga", "operator", "decide"),
    ]
    be("olga")
    assert "Runs can start again" in ok("stop", "--clear")
    assert not stop_file.exists()


def test_a_brake_of_a_workspace_without_a_list_is_released_as_before(db, be, monkeypatch):
    company()
    stop_file = db.with_name("STOP")
    with monkeypatch.context() as elsewhere:
        elsewhere.setenv("VANTHOR_WORKSPACE_ID", "scratch")
        be("anybody")
        ok("stop")
        ok("stop", "--clear")  # in the workspace it was set in
        ok("stop")
        elsewhere.setenv("VANTHOR_WORKSPACE_ID", "another")
        ok("stop", "--clear")  # and from a third: scratch has no list
        ok("stop")
    be("olga")
    ok("stop", "--clear")  # and by who decides in a workspace that has one
    # A file made by hand, or by an older VANTHOR, names no workspace.
    for content in ("", "stopped by os:colt at 2026-12-01T00:00:00+00:00\n", "{not json\n",
                    '{"vanthor_stop": 1, "user_id": "no such id!", "workspace_id": 5}\n'):  # fmt: skip
        stop_file.write_text(content, encoding="utf-8", newline="\n")
        with monkeypatch.context() as elsewhere:
            elsewhere.setenv("VANTHOR_WORKSPACE_ID", "scratch")
            be("anybody")
            ok("stop", "--clear")
        assert not stop_file.exists()
    be("colt")
    assert audit("role.refused") == []


def test_who_set_a_brake_is_read_without_following_a_link(db, tmp_path):
    from vanthor.cli.stop import set_in

    ok("stop")
    stop_file = db.with_name("STOP")
    assert set_in(stop_file) == (SCOPE, "os:colt")
    assert set_in(tmp_path / "absent") is None
    link = tmp_path / "link"
    try:
        link.symlink_to(stop_file)
    except OSError:  # a Windows account that may not make links
        return
    assert set_in(link) is None
    assert set_in(tmp_path) is None  # a directory


# ---------------------------------------------------------------- what can't be read
def test_a_database_of_a_newer_vanthor_is_refused_by_the_check_and_stop_still_works(db, be):
    # Decisions 122 and 129: no list in it, and still not "no list".
    ok("agents", "create", "helper", "--yes")
    connection = sqlite3.connect(db)
    connection.execute("PRAGMA user_version = 99")
    connection.commit()
    connection.close()
    for command in (("status",), ("tools",), ("agents", "list"), ("members", "list"),
                    ("agents", "enqueue", "helper", SUM)):  # fmt: skip
        code, out, err = cli(*command)
        assert code == EXIT_EXECUTION_FAILED and out == "", command
        assert "schema version 99" in err and "upgrade VANTHOR" in err
        if command != ("members", "list"):
            assert "has a members list can't be read, so nothing was started" in err
    # The brake, and the look at it, need no database.
    assert "Not stopped" in ok("stop", "--status")
    ok("stop")
    code, _out, err = cli("stop", "--clear")
    assert code == EXIT_EXECUTION_FAILED and "schema version 99" in err
    assert db.with_name("STOP").exists()


def test_the_check_waits_for_a_writer_as_every_reader_does_and_then_refuses(db, monkeypatch):
    # Decision 130: also in a workspace without a list, and also for a
    # command that opened no database before this slice (`stop --clear`).
    import threading

    from vanthor.memory.sqlite import SQLiteDatabase

    ok("agents", "create", "helper", "--yes")
    writer = sqlite3.connect(db, isolation_level=None, check_same_thread=False)
    writer.execute("BEGIN EXCLUSIVE")
    release = threading.Timer(0.4, lambda: writer.execute("COMMIT"))
    release.start()
    try:
        # Waited for the writer to finish.
        assert "Runs were not stopped" in ok("stop", "--clear")
    finally:
        release.join()
    writer.execute("BEGIN EXCLUSIVE")
    try:
        monkeypatch.setitem(SQLiteDatabase.__init__.__kwdefaults__, "busy_timeout_seconds", 0.05)
        code, out, err = cli("stop", "--clear")
        assert code == EXIT_EXECUTION_FAILED and out == ""
        assert "database is locked" in err and "so nothing was started" in err
        # The brake is not held back by it.
        ok("stop")
    finally:
        writer.execute("ROLLBACK")
        writer.close()


# ---------------------------------------------------------------- export and verify
def test_a_file_with_a_header_and_no_record_does_not_verify(db, out_dir):
    ok("agents", "create", "helper", "--yes")
    target = out_dir / "audit.jsonl"
    ok("audit", "export", "--to", str(target))
    header = target.read_bytes().split(b"\n")[0] + b"\n"
    alone = out_dir / "header-only.jsonl"
    alone.write_bytes(header)
    code, out, _err = cli("audit", "verify", str(alone))
    assert code == EXIT_EXECUTION_FAILED and out.startswith("EMPTY:")
    assert "no audit record" in out and "OK" not in out
    code, out, _err = cli("audit", "verify", str(alone), "--json")
    document = json.loads(out)
    assert code == EXIT_EXECUTION_FAILED
    assert (document["ok"], document["records"]) == (False, 0)
    assert document["problem"] == "the file holds no audit record"


def test_a_line_with_a_key_twice_or_a_key_no_export_has_is_refused(db, out_dir):
    for name in ("one", "two"):
        ok("agents", "create", name, "--yes")
    target = out_dir / "audit.jsonl"
    ok("audit", "export", "--to", str(target))
    (out_dir / "audit.jsonl.manifest.json").unlink()
    original = target.read_bytes()
    lines = original.split(b"\n")[:-1]

    def refused(new: list[bytes], words: str) -> None:
        target.write_bytes(b"\n".join(new) + b"\n")
        code, out, err = cli("audit", "verify", str(target))
        assert code == EXIT_EXECUTION_FAILED and out == "", words
        assert words in err and "Nothing was verified" in err
        assert "SECRET" not in err and "approved_by" not in err

    # A key no hash covers, added to a record: a reader would see it.
    record = json.loads(lines[1])
    extra = json.dumps({**record, "approved_by": "SECRET"}, separators=(",", ":")).encode()
    refused([lines[0], extra, lines[2]], "line 2 holds a key that a record of an export has not")
    # The same key twice: the hash is right for the last, a person may read the first.
    twice = lines[1][:-1] + b',"actor":' + json.dumps(record["actor"]).encode() + b"}"
    twice = twice.replace(b'"actor":"os:colt"', b'"actor":"os:SECRET"', 1)
    assert json.loads(twice) == record  # what a lenient reader would have verified
    refused([lines[0], twice, lines[2]], "line 2 names a key twice")
    # Inside a record's data too.
    nested = lines[2].replace(b'"data":{', b'"data":{"agent":"SECRET",', 1)
    assert json.loads(nested) == json.loads(lines[2])
    refused([lines[0], lines[1], nested], "line 3 names a key twice")
    # And in the header.
    header = json.loads(lines[0])
    more = json.dumps({**header, "note": "SECRET"}, separators=(",", ":")).encode()
    refused([more, *lines[1:]], "line 1 holds a key that the header of an export has not")
    refused([lines[0][:-1] + b',"workspace_id":"SECRET"}', *lines[1:]], "line 1 names a key twice")
    target.write_bytes(original)
    out = ok("audit", "verify", str(target))
    # What is under no hash is said.
    assert "The dates in the file's first line" in out and "no hash" in out
    assert shown("audit", "verify", str(target))["header_dates_covered"] is False


def test_a_header_date_that_was_edited_is_noticed_only_by_the_manifest(db, out_dir):
    ok("agents", "create", "helper", "--yes")
    target = out_dir / "audit.jsonl"
    ok("audit", "export", "--to", str(target))
    lines = target.read_bytes().split(b"\n")
    header = json.loads(lines[0])
    header["exported_at"] = "2020-01-01T00:00:00+00:00"
    target.write_bytes(b"\n".join([json.dumps(header, separators=(",", ":")).encode(), *lines[1:]]))
    code, out, _err = cli("audit", "verify", str(target))
    assert code == EXIT_EXECUTION_FAILED and "MISMATCH" in out
    assert "another time of export or another range than the file's header" in out
    (out_dir / "audit.jsonl.manifest.json").unlink()
    assert "OK: 1 audit record(s)" in ok("audit", "verify", str(target))


def test_a_byte_order_mark_is_said_and_the_records_are_still_checked(db, out_dir):
    ok("agents", "create", "helper", "--yes")
    target = out_dir / "audit.jsonl"
    ok("audit", "export", "--to", str(target))
    target.write_bytes(b"\xef\xbb\xbf" + target.read_bytes())
    code, out, _err = cli("audit", "verify", str(target))
    assert code == EXIT_EXECUTION_FAILED and "not byte for byte" in out
    assert "a UTF-8 byte order mark was put before its first character" in out
    (out_dir / "audit.jsonl.manifest.json").unlink()
    out = ok("audit", "verify", str(target))
    assert "OK: 1 audit record(s)" in out and "begins with a UTF-8 byte order mark" in out
    document = shown("audit", "verify", str(target))
    assert (document["bom"], document["crlf"]) == (True, False)


def test_an_export_whose_record_can_not_be_written_leaves_no_file(db, out_dir, monkeypatch):
    # Decision 128: no export without its record, as a report has none.
    from vanthor.core.errors import StorageError

    ok("agents", "create", "helper", "--yes")
    target = out_dir / "audit.jsonl"
    seen: list[bool] = []

    def fails(self, connection, scope, entry):
        # Both files are there when the record is about to be appended.
        seen.append(target.is_file() and (out_dir / "audit.jsonl.manifest.json").is_file())
        raise StorageError("the security database failed: disk full")

    with monkeypatch.context() as broken:
        broken.setattr(SQLiteSecurityStore, "_append", fails)
        code, out, err = cli("audit", "export", "--to", str(target))
    assert code == EXIT_EXECUTION_FAILED and out == "" and "disk full" in err
    assert seen == [True]
    assert list(out_dir.iterdir()) == []
    assert audit("audit.exported") == []
    # A file that was there before is never taken away by a refusal.
    target.write_bytes(b"mine")
    code, _out, err = cli("audit", "export", "--to", str(target))
    assert code == EXIT_EXECUTION_FAILED and target.read_bytes() == b"mine"


@pytest.mark.parametrize(
    "typed",
    [
        "20261211",
        "2026-12-11 09:30",
        "2026-W50",
        "2026-12",
        "2026-12-11T09",
        "11.12.2026",
        "20261211T093000",
        "today",
    ],
)
def test_a_time_that_is_neither_a_day_nor_a_full_time_is_refused(db, out_dir, typed):
    # Decision 131: `20261211` is ISO too, and would be read as midnight.
    ok("agents", "create", "helper", "--yes")
    for flag in ("--since", "--until"):
        code, out, err = cli("audit", "export", "--to", str(out_dir / "x.jsonl"), flag, typed)
        assert code == EXIT_USAGE and out == ""
        assert "takes a day (YYYY-MM-DD) or a full ISO time" in err
    assert list(out_dir.iterdir()) == []


@pytest.mark.parametrize(
    "typed",
    ["2999-12-11", "2999-12-11T09:30", "2999-12-11T09:30:00Z", "2999-12-11T09:30:00.5+01:00"],
)
def test_a_day_and_a_full_time_are_taken(db, out_dir, typed):
    ok("agents", "create", "helper", "--yes")
    assert "Exported 1 audit record(s)" in ok(
        "audit", "export", "--to", str(out_dir / "x.jsonl"), "--until", typed
    )


def test_an_account_a_directory_reports_with_its_domain_is_matched_whole(db, be):
    # Decision 133: sssd and Active Directory report `name@domain`.
    ok("members", "add", "colt@acme.example", "--role", "owner", "--yes")
    be("Colt@acme.example")
    ok("members", "add", "rita@acme.example", "--role", "requester", "--yes")
    be("Rita@ACME.example")
    assert shown("members", "list")["you"] == {"actor": "os:Rita@ACME.example", "role": "requester"}
    be("rita")  # the bare name is another account
    code, _out, err = cli("members", "list")
    assert code == EXIT_EXECUTION_FAILED and "os:rita is not on it" in err
    be("rita@other.example")
    code, _out, err = cli("members", "list")
    assert code == EXIT_EXECUTION_FAILED and "is not on it" in err
