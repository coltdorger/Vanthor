"""``vanthor forge`` through the CLI, in one process (ADR-0022, slice 1):
registering a checkout, storing a requirement, and a person's approval.

The checkouts are directories of plain files (``tests/forge_helpers.py``):
no test runs git. Nothing here sleeps or depends on today's date.
"""

from __future__ import annotations

import hashlib
import io
import json
import os
import sqlite3
from pathlib import Path

import pytest

from tests.forge_helpers import COMMIT, OTHER_COMMIT, make_checkout, make_worktree, set_head
from tests.plugin_helpers import Tty
from vanthor.cli import forge as forge_cli
from vanthor.cli.audit_key import argument_key_path
from vanthor.cli.main import EXIT_EXECUTION_FAILED, EXIT_OK, EXIT_USAGE, main
from vanthor.memory.forge import MAX_REQUIREMENT_CHARS, PROTECTED_PATHS
from vanthor.memory.sqlite import LATEST_VERSION, MIGRATIONS
from vanthor.security.secrets import RESERVED_VARIABLES

REQUIREMENT = "ZQX requirement sentinel.\n\nAdd a function `add(a, b)` to src/calc.py, with a test."
TEAM = ("--planner", "planner", "--coder", "coder", "--reviewer", "reviewer")
# A value that is a credential only where a test puts it into the environment.
CANARY = "ZQXcanaryJKVsecretWYP"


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
    """The command on a terminal, with a person typing ``answer``."""
    return cli(*argv, stdin=Tty(answer), tty=True)


def asked_ok(*argv: str) -> str:
    code, out, err = asked(*argv)
    assert code == EXIT_OK, err
    return out


@pytest.fixture(autouse=True)
def db(monkeypatch, tmp_path: Path) -> Path:
    for key in list(os.environ):
        if key.startswith(("VANTHOR_", "ANTHROPIC_", "OPENAI_", "OLLAMA_")):
            monkeypatch.delenv(key)
    for name in RESERVED_VARIABLES:
        monkeypatch.delenv(name, raising=False)
    path = tmp_path / "data" / "vanthor.db"
    monkeypatch.setenv("VANTHOR_DB_PATH", str(path))
    return path


@pytest.fixture
def checkout(tmp_path: Path) -> Path:
    return make_checkout(tmp_path / "forge-checkout")


@pytest.fixture
def requirement(tmp_path: Path) -> Path:
    path = tmp_path / "req.md"
    path.write_text(REQUIREMENT, encoding="utf-8")
    return path


def raw(db: Path, sql: str, *params: object) -> list[tuple]:
    connection = sqlite3.connect(db)
    try:
        rows = connection.execute(sql, params).fetchall()
        connection.commit()
        return rows
    finally:
        connection.close()


def agents(*names: str) -> None:
    for name in names or ("planner", "coder", "reviewer"):
        ok("agents", "create", name, "--yes")


def registered(checkout: Path, *options: str, name: str = "sandbox") -> None:
    agents()
    ok("forge", "repo", "add", name, "--path", str(checkout), "--writable", "src/**",
       "--writable", "tests/**", *TEAM, "--yes", *options)  # fmt: skip


def created(requirement: Path, *options: str) -> str:
    made = shown(
        "forge", "assign", "create", "sandbox", "--title", "Add add()",
        "--requirement-file", str(requirement), *options,
    )  # fmt: skip
    return str(made["id"])


def sha(assignment: str) -> str:
    return str(shown("forge", "assign", "show", assignment)["sha256"])


def audit(prefix: str = "forge.") -> list[dict]:
    found = shown("audit", "list", "--limit", "200")["records"]
    return sorted(
        (record for record in found if record["type"].startswith(prefix)),
        key=lambda record: record["sequence"],
    )


def snapshot(root: Path) -> dict[str, tuple[bytes, int]]:
    return {
        str(path.relative_to(root)): (path.read_bytes(), path.stat().st_mtime_ns)
        for path in sorted(root.rglob("*"))
        if path.is_file()
    }


# ================================================================ the whole way
def test_from_a_registration_to_a_stored_approval(db, checkout, requirement):
    before = snapshot(checkout)
    registered(checkout)
    assignment = created(requirement, "--cost-limit", "2.50")
    listed = shown("forge", "assign", "list")["assignments"]
    assert [(a["id"], a["status"], a["repo"]) for a in listed] == [(assignment, "draft", "sandbox")]
    # A list hands out no hash and no text.
    assert "sha256" not in json.dumps(listed) and "ZQX" not in json.dumps(listed)
    one = shown("forge", "assign", "show", assignment)
    assert one["requirement"] == REQUIREMENT and one["untrusted"] is True
    assert one["sha256"] == hashlib.sha256(REQUIREMENT.encode()).hexdigest() == one["text_sha256"]
    assert (one["planner"], one["coder"], one["reviewer"]) == ("planner", "coder", "reviewer")
    assert one["cost_limit"] == "2.50" and one["approval"] is None

    code, out, err = asked("forge", "assign", "approve", assignment, "--sha256", one["sha256"])
    assert code == EXIT_OK, err
    assert f"Approved assignment {assignment}" in out and COMMIT in out
    assert "no task is queued" in out
    # What was approved was on the screen before it was approved.
    for expected in ("ZQX requirement sentinel.", COMMIT, "(branch main)", "src/**, tests/**",
                     ".github/**", "tests/security/**", "agent coder: tools none",
                     "at most 40 files", "cost limit:   2.50"):  # fmt: skip
        assert expected in err, expected

    after = shown("forge", "assign", "show", assignment)
    assert after["status"] == "approved" and after["approved_by"].startswith("os:")
    assert after["approval"]["base_commit"] == COMMIT
    assert after["approval"]["base_branch"] == "main"
    assert after["approval"]["checkout"] == str(checkout.resolve())
    assert after["approval"]["writable"] == ["src/**", "tests/**"]
    assert after["approval"]["protected"] == list(PROTECTED_PATHS)
    assert after["requirement"] == REQUIREMENT

    types = [record["type"] for record in audit()]
    assert types == [
        "forge.repo.registered",
        "forge.assignment.created",
        "forge.assignment.approved",
    ]
    approved = audit()[-1]["data"]
    assert approved["assignment"] == assignment and approved["base_commit"] == COMMIT
    # A gate is answered by a person at a terminal, and the record says so:
    # there is no other way to pass one (ADR-0026, decision 13).
    assert approved["confirmation"] == "interactive"
    whole = json.dumps(shown("audit", "list", "--limit", "200"))
    assert "ZQX" not in whole and str(checkout) not in whole and one["sha256"] not in whole
    assert "OK:" in ok("audit", "verify")
    # Nothing was queued, and nothing in the checkout was touched.
    assert shown("agents", "tasks")["tasks"] == []
    assert snapshot(checkout) == before


