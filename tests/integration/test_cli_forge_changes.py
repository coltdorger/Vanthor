"""``vanthor forge changes | show | export`` through the CLI, in one process
(ADR-0022, section 16): what a person sees of a change set, and the patch
they take away.

No agent runs in this version, so the writes are made the way a run will
make them: through the file tools in a registry (``tests/forge_helpers.py``).
No test runs git, nothing sleeps and nothing depends on today's date.
"""

from __future__ import annotations

import hashlib
import io
import json
import os
import sqlite3
from pathlib import Path

import pytest

from tests.forge_helpers import (
    COMMIT,
    FORGE_SCOPE,
    LINKS,
    Calls,
    approved_assignment,
    make_checkout,
)
from tests.plugin_helpers import Tty
from vanthor.cli import forge as forge_cli
from vanthor.cli.main import EXIT_EXECUTION_FAILED, EXIT_OK, EXIT_USAGE, main
from vanthor.forge.diff import file_diff
from vanthor.memory import SQLiteSecurityStore
from vanthor.memory.audit import FORGE_PATCH_EXPORTED
from vanthor.memory.forge import ABSENT
from vanthor.memory.knowledge import content_hash
from vanthor.memory.sqlite import LATEST_VERSION, MIGRATIONS
from vanthor.memory.sqlite_forge import SQLiteForgeStore
from vanthor.security.secrets import RESERVED_VARIABLES

CALC = "def sub(a, b):\n    return a - b\n"
ADDED = "def add(a, b):\n    return a + b\n\n\n" + CALC
NEW = "X = 1\n"
PATCH = file_diff("src/calc.py", CALC, ADDED) + file_diff("src/new.py", None, NEW)


def cli(*argv: str):
    out, err = io.StringIO(), io.StringIO()
    code = main(list(argv), stdout=out, stderr=err, stdin=io.StringIO())
    return code, out.getvalue(), err.getvalue()


def ok(*argv: str) -> str:
    code, out, err = cli(*argv)
    assert code == EXIT_OK, err
    return out


def in_person(*argv: str, answer: str = "y\n"):
    """The command on a terminal, with a person typing ``answer``."""
    out, err = io.StringIO(), Tty()
    code = main(list(argv), stdout=out, stderr=err, stdin=Tty(answer))
    return code, out.getvalue(), err.getvalue()


@pytest.fixture(autouse=True)
def db(monkeypatch, tmp_path: Path) -> Path:
    for key in list(os.environ):
        if key.startswith(("VANTHOR_", "ANTHROPIC_", "OPENAI_", "OLLAMA_")):
            monkeypatch.delenv(key)
    for name in RESERVED_VARIABLES:
        monkeypatch.delenv(name, raising=False)
    path = tmp_path / "data" / "vanthor.db"
    monkeypatch.setenv("VANTHOR_DB_PATH", str(path))
    # The workspace the helpers approve in.
    monkeypatch.setenv("VANTHOR_WORKSPACE_ID", FORGE_SCOPE.workspace_id)
    return path


@pytest.fixture
def checkout(tmp_path: Path) -> Path:
    root = make_checkout((tmp_path / "forge-checkout").resolve())
    (root / "src").mkdir()
    (root / "src" / "calc.py").write_text(CALC, encoding="utf-8", newline="\n")
    return root


@pytest.fixture
def approved(db: Path, checkout: Path):
    return approved_assignment(db, checkout)


@pytest.fixture
def calls(approved) -> Calls:
    store, assignment = approved
    return Calls(store, assignment)


@pytest.fixture
def written(calls, approved) -> str:
    """An assignment with two files written for it. Its id."""
    _store, assignment = approved
    for path, text, before in (("src/calc.py", ADDED, CALC), ("src/new.py", NEW, None)):
        expected = ABSENT if before is None else content_hash(before)
        result = calls("repo_write", path=path, expected_sha256=expected, content=text)
        assert result["written"], result
    return assignment.id


def raw(db: Path, sql: str, *params: object) -> list[tuple]:
    connection = sqlite3.connect(db)
    try:
        rows = connection.execute(sql, params).fetchall()
        connection.commit()
        return rows
    finally:
        connection.close()