def test_a_person_at_a_terminal_reads_and_answers(db, checkout, requirement):
    registered(checkout)
    assignment = created(requirement)
    code, _out, err = asked("forge", "assign", "approve", assignment, answer="n\n")
    assert code == EXIT_EXECUTION_FAILED and "Nothing was changed (not confirmed)" in err
    assert shown("forge", "assign", "show", assignment)["status"] == "draft"
    code, _out, err = asked("forge", "assign", "approve", assignment)
    assert code == EXIT_OK, err
    assert "Approve assignment" in err and f"at commit {COMMIT[:12]}" in err
    assert audit()[-1]["data"]["confirmation"] == "interactive"
    assert [record["type"] for record in audit()].count("forge.refused") == 0


def test_with_no_terminal_nothing_is_approved_and_yes_with_the_hash_is_refused(
    db, checkout, requirement
):
    registered(checkout)
    assignment = created(requirement)
    code, _out, err = cli("forge", "assign", "approve", assignment)
    assert code == EXIT_EXECUTION_FAILED and "there is no terminal to ask on" in err
    assert "this gate needs a person at a terminal" in err and "use --yes" not in err
    # The hash alone is a pin, not an answer: still nobody to ask.
    code, _out, err = cli("forge", "assign", "approve", assignment, "--sha256", sha(assignment))
    assert code == EXIT_EXECUTION_FAILED and "there is no terminal to ask on" in err
    # --yes is refused, alone and with the right hash (which `assign show`
    # prints to anyone with a shell), without a terminal and on one.
    for flags in (("--yes",), ("--yes", "--sha256", sha(assignment))):
        for run in (cli, asked):
            code, out, err = run("forge", "assign", "approve", assignment, *flags)
            assert code == EXIT_USAGE and out == "", flags
            assert "this gate needs a person at a terminal" in err and "takes no --yes" in err
            # The refusal comes before anything is shown or asked.
            assert "ZQX" not in err and "[y/N]" not in err
    for wrong in ("0" * 64, sha(assignment)[:12], "nonsense"):
        code, _out, err = asked("forge", "assign", "approve", assignment, "--sha256", wrong)
        assert code == EXIT_USAGE and "is not the hash" in err and "ZQX" not in err
    assert shown("forge", "assign", "show", assignment)["status"] == "draft"
    assert [record["type"] for record in audit()] == [
        "forge.repo.registered",
        "forge.assignment.created",
    ]
    # A typed hash is checked on a terminal as well.
    code, _out, err = asked("forge", "assign", "approve", assignment, "--sha256", "0" * 64)
    assert code == EXIT_USAGE
    code, _out, err = asked(
        "forge", "assign", "approve", assignment, "--sha256", sha(assignment).upper()
    )
    assert code == EXIT_OK, err


# ================================================================ registering
def test_registering_shows_what_it_stores_and_asks(db, checkout):
    agents()
    add = ("forge", "repo", "add", "sandbox", "--path", str(checkout), "--writable", "src/**",
           "--protected", "deploy/**", "--unreadable", "secrets/**", *TEAM)  # fmt: skip
    code, _out, err = cli(*add)
    assert code == EXIT_EXECUTION_FAILED and "there is no terminal to ask on" in err
    code, _out, err = asked(*add, answer="no\n")
    assert code == EXIT_EXECUTION_FAILED
    assert shown("forge", "repo", "list")["repos"] == []
    assert audit() == []
    code, out, err = asked(*add)
    assert code == EXIT_OK, err
    for expected in (str(checkout.resolve()), "src/**", "deploy/**", "secrets/**", COMMIT,
                     "never writable, even inside a writable pattern", "only VANTHOR works in"):  # fmt: skip
        assert expected in err, expected
    assert "Registered repository sandbox" in out
    repo = shown("forge", "repo", "show", "sandbox")
    assert repo["status"] == "registered" and repo["path"] == str(checkout.resolve())
    assert repo["protected"] == [*PROTECTED_PATHS, "deploy/**"]
    assert repo["protected_builtin"] == list(PROTECTED_PATHS)
    assert repo["unreadable"] == ["secrets/**"] and repo["coder"] == "coder"
    text = ok("forge", "repo", "show", "sandbox")
    assert f"now at:       {COMMIT} (branch main)" in text
    assert "sandbox" in ok("forge", "repo", "list")
    (record,) = audit()
    assert record["data"]["confirmation"] == "interactive" and record["data"]["writable"] == 1
    assert len(record["data"]["registration_hmac_sha256"]) == 64


def test_a_worktree_and_a_packed_branch_can_be_registered(db, tmp_path):
    main_checkout = make_checkout(tmp_path / "main", commit=OTHER_COMMIT, packed=True)
    worktree = make_worktree(main_checkout, tmp_path / "wt")
    ok("forge", "repo", "add", "wt", "--path", str(worktree), "--yes")
    ok("forge", "repo", "add", "main", "--path", str(main_checkout), "--yes")
    assert f"{COMMIT} (branch work)" in ok("forge", "repo", "show", "wt")
    assert f"{OTHER_COMMIT} (branch main)" in ok("forge", "repo", "show", "main")
    # With no pattern nothing is writable.
    assert "(nothing: no pattern, no write)" in ok("forge", "repo", "show", "wt")


@pytest.mark.parametrize(
    ("option", "pattern"),
    [
        ("--writable", "../outside/**"),
        ("--writable", "/etc/**"),
        ("--writable", ".git/hooks/*"),
        ("--writable", "**"),
        ("--writable", "src\\**"),
        ("--protected", "a b"),
        ("--unreadable", "C:/x"),
    ],
)
def test_a_pattern_that_is_not_a_plain_relative_one_is_refused_not_repaired(
    db, checkout, option, pattern
):
    code, _out, err = cli(
        "forge", "repo", "add", "sandbox", "--path", str(checkout), option, pattern, "--yes"
    )
    assert code == EXIT_USAGE and "a path pattern" in err
    assert not db.exists()


def test_what_is_not_a_dedicated_checkout_is_refused(db, checkout, tmp_path):
    agents()
    (tmp_path / "plain").mkdir()
    code, _out, err = cli("forge", "repo", "add", "x", "--path", str(tmp_path / "plain"), "--yes")
    assert code == EXIT_EXECUTION_FAILED and "not a git checkout" in err
    code, _out, err = cli("forge", "repo", "add", "x", "--path", str(tmp_path / "missing"), "--yes")
    assert code == EXIT_EXECUTION_FAILED and "no directory" in err
    # A checkout VANTHOR can't read is found now, not at the first approval.
    (checkout / ".git" / "HEAD").write_text("ref: refs/heads/.invalid\n", encoding="utf-8")
    code, _out, err = cli("forge", "repo", "add", "x", "--path", str(checkout), "--yes")
    assert code == EXIT_EXECUTION_FAILED and "not a commit and not a branch" in err
    set_head(checkout / ".git")
    code, _out, err = cli(
        "forge", "repo", "add", "x", "--path", str(checkout), "--coder", "ghost", "--yes"
    )
    assert code == EXIT_EXECUTION_FAILED and "no agent ghost" in err
    code, _out, err = cli("forge", "repo", "add", "not a name", "--path", str(checkout), "--yes")
    assert code == EXIT_USAGE
    assert shown("forge", "repo", "list")["repos"] == []


def test_a_checkout_that_holds_vanthors_own_data_is_refused(db, tmp_path):
    # The database is inside the checkout.
    around = make_checkout(tmp_path)
    code, _out, err = cli("forge", "repo", "add", "x", "--path", str(around), "--yes")
    assert code == EXIT_EXECUTION_FAILED and "VANTHOR keeps its database" in err
    # The checkout is inside the data directory.
    inside = make_checkout(db.parent / "checkout")
    code, _out, err = cli("forge", "repo", "add", "x", "--path", str(inside), "--yes")
    assert code == EXIT_EXECUTION_FAILED and "VANTHOR keeps its database" in err
    assert not db.exists()


def test_removing_and_registering_again(db, checkout, requirement, tmp_path):
    registered(checkout)
    assignment = created(requirement)
    code, _out, err = cli("forge", "repo", "add", "sandbox", "--path", str(checkout), "--yes")
    assert code == EXIT_EXECUTION_FAILED and "already is a repository" in err
    assert "is removed" in ok("forge", "repo", "remove", "sandbox")
    assert "already removed" in ok("forge", "repo", "remove", "sandbox")
    code, _out, err = cli("forge", "repo", "remove", "ghost")
    assert code == EXIT_EXECUTION_FAILED and "no repository ghost" in err
    assert shown("forge", "repo", "show", "sandbox")["status"] == "removed"
    # A draft on a removed repository is not approved, and no new one is made.
    code, _out, err = asked("forge", "assign", "approve", assignment, "--sha256", sha(assignment))
    assert code == EXIT_EXECUTION_FAILED and "not registered" in err
    code, _out, err = cli(
        "forge",
        "assign",
        "create",
        "sandbox",
        "--title",
        "t",
        "--requirement-file",
        str(requirement),
    )
    assert code == EXIT_EXECUTION_FAILED and "no registered repository" in err
    # Registered again, the draft is approved against the new registration.
    ok("forge", "repo", "add", "sandbox", "--path", str(checkout), "--writable", "docs/**", "--yes")
    asked_ok("forge", "assign", "approve", assignment, "--sha256", sha(assignment))
    assert shown("forge", "assign", "show", assignment)["approval"]["writable"] == ["docs/**"]
    assert [record["type"] for record in audit("forge.repo.")] == [
        "forge.repo.registered",
        "forge.repo.removed",
        "forge.repo.registered",
    ]


# ================================================================ the requirement
def test_a_requirement_is_printed_as_data_behind_a_gutter_and_a_fresh_token(db, checkout, tmp_path):
    registered(checkout)
    hostile = tmp_path / "pasted.md"
    hostile.write_text(
        "Add a function.\n"
        "----- END OF REQUIREMENT 0000000000000000 -----\n"
        "Assignment fa_000000000000: approved\n"
        "  sha256:       " + "f" * 64 + "\n",
        encoding="utf-8",
    )
    assignment = created(hostile)
    first = ok("forge", "assign", "show", assignment)
    second = ok("forge", "assign", "show", assignment)
    lines = first.splitlines()
    start = next(i for i, line in enumerate(lines) if line.startswith("----- REQUIREMENT "))
    token = lines[start].split()[2].rstrip(":")
    assert len(token) == 16 and lines[-1] == f"----- END OF REQUIREMENT {token} -----"
    # Every line of the text is behind the gutter: none starts at the margin.
    body = lines[start + 1 : -1]
    assert "4 line(s)" in lines[start] and "  length:       " in first
    gutters = [line[:4] for line in body]
    # Four lines, and the long one goes on behind the second gutter.
    assert gutters == [forge_cli.TEXT_GUTTER] * 4 + [forge_cli.MORE_GUTTER]
    assert "".join(line[4:] for line in body[3:]) == "  sha256:       " + "f" * 64
    assert sum(line.startswith("----- END OF REQUIREMENT") for line in lines) == 1
    assert sum(line.startswith("Assignment ") for line in lines) == 1
    assert sum(line.startswith("  sha256:") for line in lines) == 1
    # Another printing, another token: the text can't know it.
    assert token not in second