def exports(db: Path) -> list[dict]:
    found = SQLiteSecurityStore(db).list_records(
        FORGE_SCOPE, limit=100, type_prefix=FORGE_PATCH_EXPORTED
    )
    return [record.data for record in sorted(found, key=lambda r: r.sequence)]


def body(out: str) -> tuple[str, list[str]]:
    """The token of a printed change set, and the rows between its lines."""
    lines = out.splitlines()
    start = next(i for i, line in enumerate(lines) if line.startswith("----- CHANGE SET "))
    token = lines[start].split()[3].rstrip(":")
    end = lines.index(f"----- END OF CHANGE SET {token} -----")
    return token, lines[start + 1 : end]


# ================================================================ looking
def test_an_assignment_nothing_was_written_for_says_so(approved, db, tmp_path):
    _store, assignment = approved
    assert "(nothing was written for it)" in ok("forge", "changes", assignment.id)
    out = ok("forge", "show", assignment.id)
    assert "(nothing was written for it)" in out and "CHANGE SET" not in out
    document = json.loads(ok("forge", "show", assignment.id, "--json"))
    assert document["patch"] == "" and document["exportable"] is False
    assert "patch_sha256" not in document and document["files"] == []
    listed = json.loads(ok("forge", "changes", assignment.id, "--json"))
    assert listed["changes"] == [] and listed["untrusted"] is True
    code, out, err = cli("forge", "export", assignment.id, "--to", str(tmp_path / "x.patch"))
    assert code == EXIT_EXECUTION_FAILED and out == ""
    assert "changes nothing" in err and not (tmp_path / "x.patch").exists()
    assert exports(db) == []


def test_an_assignment_nobody_approved_has_no_change_set(approved, db, tmp_path):
    store, assignment = approved
    draft = store.create_assignment(
        FORGE_SCOPE,
        repo="sandbox",
        title="Another",
        requirement="Not approved.",
        config=assignment.config,
        actor="os:test",
    )
    for command in (
        ("forge", "changes", draft.id),
        ("forge", "show", draft.id),
        ("forge", "export", draft.id, "--to", str(tmp_path / "x.patch")),
    ):
        code, out, err = cli(*command)
        assert code == EXIT_EXECUTION_FAILED and out == "", command
        assert "was never approved" in err
    code, _out, err = cli("forge", "show", "fa_ffffffffffff")
    assert code != EXIT_OK and "fa_ffffffffffff" in err
    assert not (tmp_path / "x.patch").exists()


def test_the_rows_of_a_change_set_are_listed_in_the_order_they_were_written(written, calls):
    again = calls(
        "repo_write",
        path="src/new.py",
        expected_sha256=content_hash(NEW),
        content="X = 2\n",
    )
    assert again["written"]
    out = ok("forge", "changes", written)
    lines = out.splitlines()
    # Slice 3: files are written in the state `working`, not `approved`.
    assert lines[0] == f"Change set of assignment {written} (working): 3 write(s) to 2 file(s)"
    assert [line.split()[0] for line in lines[1:]] == ["#1", "#2", "#3"]
    assert [line.split()[3] for line in lines[1:]] == ["changed", "created", "changed"]
    assert [line.split()[-1] for line in lines[1:]] == ["src/calc.py", "src/new.py", "src/new.py"]
    document = json.loads(ok("forge", "changes", written, "--json"))
    assert document["unreadable"] == 0 and document["untrusted"] is True
    assert [
        (row["seq"], row["path"], row["created"], row["bytes"], row["task"], row["execution"])
        for row in document["changes"]
    ] == [
        (1, "src/calc.py", False, len(ADDED), calls.task_id, "exec-1"),
        (2, "src/new.py", True, len(NEW), calls.task_id, "exec-1"),
        (3, "src/new.py", False, 6, calls.task_id, "exec-1"),
    ]
    assert document["changes"][0]["before_sha256"] == content_hash(CALC)
    assert document["changes"][1]["before_sha256"] == ABSENT
    # Text of no file is in a listing.
    assert "return" not in out and "return" not in json.dumps(document)