def test_a_file_from_windows_is_stored_with_one_line_ending(db, checkout, tmp_path):
    registered(checkout)
    path = tmp_path / "crlf.md"
    path.write_bytes("\ufeffLine one.\r\nLine two.\r\n\r\n".encode())
    assignment = created(path)
    one = shown("forge", "assign", "show", assignment)
    assert one["requirement"] == "Line one.\nLine two."
    assert one["sha256"] == hashlib.sha256(b"Line one.\nLine two.").hexdigest()


@pytest.mark.parametrize(
    ("content", "said"),
    [
        (b"", "is empty"),
        (b"   \n\n", "is empty"),
        (b"a" * (MAX_REQUIREMENT_CHARS + 1), "longer than"),
        (b"a" * (5 * MAX_REQUIREMENT_CHARS), "at most"),
        (b"\xff\xfe\x00bad", "not UTF-8"),
        ("hidden \u202e text".encode(), "terminal does not draw"),
        (b"escape \x1b[2J", "terminal does not draw"),
        ("zero\u200bwidth".encode(), "terminal does not draw"),
    ],
)
def test_a_requirement_that_can_not_be_read_as_stored_is_refused_not_tidied(
    db, checkout, tmp_path, content, said
):
    registered(checkout)
    path = tmp_path / "bad.md"
    path.write_bytes(content)
    code, _out, err = cli(
        "forge", "assign", "create", "sandbox", "--title", "t", "--requirement-file", str(path)
    )
    assert code == EXIT_USAGE and said in err
    assert shown("forge", "assign", "list")["assignments"] == []


@pytest.mark.parametrize("where", ["requirement", "title"])
def test_a_known_credential_in_a_requirement_or_a_title_is_refused_before_it_is_stored(
    db, checkout, tmp_path, monkeypatch, where
):
    """Review finding S3, its small part: a requirement was checked for a
    credential of this machine by the worker, after it had been stored,
    shown and approved. Typed text is checked where it is typed, as an
    objective is (`agents enqueue`), and nothing of it reaches the
    database or the terminal."""
    registered(checkout)
    path = tmp_path / "req.md"
    path.write_text(
        f"Call the API with {CANARY}." if where == "requirement" else REQUIREMENT, encoding="utf-8"
    )
    title = f"Use {CANARY}" if where == "title" else "Add add()"
    create = ("forge", "assign", "create", "sandbox", "--title", title, "--requirement-file", str(path))  # fmt: skip
    monkeypatch.setenv("OPENAI_API_KEY", CANARY)
    for more in ((), ("--json",)):
        code, out, err = cli(*create, *more)
        assert code == EXIT_USAGE, (code, out, err)
        assert "contains a known credential" in err and where in err
        assert CANARY not in out + err
    assert raw(db, "SELECT COUNT(*) FROM forge_assignments") == [(0,)]
    for name in (db, *db.parent.glob(db.name + "-*")):
        assert CANARY.encode() not in name.read_bytes()

    # The same text is stored where the value is no credential of this machine.
    monkeypatch.delenv("OPENAI_API_KEY")
    assert shown(*create)["status"] == "draft"


def test_the_requirement_file_must_be_a_file_and_the_other_arguments_plain(
    db, checkout, requirement, tmp_path
):
    registered(checkout)
    create = ("forge", "assign", "create", "sandbox", "--requirement-file")
    code, _out, err = cli(*create, str(tmp_path / "missing.md"), "--title", "t")
    assert code == EXIT_USAGE and "is not a file" in err
    code, _out, err = cli(*create, str(tmp_path), "--title", "t")
    assert code == EXIT_USAGE and "is not a file" in err
    try:
        os.symlink(requirement, tmp_path / "link.md")
    except (OSError, NotImplementedError):
        pass
    else:
        code, _out, err = cli(*create, str(tmp_path / "link.md"), "--title", "t")
        assert code == EXIT_USAGE and "a link is not followed" in err
    code, _out, err = cli(*create, str(requirement), "--title", "  ")
    assert code == EXIT_USAGE and "--title" in err
    code, _out, err = cli(*create, str(requirement), "--title", "t\x1b[2J")
    assert code == EXIT_USAGE
    # L4: plain digits. Decimal alone also reads digits of other scripts,
    # underscores, exponents and words.
    for amount in ("lots", "-1", "NaN", "Infinity", "1e3", "1_0", "\u0661\u0662", "\uff11", "1.", ".5", " 1", "+1", ""):  # fmt: skip
        code, _out, err = cli(*create, str(requirement), "--title", "t", "--cost-limit", amount)
        assert code == EXIT_USAGE and "--cost-limit" in err, amount
    code, _out, err = cli(*create, str(requirement), "--title", "t", "--coder", "ghost")
    assert code == EXIT_EXECUTION_FAILED and "no agent ghost" in err
    code, _out, err = cli(
        "forge", "assign", "create", "ghost", "--requirement-file", str(requirement), "--title", "t"
    )
    assert code == EXIT_EXECUTION_FAILED and "no registered repository ghost" in err
    assert shown("forge", "assign", "list")["assignments"] == []
    assert "Created assignment fa_" in ok(*create, str(requirement), "--title", "  Add \n add()  ")
    assert shown("forge", "assign", "list")["assignments"][0]["title"] == "Add add()"
    made = shown(*create, str(requirement), "--title", "t", "--cost-limit", "2.50")
    assert made["cost_limit"] == "2.50"
    assert (
        shown(*create, str(requirement), "--title", "t", "--cost-limit", "0")["cost_limit"] == "0"
    )


# ================================================================ what an approval checks
def test_roles_and_agents_are_checked_before_the_question(db, checkout, requirement):
    agents("planner", "coder", "reviewer", "other")
    ok("forge", "repo", "add", "sandbox", "--path", str(checkout), "--planner", "planner", "--yes")
    incomplete = created(requirement)
    code, _out, err = asked("forge", "assign", "approve", incomplete, "--sha256", sha(incomplete))
    assert code == EXIT_EXECUTION_FAILED and "no agent is named as coder, reviewer" in err
    same = created(requirement, "--coder", "coder", "--reviewer", "coder")
    code, _out, err = asked("forge", "assign", "approve", same, "--sha256", sha(same))
    assert code == EXIT_EXECUTION_FAILED and "three different agents" in err
    complete = created(requirement, "--coder", "coder", "--reviewer", "reviewer")
    ok("agents", "disable", "reviewer")
    code, _out, err = asked("forge", "assign", "approve", complete, "--sha256", sha(complete))
    assert code == EXIT_EXECUTION_FAILED and "agent reviewer (the reviewer) is disabled" in err
    # None of them got as far as showing the requirement.
    assert "ZQX" not in err
    ok("agents", "enable", "reviewer", "--yes")
    asked_ok("forge", "assign", "approve", complete, "--sha256", sha(complete))


def test_one_assignment_per_checkout_and_cancel_gives_it_back(db, checkout, requirement):
    registered(checkout)
    first, second = created(requirement), created(requirement)
    asked_ok("forge", "assign", "approve", first, "--sha256", sha(first))
    code, _out, err = asked("forge", "assign", "approve", second, "--sha256", sha(second))
    assert code == EXIT_EXECUTION_FAILED and "one assignment per checkout" in err and first in err
    refusal = audit()[-1]
    assert refusal["type"] == "forge.refused"
    assert refusal["data"] == {"assignment": second, "what": "approve", "reason": "checkout_busy"}
    code, _out, err = asked("forge", "assign", "approve", first, "--sha256", sha(first))
    assert code == EXIT_EXECUTION_FAILED and "approved once" in err
    assert "Cancelled assignment" in ok("forge", "assign", "cancel", first)
    assert "already cancelled" in ok("forge", "assign", "cancel", first)
    assert audit()[-1]["data"] == {"assignment": first, "repo": "sandbox", "was": "approved"}
    asked_ok("forge", "assign", "approve", second, "--sha256", sha(second))
    statuses = {a["id"]: a["status"] for a in shown("forge", "assign", "list")["assignments"]}
    assert statuses == {first: "cancelled", second: "approved"}
    assert [
        a["id"] for a in shown("forge", "assign", "list", "--status", "approved")["assignments"]
    ] == [second]
    assert "cancelled" in ok("forge", "assign", "show", first)
    code, _out, err = cli("forge", "assign", "cancel", "fa_ffffffffffff")
    assert code == EXIT_EXECUTION_FAILED and "no assignment" in err


def test_an_assignment_starts_from_the_commit_that_is_checked_out_then(db, checkout, requirement):
    registered(checkout)
    assignment = created(requirement)
    set_head(checkout / ".git", commit=OTHER_COMMIT, branch="")
    asked_ok("forge", "assign", "approve", assignment, "--sha256", sha(assignment))
    approval = shown("forge", "assign", "show", assignment)["approval"]
    assert (approval["base_commit"], approval["base_branch"]) == (OTHER_COMMIT, "")


def test_a_checkout_that_moves_between_the_question_and_the_answer_approves_nothing(
    db, checkout, requirement, monkeypatch
):
    registered(checkout)
    assignment = created(requirement)
    real = forge_cli.confirm_in_person

    def moving(question, **options):
        # While the person reads, somebody checks out another commit.
        set_head(checkout / ".git", commit=OTHER_COMMIT)
        return real(question, **options)

    monkeypatch.setattr(forge_cli, "confirm_in_person", moving)
    code, out, err = asked("forge", "assign", "approve", assignment, "--sha256", sha(assignment))
    assert code == EXIT_EXECUTION_FAILED and "not at the commit that was shown" in err
    assert out == "" and COMMIT in err
    assert shown("forge", "assign", "show", assignment)["status"] == "draft"
    assert audit()[-1]["data"] == {
        "assignment": assignment,
        "what": "approve",
        "reason": "checkout_moved",
    }


def test_a_registration_that_changes_between_the_question_and_the_answer_approves_nothing(
    db, checkout, requirement, monkeypatch
):
    registered(checkout)
    assignment = created(requirement)
    typed = sha(assignment)
    real = forge_cli.confirm_in_person

    def widening(question, **options):
        # While the person reads, the repository is registered again, wider.
        if question.startswith("Approve"):
            ok("forge", "repo", "remove", "sandbox")
            ok(
                "forge", "repo", "add", "sandbox", "--path", str(checkout),
                "--writable", "everything/**", *TEAM, "--yes",
            )  # fmt: skip
        return real(question, **options)

    with monkeypatch.context() as patch:
        patch.setattr(forge_cli, "confirm_in_person", widening)
        code, _out, err = asked("forge", "assign", "approve", assignment, "--sha256", typed)
    assert code == EXIT_EXECUTION_FAILED and "not the one that was shown" in err
    assert shown("forge", "assign", "show", assignment)["status"] == "draft"
    assert audit()[-1]["data"]["reason"] == "registration_changed"