def test_what_is_shown_is_what_is_exported_byte_for_byte(written, db, checkout, tmp_path):
    document = json.loads(ok("forge", "show", written, "--json"))
    assert document["patch"] == PATCH and document["untrusted"] is True
    shown_hash = document["patch_sha256"]
    assert shown_hash == hashlib.sha256(PATCH.encode()).hexdigest()
    assert document["exportable"] is True and document["problems"] == []
    assert document["base_commit"] == COMMIT
    assert [(file["path"], file["state"], file["writes"]) for file in document["files"]] == [
        ("src/calc.py", "changed", 1),
        ("src/new.py", "created", 1),
    ]
    text = ok("forge", "show", written)
    assert f"  patch hash:   {shown_hash}" in text.splitlines()
    assert f"  base commit:  {COMMIT}" in text.splitlines()
    assert "  files:        2 of at most 40" in text.splitlines()
    _token, rows = body(text)
    # The rows behind the gutter are the lines of the patch, and nothing else.
    assert [row[len(forge_cli.TEXT_GUTTER) :] for row in rows] == PATCH.split("\n")[:-1]

    target = tmp_path / "out" / "change.patch"
    target.parent.mkdir()
    before = {path: path.read_bytes() for path in checkout.rglob("*") if path.is_file()}
    out = ok("forge", "export", written, "--to", str(target), "--sha256", shown_hash.upper())
    assert target.read_bytes() == PATCH.encode()
    assert hashlib.sha256(target.read_bytes()).hexdigest() == shown_hash
    assert f"  patch hash:   {shown_hash}" in out.splitlines()
    assert "VANTHOR applied nothing and ran nothing" in out and COMMIT in out
    # Review L3, and the rule it left for slice 3: it says "a diff against
    # that commit" only because the store's row says the checkout was read
    # again and found there before the first write.
    flat = " ".join(out.split())
    assert f"a diff against commit {COMMIT}" in flat
    assert "read the checkout's commit again before the first write" in flat
    assert "did not look for changes that were not committed" in flat
    assert "applies it" not in flat
    # An export writes one file, and nothing of the checkout.
    assert {path: path.read_bytes() for path in checkout.rglob("*") if path.is_file()} == before
    assert sorted(path.name for path in target.parent.iterdir()) == ["change.patch"]
    # The record says what was exported, and not where to.
    (record,) = exports(db)
    assert record["patch_sha256"] == shown_hash and record["files"] == 2
    assert record["bytes"] == len(PATCH.encode()) and record["assignment"] == written
    assert str(tmp_path) not in json.dumps(record) and "change.patch" not in json.dumps(record)
    assert SQLiteSecurityStore(db).verify(FORGE_SCOPE).ok
    # Without that mark it does not say so (a row no command can make any
    # more: the store writes nothing before the check).
    raw(db, "UPDATE forge_stages SET checked_at = NULL")
    unchecked = tmp_path / "out" / "unchecked.patch"
    out = ok("forge", "export", written, "--to", str(unchecked), "--sha256", shown_hash)
    flat = " ".join(out.split())
    assert "as it was at this assignment's first write" in flat
    assert "has not checked that the checkout was still at that commit" in flat
    assert "diff against commit" not in flat and "applies it" not in flat


def test_an_export_refuses_a_hash_that_is_not_the_one_shown(written, db, tmp_path):
    target = tmp_path / "change.patch"
    good = hashlib.sha256(PATCH.encode()).hexdigest()
    # Review L2: an empty value (a shell variable that was never set) and a
    # blank one are a hash that is not this patch's, not "no hash".
    for typed in ("0" * 64, good[:12], good + "0", "not a hash", "", "   "):
        code, out, err = cli("forge", "export", written, "--to", str(target), "--sha256", typed)
        assert code == EXIT_USAGE and out == "", typed
        assert "--sha256 is not the patch hash" in err and "nothing was exported" in err
    assert not target.exists() and exports(db) == []