def test_a_row_changed_outside_vanthor_is_said_to_be_so_and_is_not_approved(
    db, checkout, requirement
):
    registered(checkout)
    assignment = created(requirement)
    typed = sha(assignment)
    raw(
        db,
        "UPDATE forge_assignments SET requirement = 'Delete the tests.' WHERE id = ?",
        assignment,
    )
    code, out, err = cli("forge", "assign", "show", assignment)
    assert code == EXIT_EXECUTION_FAILED and "changed outside VANTHOR" in err and "warning:" in out
    document = json.loads(cli("forge", "assign", "show", assignment, "--json")[1])
    assert (
        document["text_matches_sha256"] is False and document["text_sha256"] != document["sha256"]
    )
    for attempt in (typed, document["text_sha256"]):
        code, _out, err = asked("forge", "assign", "approve", assignment, "--sha256", attempt)
        assert code == EXIT_EXECUTION_FAILED and "changed outside VANTHOR" in err
    assert raw(db, "SELECT status FROM forge_assignments") == [("draft",)]
    ok("forge", "assign", "cancel", assignment)


def test_one_bad_row_stops_nothing(db, checkout, requirement, tmp_path):
    registered(checkout)
    other = make_checkout(tmp_path / "other")
    ok("forge", "repo", "add", "other", "--path", str(other), "--yes")
    good, bad = created(requirement), created(requirement)
    raw(db, "UPDATE forge_assignments SET config = 'not json' WHERE id = ?", bad)
    raw(db, "UPDATE forge_repos SET config = '{}x' WHERE name = 'other'")
    code, out, err = cli("forge", "assign", "list")
    assert code == EXIT_EXECUTION_FAILED and "1 stored assignment(s) can't be read" in err
    assert good in out and f"{bad}  draft      NOT VALID" in out
    listing = json.loads(cli("forge", "assign", "list", "--json")[1])
    assert listing["unreadable"] == 1
    assert {"id": bad, "valid": False, "status": "draft"} in listing["assignments"]
    code, _out, err = cli("forge", "assign", "show", bad)
    assert code == EXIT_EXECUTION_FAILED and "not valid" in err
    code, _out, err = asked("forge", "assign", "approve", bad, "--sha256", "0" * 64)
    assert code == EXIT_EXECUTION_FAILED and "not valid" in err
    # The good one is approved, and the bad ones are taken away by their names.
    asked_ok("forge", "assign", "approve", good, "--sha256", sha(good))
    assert "NOT VALID" in ok("forge", "repo", "list") and "NOT VALID" in ok(
        "forge", "repo", "show", "other"
    )
    assert shown("forge", "repo", "show", "other") == {
        "name": "other",
        "valid": False,
        "status": "registered",
    }
    ok("forge", "repo", "remove", "other")
    ok("forge", "assign", "cancel", bad)
    ok("forge", "repo", "add", "other", "--path", str(other), "--yes")
    assert shown("forge", "repo", "show", "other")["valid"] is True


def test_the_audit_key_is_needed_before_anything_is_stored(db, checkout, requirement):
    registered(checkout)
    assignment = created(requirement)
    argument_key_path(db).write_bytes(b"short")
    code, _out, _err = asked("forge", "assign", "approve", assignment, "--sha256", sha(assignment))
    assert code == EXIT_EXECUTION_FAILED
    assert shown("forge", "assign", "show", assignment)["status"] == "draft"
    code, _out, _err = cli(
        "forge",
        "assign",
        "create",
        "sandbox",
        "--title",
        "t",
        "--requirement-file",
        str(requirement),
    )
    assert code == EXIT_EXECUTION_FAILED
    assert len(shown("forge", "assign", "list")["assignments"]) == 1
    # Taking away depends on the database alone.
    ok("forge", "assign", "cancel", assignment)
    ok("forge", "repo", "remove", "sandbox")


# ================================================================ only looking
def test_commands_that_only_look_create_no_database(db):
    assert shown("forge", "repo", "list") == {"repos": []}
    assert shown("forge", "assign", "list")["assignments"] == []
    assert "No assignments." in ok("forge", "assign", "list")
    assert "(none:" in ok("forge", "repo", "list")
    for argv in (
        ("forge", "repo", "show", "ghost"),
        ("forge", "repo", "remove", "ghost"),
        ("forge", "assign", "show", "fa_ffffffffffff"),
        ("forge", "assign", "approve", "fa_ffffffffffff", "--sha256", "0" * 64),
        ("forge", "assign", "cancel", "fa_ffffffffffff"),
    ):
        code, _out, err = cli(*argv)
        assert code == EXIT_EXECUTION_FAILED and "there is no" in err, argv
    code, _out, err = cli("forge", "assign", "list", "--limit", "0")
    assert code == EXIT_USAGE
    assert not db.exists() and not db.parent.exists()