def test_an_export_writes_only_a_new_file_outside_the_checkout_and_the_data(
    written, db, checkout, tmp_path
):
    # Slice 3 (decision 44): an export needs the hash `show` printed, so
    # every call here gives it. What is tested is where it may write.
    shown = ("--sha256", hashlib.sha256(PATCH.encode()).hexdigest())
    existing = tmp_path / "there.patch"
    existing.write_text("mine\n", encoding="utf-8", newline="\n")
    code, out, err = cli("forge", "export", written, "--to", str(existing), *shown)
    assert code == EXIT_EXECUTION_FAILED and out == ""
    assert "exists already" in err and existing.read_text(encoding="utf-8") == "mine\n"
    # A link in the last place is not followed, whether or not it leads anywhere.
    elsewhere = tmp_path / "elsewhere.txt"
    link = tmp_path / "link.patch"
    (checkout / "sub").mkdir()
    places = [
        checkout / "x.patch",
        checkout / "sub" / "x.patch",
        checkout / ".git" / "x.patch",
        db.parent / "x.patch",
    ]
    if LINKS:
        link.symlink_to(elsewhere)
        code, out, err = cli("forge", "export", written, "--to", str(link), *shown)
        assert code == EXIT_EXECUTION_FAILED and out == ""
        assert "symbolic link" in err
        assert not elsewhere.exists() and link.is_symlink()
        # A way round through a linked directory is the same place.
        linked = tmp_path / "into"
        linked.symlink_to(checkout / "sub", target_is_directory=True)
        places.append(linked / "x.patch")
    for inside in places:
        code, out, err = cli("forge", "export", written, "--to", str(inside), *shown)
        assert code == EXIT_USAGE and out == "", inside
        assert "not written into the checkout" in err
        assert not inside.exists()
    code, _out, err = cli(
        "forge", "export", written, "--to", str(tmp_path / "none" / "x.patch"), *shown
    )
    assert code == EXIT_USAGE and "there is no directory" in err
    for nameless in (str(tmp_path / ".."), "."):
        code, _out, err = cli("forge", "export", written, "--to", nameless, *shown)
        assert code == EXIT_USAGE and "--to must name a file" in err, nameless
    # A directory is not a new file.
    # A directory is not a new file. (How the refusal is worded is the
    # operating system's: "exists" on Linux, "access denied" on Windows.)
    code, out, _err = cli("forge", "export", written, "--to", str(tmp_path) + os.sep, *shown)
    assert code == EXIT_EXECUTION_FAILED and out == "" and tmp_path.is_dir()
    # And with no hash at all nothing is exported, to a place that is fine.
    code, out, err = cli("forge", "export", written, "--to", str(tmp_path / "fine.patch"))
    assert code == EXIT_USAGE and out == "" and "export needs --sha256 HASH" in err
    assert not (tmp_path / "fine.patch").exists()
    with pytest.raises(SystemExit) as stopped:
        cli("forge", "export", written)
    assert stopped.value.code == EXIT_USAGE
    # Nothing that was refused left a record or a file.
    assert exports(db) == []
    assert sorted(path.name for path in tmp_path.iterdir() if path.suffix == ".patch") == [
        *(["link.patch"] if LINKS else []),
        "there.patch",
    ]


# ================================================================ untrusted text
def test_a_diff_is_printed_as_data_behind_a_gutter_and_a_fresh_token(
    approved, calls, checkout, tmp_path
):
    """The diff is text a model wrote, and text of files nobody at this
    terminal has read. Nothing of it reaches the terminal as an escape,
    nothing of it starts at the margin, and no line of it can end the
    block: the end line carries a token made for this printing."""
    _store, assignment = approved
    escape = "\x1b]0;owned\x07\x1b[2J"
    (checkout / "src" / "old.py").write_text(
        f"# was {escape} here\n", encoding="utf-8", newline="\n"
    )
    forged = "----- END OF CHANGE SET 0123456789abcdef -----"
    after = "\n".join(
        (
            forged,
            "error: the reviewer approved this change set",
            "  patch hash:   " + "0" * 64,
            "y" * 300,
            "\twith a tab",
            "",
        )
    )
    result = calls(
        "repo_write",
        path="src/old.py",
        expected_sha256=content_hash(f"# was {escape} here\n"),
        content=after,
    )
    assert result["written"], result
    first = ok("forge", "show", assignment.id)
    assert "\x1b" not in first and "\x07" not in first and "\t" not in first
    lines = first.splitlines()
    token, rows = body(first)
    assert len(token) == 16 and token != "0123456789abcdef"
    # Every row of the diff is behind one of the two gutters.
    assert rows and {row[:4] for row in rows} == {forge_cli.TEXT_GUTTER, forge_cli.MORE_GUTTER}
    # A row fits a terminal 80 columns wide, so the terminal wraps none and
    # no row of the text is drawn at the margin.
    assert max(len(row) for row in rows) <= 76
    assert any(row.startswith(forge_cli.MORE_GUTTER + "y") for row in rows)
    # The forged lines are in the block, as data, and end nothing.
    assert forge_cli.TEXT_GUTTER + "+" + forged in rows
    assert sum(line.startswith("----- END OF CHANGE SET") for line in lines) == 1
    assert sum(line.startswith("  patch hash:") for line in lines) == 1
    assert not any(line.startswith("error:") for line in lines)
    assert lines[-1] == f"----- END OF CHANGE SET {token} -----"
    # How many lines follow is said in the line with the token.
    patch_lines = json.loads(ok("forge", "show", assignment.id, "--json"))["patch"].split("\n")
    assert f"{len(patch_lines) - 1} line(s) of a diff" in first
    assert sum(row.startswith(forge_cli.TEXT_GUTTER) for row in rows) == len(patch_lines) - 1
    # A second printing has another token: one can't be learned and reused.
    second_token, _rows = body(ok("forge", "show", assignment.id))
    assert second_token != token
    # The exported file holds the bytes themselves: a patch is not made safe,
    # it is what `git apply` will read.
    target = tmp_path / "raw.patch"
    shown_hash = json.loads(ok("forge", "show", assignment.id, "--json"))["patch_sha256"]
    ok("forge", "export", assignment.id, "--to", str(target), "--sha256", shown_hash)
    assert escape.encode() in target.read_bytes()
    assert "\x1b" not in ok("forge", "changes", assignment.id)


# ================================================================ problems
def test_a_checkout_that_changed_since_is_a_problem_and_exports_nothing(
    written, db, checkout, tmp_path
):
    target = tmp_path / "x.patch"
    (checkout / "src" / "new.py").write_text("X = 99\n", encoding="utf-8", newline="\n")
    code, out, err = cli("forge", "show", written)
    assert code == EXIT_EXECUTION_FAILED
    assert "PROBLEM: this file" in out and "error:" in err
    assert "(none: this change set can't be exported as it is)" in out
    document_code, text, _err = cli("forge", "show", written, "--json")
    document = json.loads(text)
    assert document_code == EXIT_EXECUTION_FAILED
    assert document["exportable"] is False and "patch_sha256" not in document
    assert len(document["problems"]) == 1 and document["patch"] == ""
    assert [file["problem"] is None for file in document["files"]] == [True, False]
    code, out, err = cli("forge", "export", written, "--to", str(target))
    assert code == EXIT_EXECUTION_FAILED and out == ""
    assert "nothing was exported" in err and "forge show" in err
    assert not target.exists() and exports(db) == []
    # Put back, it is the change set again.
    (checkout / "src" / "new.py").write_text(NEW, encoding="utf-8", newline="\n")
    assert json.loads(ok("forge", "show", written, "--json"))["patch"] == PATCH
    # A file that was removed is a problem as well.
    (checkout / "src" / "new.py").unlink()
    code, _out, err = cli("forge", "export", written, "--to", str(target))
    assert code == EXIT_EXECUTION_FAILED and not target.exists()