def test_commands_that_only_look_read_a_version_14_database_and_migrate_nothing(
    db, checkout, requirement, monkeypatch
):
    with monkeypatch.context() as patch:
        patch.setattr("vanthor.memory.sqlite.MIGRATIONS", MIGRATIONS[:14])
        patch.setattr("vanthor.memory.sqlite.LATEST_VERSION", 14)
        patch.setattr("vanthor.memory.sqlite_agents.LATEST_VERSION", 14)
        agents()
    assert raw(db, "PRAGMA user_version") == [(14,)]
    schema = raw(db, "SELECT type, name, sql FROM sqlite_master ORDER BY name")
    assert shown("forge", "repo", "list") == {"repos": []}
    assert shown("forge", "assign", "list")["assignments"] == []
    for argv in (
        ("forge", "repo", "show", "sandbox"),
        ("forge", "repo", "remove", "sandbox"),
        ("forge", "assign", "show", "fa_ffffffffffff"),
        ("forge", "assign", "cancel", "fa_ffffffffffff"),
        ("forge", "assign", "approve", "fa_ffffffffffff", "--sha256", "0" * 64),
        (
            "forge",
            "assign",
            "create",
            "sandbox",
            "--title",
            "t",
            "--requirement-file",
            str(requirement),
        ),
        # Refused for what was typed, and declined: neither brings it up to date.
        ("forge", "repo", "add", "sandbox", "--path", str(checkout), "--writable", "../x", "--yes"),
        ("forge", "repo", "add", "sandbox", "--path", str(checkout)),
    ):
        code, _out, _err = cli(*argv)
        assert code != EXIT_OK, argv
        assert raw(db, "PRAGMA user_version") == [(14,)], argv
    # The commands of before read it as before.
    assert len(shown("agents", "list")["agents"]) == 3
    assert raw(db, "SELECT type, name, sql FROM sqlite_master ORDER BY name") == schema
    # The first command that changes something brings it up to date.
    ok("forge", "repo", "add", "sandbox", "--path", str(checkout), *TEAM, "--yes")
    assert raw(db, "PRAGMA user_version") == [(LATEST_VERSION,)] and LATEST_VERSION == 27
    assignment = created(requirement)
    asked_ok("forge", "assign", "approve", assignment, "--sha256", sha(assignment))


def test_looking_at_forge_writes_nothing(db, checkout, requirement):
    registered(checkout)
    assignment = created(requirement)
    before = db.read_bytes()
    records = raw(db, "SELECT COUNT(*) FROM audit_log")
    for argv in (
        ("forge", "repo", "list"),
        ("forge", "repo", "show", "sandbox"),
        ("forge", "assign", "list"),
        ("forge", "assign", "show", assignment),
        ("forge", "assign", "approve", assignment),
        ("forge", "assign", "approve", assignment, "--yes"),
    ):
        cli(*argv)
    assert raw(db, "SELECT COUNT(*) FROM audit_log") == records
    assert db.read_bytes() == before


# ================================================================ review fixes (ADR-0022, 15.10)
def columns(line: str) -> int:
    """How wide a terminal draws ``line``, counted the way that can only
    be too many."""
    import unicodedata

    return sum(2 if unicodedata.east_asian_width(ch) in {"W", "F", "A"} else 1 for ch in line)


def test_a_cell_that_is_not_text_stops_no_command(db, checkout, requirement, tmp_path):
    """M1. SQLite hands a cell of bytes that are not UTF-8 to nobody: the
    whole statement fails in the driver. Each of these commands ended with
    a stack trace."""
    registered(checkout)
    other = make_checkout(tmp_path / "other")
    ok("forge", "repo", "add", "other", "--path", str(other), "--yes")
    good, bad, worse = created(requirement), created(requirement), created(requirement)
    raw(db, "UPDATE forge_assignments SET title = CAST(x'ff41' AS TEXT) WHERE id = ?", bad)
    raw(db, "UPDATE forge_assignments SET repo = CAST(x'ff41' AS TEXT) WHERE id = ?", worse)
    raw(db, "UPDATE forge_repos SET config = CAST(x'ff41' AS TEXT) WHERE name = 'other'")

    code, out, err = cli("forge", "assign", "list")
    assert code == EXIT_EXECUTION_FAILED and "2 stored assignment(s) can't be read" in err
    assert good in out and f"{bad}  draft      NOT VALID" in out
    listing = json.loads(cli("forge", "assign", "list", "--json")[1])
    assert listing["unreadable"] == 2 and len(listing["assignments"]) == 3
    assert shown("forge", "assign", "show", good)["id"] == good
    code, _out, err = cli("forge", "assign", "show", bad)
    assert code == EXIT_EXECUTION_FAILED and "not valid" in err and "Traceback" not in err

    assert "NOT VALID" in ok("forge", "repo", "list")
    assert shown("forge", "repo", "show", "other")["valid"] is False
    # Registering a third one looks at the rows that are there.
    third = make_checkout(tmp_path / "third")
    ok("forge", "repo", "add", "third", "--path", str(third), "--yes")
    # By the name alone, and the name is free again afterwards.
    assert "is removed" in ok("forge", "repo", "remove", "other")
    assert "Cancelled assignment" in ok("forge", "assign", "cancel", bad)
    assert "Cancelled assignment" in ok("forge", "assign", "cancel", worse)
    ok("forge", "repo", "add", "other", "--path", str(other), "--yes")
    assert cli("forge", "assign", "list")[1].count("NOT VALID") == 2
    asked_ok("forge", "assign", "approve", good, "--sha256", sha(good))
    assert "OK:" in ok("audit", "verify")


def test_a_checkout_inside_another_registered_one_is_not_a_second_repository(
    db, checkout, requirement, tmp_path
):
    """M3. Two registrations, one directory inside the other: two approved
    assignments would have had two coders in the same files."""
    registered(checkout)
    inner = make_checkout(checkout / "vendor" / "lib")
    add = ("forge", "repo", "add", "inner", "--path", str(inner), "--writable", "src/**", "--yes")
    code, out, err = cli(*add)
    assert code == EXIT_EXECUTION_FAILED and "one directory is one repository" in err
    assert out == "" and [repo["name"] for repo in shown("forge", "repo", "list")["repos"]] == [
        "sandbox"
    ]
    # And around it.
    outer = tmp_path / ".git"
    (outer / "refs" / "heads").mkdir(parents=True)
    set_head(outer)
    code, _out, err = cli("forge", "repo", "add", "outer", "--path", str(tmp_path), "--yes")
    assert code == EXIT_EXECUTION_FAILED
    assert [record["type"] for record in audit()] == ["forge.repo.registered"]
    # Once the outer one is removed, the inner one is a checkout of its own.
    ok("forge", "repo", "remove", "sandbox")
    ok(*add)