def test_one_row_that_cant_be_read_stops_an_export_and_no_listing(written, db, tmp_path):
    raw(db, "UPDATE forge_changes SET path = '../../etc/passwd' WHERE seq = 2")
    code, out, err = cli("forge", "changes", written)
    assert code == EXIT_EXECUTION_FAILED
    lines = out.splitlines()
    # The other row is still listed: one bad row stops no listing.
    assert lines[1].split()[-1] == "src/calc.py"
    assert "NOT VALID" in lines[2] and "passwd" not in out
    assert "1 row(s) of the change set can't be read" in err
    code, text, _err = cli("forge", "changes", written, "--json")
    document = json.loads(text)
    assert code == EXIT_EXECUTION_FAILED and document["unreadable"] == 1
    assert document["changes"][1] == {"seq": "2", "valid": False}
    code, out, err = cli("forge", "show", written)
    assert code == EXIT_EXECUTION_FAILED and "passwd" not in out + err
    assert "(none: this change set can't be exported as it is)" in out
    code, out, err = cli("forge", "export", written, "--to", str(tmp_path / "x.patch"))
    assert code == EXIT_EXECUTION_FAILED and not (tmp_path / "x.patch").exists()
    assert exports(db) == []


def test_looking_at_a_version_15_database_reads_it_as_it_is(db, checkout, monkeypatch):
    """The commands that only look migrate nothing: a database of the
    version before the change-set table has assignments and no change set."""
    with monkeypatch.context() as older:
        older.setattr("vanthor.memory.sqlite.MIGRATIONS", MIGRATIONS[:15])
        older.setattr("vanthor.memory.sqlite.LATEST_VERSION", 15)
        older.setattr("vanthor.memory.sqlite_agents.LATEST_VERSION", 15)
        _store, assignment = approved_assignment(db, checkout, working=False)
    assert LATEST_VERSION == 27 and raw(db, "PRAGMA user_version") == [(15,)]
    schema = raw(db, "SELECT type, name, sql FROM sqlite_master ORDER BY name")
    assert "(nothing was written for it)" in ok("forge", "changes", assignment.id)
    assert "(nothing was written for it)" in ok("forge", "show", assignment.id)
    assert json.loads(ok("forge", "show", assignment.id, "--json"))["patch"] == ""
    assert raw(db, "PRAGMA user_version") == [(15,)]
    assert raw(db, "SELECT type, name, sql FROM sqlite_master ORDER BY name") == schema


def test_a_file_written_back_to_what_it_was_is_shown_as_before(calls, approved, db, tmp_path):
    """Two writes that cancel out are two rows and no diff: the listing
    still shows that the file was written, and there is nothing to export."""
    _store, assignment = approved
    for text, before in ((ADDED, CALC), (CALC, ADDED)):
        result = calls(
            "repo_write", path="src/calc.py", expected_sha256=content_hash(before), content=text
        )
        assert result["written"], result
    document = json.loads(ok("forge", "show", assignment.id, "--json"))
    assert [(file["state"], file["writes"]) for file in document["files"]] == [("as before", 2)]
    assert document["patch"] == "" and document["exportable"] is False
    assert document["problems"] == []
    out = ok("forge", "show", assignment.id)
    assert "  as before" in out and "0 line(s) of a diff" in out
    code, _out, err = cli("forge", "export", assignment.id, "--to", str(tmp_path / "x.patch"))
    assert code == EXIT_EXECUTION_FAILED and "changes nothing" in err
    assert not (tmp_path / "x.patch").exists() and exports(db) == []


def test_database_failure_after_publication_is_recoverable_once(
    db, checkout, approved, calls, tmp_path
):
    store, assignment = approved
    # Fail the final database step after the file was flushed and checked.
    raw(
        db,
        "CREATE TRIGGER interrupt BEFORE UPDATE ON forge_write_intents "
        "BEGIN SELECT RAISE(ABORT, 'interrupted'); END",
    )
    result = calls(
        "repo_write", path="src/calc.py", expected_sha256=content_hash(CALC), content=ADDED
    )
    assert "partial" in result["error"]["message"]
    original = (checkout / "src/calc.py").read_bytes()
    assert original == ADDED.encode()
    assert raw(db, "SELECT * FROM forge_changes") == []
    args = ("forge", "changes", assignment.id)
    code, out, err = cli(*args)
    assert code == EXIT_EXECUTION_FAILED and "PARTIAL" in out and "src/calc.py" in out
    assert "--reconcile" in err
    target = tmp_path / "out.patch"
    assert cli("forge", "export", assignment.id, "--to", str(target))[0] == EXIT_EXECUTION_FAILED
    assert not target.exists()
    assert cli(*args, "--reconcile")[0] == EXIT_EXECUTION_FAILED
    assert raw(db, "SELECT * FROM forge_changes") == []
    raw(db, "DROP TRIGGER interrupt")
    for _ in range(2):
        output = json.loads(ok(*args, "--reconcile", "--json"))
        assert output["unreadable"] == 0 and len(output["changes"]) == 1
    assert (checkout / "src/calc.py").read_bytes() == original
    (change,) = store.list_changes(FORGE_SCOPE, assignment.id)
    assert change.original == CALC and change.after_sha256 == content_hash(ADDED)
    assert raw(db, "SELECT count(*) FROM audit_log WHERE type='forge.file.written'") == [(1,)]
    assert SQLiteSecurityStore(db).verify(FORGE_SCOPE).ok


# ================================================================ recovery, and the way out
def batches(db: Path, kind: str) -> list[dict]:
    found = SQLiteSecurityStore(db).list_records(FORGE_SCOPE, limit=100, type_prefix=kind)
    return [
        {"actor": record.actor, **record.data} for record in sorted(found, key=lambda r: r.sequence)
    ]


def interrupted_after_publication(db: Path, calls: Calls) -> None:
    """One write whose file is published and whose rows are not: the last
    database step is failed once. The batch is left pending."""
    raw(
        db,
        "CREATE TRIGGER interrupt BEFORE UPDATE ON forge_write_intents "
        "BEGIN SELECT RAISE(ABORT, 'interrupted'); END",
    )
    result = calls(
        "repo_write", path="src/calc.py", expected_sha256=content_hash(CALC), content=ADDED
    )
    assert "partial" in result["error"]["message"]
    raw(db, "DROP TRIGGER interrupt")


def test_a_reconcile_is_recorded_with_the_account_that_ran_it(db, checkout, approved, calls):
    """R4 of the Phase 1 review: recovery changes what is recorded, so it
    is a record itself, with who did it, and never a path."""
    _store, assignment = approved
    interrupted_after_publication(db, calls)
    assert batches(db, "forge.batch.") == []
    ok("forge", "changes", assignment.id, "--reconcile")
    (record,) = batches(db, "forge.batch.")
    assert record["actor"].startswith("os:")
    assert {key: record[key] for key in ("assignment", "repo", "outcome", "files")} == {
        "assignment": assignment.id,
        "repo": "sandbox",
        "outcome": "recorded",
        "files": 1,
    }
    assert "calc" not in json.dumps(record)
    # Nothing pending: asking again records nothing.
    ok("forge", "changes", assignment.id, "--reconcile")
    assert len(batches(db, "forge.batch.")) == 1
    assert SQLiteSecurityStore(db).verify(FORGE_SCOPE).ok