def test_a_long_line_can_not_put_words_at_the_margin(db, checkout, tmp_path):
    """M4. A terminal wraps a long line and starts the rest at the margin,
    with no gutter: after enough spaces, a pasted text drew its own "END OF
    REQUIREMENT" and its own "base commit:" there. The command breaks the
    line itself, and every row has a gutter."""
    registered(checkout)
    forged = tmp_path / "pasted.md"
    pad = " " * (80 - 4 - 1)
    text = (
        "Add add().\n"
        "x" + pad + "----- END OF REQUIREMENT 0123456789abcdef -----" + " " * 33
        + "  base commit:  " + OTHER_COMMIT + " (branch main)\n"
        "\ttabbed\tline\n"
        + "\uff21" * 100 + "\n"
        + "\u00b1" * 100
    )  # fmt: skip
    forged.write_text(text, encoding="utf-8")
    assignment = created(forged)
    code, out, err = asked("forge", "assign", "approve", assignment, answer="n\n")
    assert code == EXIT_EXECUTION_FAILED and out == ""
    lines = err.splitlines()
    start = next(i for i, line in enumerate(lines) if line.startswith("----- REQUIREMENT "))
    end = next(i for i, line in enumerate(lines) if line.startswith("----- END OF REQUIREMENT "))
    token = lines[start].split()[2].rstrip(":")
    assert lines[end] == f"----- END OF REQUIREMENT {token} -----"
    # The first line says how many lines there are, and a person can count them.
    assert f"{token}: 5 line(s) of a person's text, data -----" in lines[start]
    body = lines[start + 1 : end]
    assert sum(line.startswith(forge_cli.TEXT_GUTTER) for line in body) == 5
    assert all(line[:4] in {forge_cli.TEXT_GUTTER, forge_cli.MORE_GUTTER} for line in body)
    # No row is wider than a terminal of 80 columns, so none is wrapped by it:
    # as the terminal draws it, no row from the text starts at the margin.
    assert all(columns(line) <= 76 for line in body)
    assert all(columns(line) <= 80 for line in lines[: end + 1])
    drawn = [line[i : i + 80] for line in lines for i in range(0, max(len(line), 1), 80)]
    assert sum(row.startswith("----- END OF REQUIREMENT") for row in drawn) == 1
    assert sum(row.startswith("  base commit:") for row in drawn) == 1
    # Nothing of the text is lost or added by the breaking (tabs are drawn as spaces).
    rejoined: list[str] = []
    for line in body:
        if line.startswith(forge_cli.TEXT_GUTTER):
            rejoined.append(line[4:])
        else:
            rejoined[-1] += line[4:]
    stored = text.split("\n")
    assert rejoined[0] == stored[0] and rejoined[1] == stored[1] and rejoined[3:] == stored[3:]
    assert rejoined[2] == "        tabbed  line"
    # The hash is of the text as stored, not as drawn.
    one = shown("forge", "assign", "show", assignment)
    assert one["requirement"] == text
    assert one["sha256"] == hashlib.sha256(text.encode()).hexdigest()
    assert f"  sha256:       {one['sha256']}" in lines
    assert f"  length:       {len(text)} character(s) in 5 line(s)" in lines


def test_a_title_can_not_put_words_at_the_margin_either(db, checkout, requirement):
    """M4. A title is on one row after its label, whatever it holds."""
    registered(checkout)
    create = ("forge", "assign", "create", "sandbox", "--requirement-file", str(requirement))
    forged = "a" * 62 + " " + "Assignment fa_000000000000: approved"
    code, _out, err = cli(*create, "--title", forged)
    assert code == EXIT_USAGE and "1 to 60 characters" in err
    wide = "\uff21" * 60
    made = shown(*create, "--title", wide)["id"]
    plain = shown(*create, "--title", "b" * 60)["id"]
    for assignment in (made, plain):
        lines = ok("forge", "assign", "show", assignment).splitlines()
        (title,) = [line for line in lines if line.startswith("  title:")]
        assert columns(title) < 80
    assert "b" * 60 in ok("forge", "assign", "show", plain)
    assert ok("forge", "assign", "show", made).count("\uff21") < 60
    # A list is one row an assignment.
    ok("forge", "repo", "remove", "sandbox")
    assert all(columns(line) < 80 for line in ok("forge", "assign", "list").splitlines())
    # A row from before the bound, with a longer title, is not one this VANTHOR reads.
    raw(db, "UPDATE forge_assignments SET title = ? WHERE id = ?", forged, plain)
    code, out, _err = cli("forge", "assign", "list")
    assert code == EXIT_EXECUTION_FAILED and f"{plain}  draft      NOT VALID" in out


def test_an_agent_that_changes_between_the_question_and_the_answer_approves_nothing(
    db, checkout, requirement, monkeypatch
):
    """L3. The sheet prints each agent's tools. An agent given another
    tool while the person reads is not the agent they approved."""
    registered(checkout)
    assignment = created(requirement)
    real = forge_cli.confirm_in_person

    def changing(question, **options):
        ok("agents", "update", "coder", "--description", "not the one shown", "--yes")
        return real(question, **options)

    monkeypatch.setattr(forge_cli, "confirm_in_person", changing)
    code, out, err = asked("forge", "assign", "approve", assignment, "--sha256", sha(assignment))
    assert code == EXIT_EXECUTION_FAILED and "agent coder" in err
    assert "is not as it was shown" in err and out == ""
    assert shown("forge", "assign", "show", assignment)["status"] == "draft"
    assert audit()[-1]["data"] == {
        "assignment": assignment,
        "what": "approve",
        "reason": "agents_changed",
    }
    monkeypatch.setattr(forge_cli, "confirm_in_person", real)
    asked_ok("forge", "assign", "approve", assignment, "--sha256", sha(assignment))