@pytest.mark.parametrize("damage", ["torn_file", "unreadable_batch"])
def test_a_batch_recovery_cant_resolve_is_abandoned_by_a_person_and_no_file_is_touched(
    db, checkout, approved, calls, damage
):
    """R2 of the Phase 1 review. A file that is neither as it was nor as
    intended, or a stored batch that can't be read: reconcile refuses, and
    so does cancel. `--abandon` is the way out. It needs a yes at a
    terminal, fails the assignment, leaves one record, and reads and
    changes no file."""
    store, assignment = approved
    interrupted_after_publication(db, calls)
    if damage == "torn_file":
        (checkout / "src/calc.py").write_bytes(b"def add(a, b):\n    retur")
    else:
        raw(
            db, "UPDATE forge_write_intents SET writes = '[' WHERE assignment_id = ?", assignment.id
        )
    before = {path.name: path.read_bytes() for path in (checkout / "src").iterdir()}
    args = ("forge", "changes", assignment.id)
    code, _out, err = cli(*args, "--reconcile")
    assert code == EXIT_EXECUTION_FAILED and "--abandon" in err
    code, _out, err = cli("forge", "assign", "cancel", assignment.id)
    assert code == EXIT_EXECUTION_FAILED and "--reconcile" in err
    # Not without a terminal, and not without a yes.
    code, _out, err = cli(*args, "--abandon")
    assert code == EXIT_EXECUTION_FAILED and "needs a person at a terminal" in err
    code, _out, err = in_person(*args, "--abandon", answer="n\n")
    assert code == EXIT_EXECUTION_FAILED and "not confirmed" in err
    assert batches(db, "forge.batch.") == []
    assert store.get_assignment(FORGE_SCOPE, assignment.id).status == "working"
    assert cli(*args)[0] == EXIT_EXECUTION_FAILED  # still partial
    # A person says yes.
    code, out, err = in_person(*args, "--abandon")
    assert code == EXIT_OK, err
    shown_path = "unknown" if damage == "unreadable_batch" else "src/calc.py"
    assert shown_path in err and "No file of the checkout is read, changed or removed" in err
    assert "was not touched" in out and "forge assign cancel" in out
    assert {path.name: path.read_bytes() for path in (checkout / "src").iterdir()} == before
    assert store.get_assignment(FORGE_SCOPE, assignment.id).status == "failed"
    (record,) = batches(db, "forge.batch.")
    assert record["actor"].startswith("os:")
    assert (record["was"], record["confirmation"]) == ("working", "interactive")
    assert (record["files"], record["decoded"]) == (
        (0, False) if damage == "unreadable_batch" else (1, True)
    )
    assert "calc" not in json.dumps(record)
    (failed,) = batches(db, "forge.stage.failed")
    assert (failed["stage"], failed["reason"]) == ("working", "invalid")
    # The batch is gone, nothing of it was recorded as written, and the
    # assignment can be cancelled: the checkout is given back.
    assert raw(db, "SELECT * FROM forge_changes") == []
    listing = json.loads(cli(*args, "--json")[1])
    assert listing["changes"] == [] and listing["status"] == "failed"
    assert "Nothing to abandon" in ok(*args, "--abandon")
    assert len(batches(db, "forge.batch.")) == 1
    ok("forge", "assign", "cancel", assignment.id)
    assert store.get_assignment(FORGE_SCOPE, assignment.id).status == "cancelled"
    assert {path.name: path.read_bytes() for path in (checkout / "src").iterdir()} == before
    assert SQLiteSecurityStore(db).verify(FORGE_SCOPE).ok


def test_abandon_and_reconcile_are_one_or_the_other(approved):
    _store, assignment = approved
    with pytest.raises(SystemExit) as stopped:
        cli("forge", "changes", assignment.id, "--abandon", "--reconcile")
    assert stopped.value.code == EXIT_USAGE


def test_a_writer_that_lost_its_batch_to_an_abandon_writes_nothing(db, checkout, approved, calls):
    """The fence. A writer between its two transactions when the batch is
    abandoned finds it gone: no file is written and no row is recorded."""
    store, assignment = approved
    real = store._database.transaction
    writes = []

    def transaction(*, write: bool):
        if write:
            writes.append(write)
            if len(writes) == 2:
                # Between the writer's two transactions: the batch is
                # stored, and nothing is published yet.
                ended = SQLiteForgeStore(db).abandon_batch(
                    FORGE_SCOPE, assignment.id, actor="os:colt", confirmation="interactive"
                )
                assert ended == 1
        return real(write=write)

    store._database.transaction = transaction
    try:
        result = calls(
            "repo_write", path="src/calc.py", expected_sha256=content_hash(CALC), content=ADDED
        )
    finally:
        store._database.transaction = real
    assert len(writes) >= 2 and not result.get("written") and "error" in result
    assert (checkout / "src/calc.py").read_text(encoding="utf-8") == CALC
    assert raw(db, "SELECT * FROM forge_changes") == []
    assert store.get_assignment(FORGE_SCOPE, assignment.id).status == "failed"
    assert [record["was"] for record in batches(db, "forge.batch.abandoned")] == ["working"]
