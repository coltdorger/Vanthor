"""Invariants of workspaces as tenants (ADR-0024, section 9; 9.5 is what was built).

A role is a recorded rule for honest use and not a security boundary, and
these tests don't pretend otherwise. What they hold is that the rule is in
one place and can't be passed by through a mistake of ours: every command is
classified, one function checks, only a person's command changes a list, no
model and no tool can see one, and nothing this slice added deletes or
changes an audit record.
"""

from __future__ import annotations

import argparse
import ast
import inspect
import re
import textwrap
from pathlib import Path

import vanthor
from vanthor.cli import main as main_cli
from vanthor.cli import members as members_cli
from vanthor.cli import outfile, report
from vanthor.cli.main import build_parser
from vanthor.memory import sqlite_forge, sqlite_members, sqlite_proposals, sqlite_security
from vanthor.memory.members import MAY, NEEDS, ROLES, may

SRC = Path(vanthor.__file__).parent


def sources() -> dict[str, str]:
    return {
        path.relative_to(SRC).as_posix(): path.read_text(encoding="utf-8")
        for path in sorted(SRC.rglob("*.py"))
    }


def leaves(parser: argparse.ArgumentParser, path: tuple[str, ...] = ()) -> set[tuple[str, ...]]:
    """Every command a person can type, without its arguments."""
    subs = [a for a in parser._actions if isinstance(a, argparse._SubParsersAction)]
    if not subs:
        return {path}
    found: set[tuple[str, ...]] = set()
    for sub in subs:
        if not sub.required:
            found.add(path)  # `vanthor chat` is a command, and has subcommands
        for name, child in sub.choices.items():
            found |= leaves(child, (*path, name))
    return found


def calls_of(text: str, name: str) -> int:
    return sum(
        isinstance(node, ast.Call)
        and (
            (isinstance(node.func, ast.Name) and node.func.id == name)
            or (isinstance(node.func, ast.Attribute) and node.func.attr == name)
        )
        for node in ast.walk(ast.parse(textwrap.dedent(text)))
    )


# ================================================================ every command
def test_every_command_a_person_can_type_is_classified_and_nothing_else_is():
    typed = leaves(build_parser())
    assert typed - set(members_cli.NEEDS) == set(), "a command with no line in NEEDS"
    assert set(members_cli.NEEDS) - typed == set(), "a line in NEEDS for no command"
    assert set(members_cli.NEEDS.values()) <= set(NEEDS)


def test_a_command_that_is_not_classified_needs_an_owner():
    assert members_cli.UNCLASSIFIED == "admin"
    unknown = argparse.Namespace(command="something-new", action="do")
    assert members_cli.needed(unknown) == "admin"
    assert [role for role in ROLES if may(role, members_cli.needed(unknown))] == ["owner"]


def test_the_parser_gives_every_command_the_words_the_check_reads():
    # `command_of` must find the same words for each leaf that the table is
    # keyed by, from the namespace argparse really builds.
    parser = build_parser()
    for words in sorted(leaves(parser)):
        current: argparse.ArgumentParser = parser
        namespace = argparse.Namespace()
        for word in words:
            (sub,) = [a for a in current._actions if isinstance(a, argparse._SubParsersAction)]
            setattr(namespace, sub.dest, word)
            current = sub.choices[word]
        assert members_cli.command_of(namespace) == words


def test_only_the_forms_that_only_look_need_less_than_their_command():
    def need(*words: str, **flags: object) -> str:
        names = ("command", "action")
        return members_cli.needed(
            argparse.Namespace(**dict(zip(names, words, strict=False)), **flags)
        )

    assert need("agents", "prune", apply=True) == "admin"
    assert need("agents", "prune", apply=False) == "read"
    assert (need("stop", status=False, clear=False), need("stop", status=True)) == (
        "decide",
        "read",
    )
    assert need("stop", status=False, clear=True) == "decide"
    assert need("policy", "providers", mode="any") == "admin"
    assert need("policy", "providers", mode="local-only") == "admin"
    assert need("policy", "providers", mode="show") == "read"
    assert need("audit", "retention", days=30, clear=False) == "admin"
    assert need("audit", "retention", days=None, clear=True) == "admin"
    assert need("audit", "retention", days=None, clear=False) == "read"

    # Recovery after an interrupted write decides what is recorded (R4 of
    # the Phase 1 review): an auditor or a requester lists, and does not
    # reconcile or abandon.
    def changes(**flags: object) -> str:
        return members_cli.needed(
            argparse.Namespace(command="forge", forge_group="changes", **flags)
        )

    assert changes(reconcile=False, abandon=False) == "read"
    assert changes(reconcile=True, abandon=False) == "decide"
    assert changes(reconcile=False, abandon=True) == "decide"
    assert not may("auditor", "decide") and not may("requester", "decide")
    assert may("operator", "decide") and may("owner", "decide")
    # A file is verified with no database: nothing of a workspace is asked.
    assert need("audit", "verify", file="x.jsonl") == "open"
    assert need("audit", "verify", file=None) == "read"
    # The other way round (decision 123): a run that continues a stored
    # session needs more than a run that starts one, and the conversation is
    # an owner's, because both read and rewrite text no account is recorded for.
    assert need("run", session=None, resume=False) == "request"
    assert need("run", session="ses_1", resume=False) == "admin"
    assert need("run", session=None, resume=True) == "admin"
    assert need("run", session="", resume=False) == "admin"  # typed, and empty
    assert members_cli.NEEDS[("chat",)] == "admin"
    assert need("chat", None) == "admin"
    assert need("chat", "eval") == "request"  # sends nothing of the memory or a session
    # Nothing else is open.
    assert [words for words, value in members_cli.NEEDS.items() if value == "open"] == []


def test_what_changes_or_decides_is_never_open_to_an_auditor_or_to_a_requester_alone():
    changing = {need for need in NEEDS if need in {"request", "decide", "work", "admin"}}
    assert all("auditor" not in MAY[need] for need in changing)
    for words, need in members_cli.NEEDS.items():
        if words[-1] in {"approve", "accept", "push", "fix", "retry", "cancel"}:
            assert need == "decide", words
        if words[:1] in {("members",), ("policy",), ("plugins",), ("secrets",)} and words[
            -1
        ] not in {"list", "show"}:
            assert need == "admin", words


# ================================================================ one check
def test_one_function_checks_and_main_calls_it_before_anything_is_dispatched():
    text = inspect.getsource(main_cli.main)
    assert text.count("members_cli.check(") == 1
    assert text.index("members_cli.check(") < text.index("_dispatch(")
    assert "members_cli.forget()" in text
    callers = {name for name, source in sources().items() if "members_cli.check(" in source}
    assert callers == {"cli/main.py"}
    # The check itself opens nothing that writes unless it refuses.
    check = inspect.getsource(members_cli.check)
    assert "open_store" not in check and "put_member" not in check
    assert check.index("clear_role_in_force()") < check.index("needed(args)")


def test_the_role_in_force_is_set_by_the_check_and_by_nothing_else():
    setters = {name for name, source in sources().items() if calls_of(source, "set_role_in_force")}
    assert setters == {"cli/members.py"}
    assert calls_of(inspect.getsource(members_cli), "set_role_in_force") == 1
    # One function adds the role, and it is the one function that appends.
    assert calls_of(inspect.getsource(sqlite_security), "_with_role") == 1
    assert "_with_role(scope, entry)" in inspect.getsource(sqlite_security.append_record)


# ================================================================ who changes a list
def test_only_a_persons_command_changes_a_members_list_or_a_rule():
    writers = {"put_member", "remove_member", "set_four_eyes", "set_audit_keep_days"}
    using: dict[str, set[str]] = {}
    for name, source in sources().items():
        if name == "memory/sqlite_members.py":
            continue
        found = {writer for writer in writers if calls_of(source, writer)}
        if found:
            using[name] = found
    assert using == {
        "cli/members.py": {"put_member", "remove_member", "set_four_eyes"},
        "cli/audit.py": {"set_audit_keep_days"},
    }
    # And each of them asks, under the write lock, whether the actor may.
    for writer in writers:
        assert "_may_change(found, actor, scope)" in inspect.getsource(
            getattr(sqlite_members, writer)
        ), writer


def test_no_model_tool_or_runtime_can_read_or_change_a_list():
    for name, source in sources().items():
        package = name.split("/")[0]
        if package in {"cli", "memory"}:
            continue
        for word in (
            "memory.members",
            "sqlite_members",
            "workspace_members",
            "workspace_rules",
            "four_eyes",
            "role_in_force",
        ):
            assert word not in source, (name, word)
    # No tool is handed one either: nothing of it is in a tool's context.
    assert "member" not in (SRC / "tools" / "base.py").read_text(encoding="utf-8").lower()


def test_the_two_tables_are_written_by_one_module():
    for name, source in sources().items():
        if name in {"memory/sqlite_members.py", "memory/sqlite.py"}:
            continue
        for table in ("workspace_members", "workspace_rules"):
            assert table not in source, (name, table)
    text = inspect.getsource(sqlite_members)
    statements = re.findall(r"\b(DELETE FROM|UPDATE|INSERT INTO)\s+(workspace_\w+|\w+_log)", text)
    assert sorted(set(statements)) == [
        ("DELETE FROM", "workspace_members"),
        ("INSERT INTO", "workspace_members"),
        ("INSERT INTO", "workspace_rules"),
    ]


# ================================================================ four eyes
def test_the_four_eyes_rule_is_compared_in_the_write_that_approves():
    forge = inspect.getsource(sqlite_forge)
    assert calls_of(forge, "_held_to_four_eyes") == 4
    for method in ("_approve", "_approve_plan", "_start_push", "_start_fix"):
        body = inspect.getsource(getattr(sqlite_forge.SQLiteForgeStore, method))
        assert calls_of(body, "_held_to_four_eyes") == 1, method
        # Before the first write of the step.
        assert body.index("_held_to_four_eyes(") < body.index("connection.execute(")
    held = inspect.getsource(sqlite_forge._held_to_four_eyes)
    assert "four_eyes(connection, scope)" in held and "same_account(" in held
    accept = inspect.getsource(sqlite_proposals.SQLiteProposalStore.accept)
    assert "four_eyes(connection, scope)" in accept
    assert accept.index("four_eyes(connection, scope)") < accept.index("store_document(")
    # A refusal by the rule is recorded after the write that refused was
    # undone, in a write of its own (decision 124), as Forge records its own.
    assert calls_of(accept, "_record_refusal") == 1
    assert accept.index("store_document(") < accept.index("self._record_refusal(")
    recording = inspect.getsource(sqlite_proposals.SQLiteProposalStore._record_refusal)
    assert "transaction(write=True)" in recording and "KNOWLEDGE_PROPOSAL_REFUSED" in recording
    assert calls_of(inspect.getsource(sqlite_forge), "_record_refusal") > 4
    # The rule is read from the row, under the caller's connection: it is
    # not handed in by a command line that looked earlier.
    for function in (
        sqlite_forge.SQLiteForgeStore.approve,
        sqlite_proposals.SQLiteProposalStore.accept,
    ):
        assert "four_eyes" not in inspect.signature(function).parameters


# ================================================================ nothing is deleted
def test_nothing_in_the_source_deletes_or_changes_an_audit_record():
    pattern = re.compile(r"(DELETE\s+FROM|UPDATE|DROP\s+TABLE)\s+audit_log", re.IGNORECASE)
    for name, source in sources().items():
        assert pattern.search(source) is None, name


def test_the_retention_statement_is_read_by_nothing_that_removes():
    readers = {name for name, source in sources().items() if "audit_keep_days" in source}
    assert readers == {
        "cli/audit.py",
        "memory/members.py",
        "memory/sqlite.py",
        "memory/sqlite_members.py",
    }
    for name in ("cli/prune.py", "memory/sqlite_retention.py", "memory/retention.py"):
        text = (SRC / name).read_text(encoding="utf-8")
        assert "keep_days" not in text and "sqlite_members" not in text, name
    # The command that states it has no statement of SQL at all.
    assert "DELETE" not in (SRC / "cli" / "audit.py").read_text(encoding="utf-8")


def test_an_export_and_a_report_are_new_files_and_the_helper_removes_only_its_own():
    text = inspect.getsource(outfile.write_new)
    assert "os.O_EXCL" in text and "os.O_CREAT" in text and "islink" in text
    assert '"w"' not in inspect.getsource(outfile) and "truncate" not in inspect.getsource(outfile)
    users = {name for name, source in sources().items() if calls_of(source, "remove_written")}
    assert users == {"cli/audit.py", "cli/report.py"}


# ================================================================ the report
def test_no_model_writes_the_report():
    tree = ast.parse(inspect.getsource(report))
    imported = {
        node.module
        for node in ast.walk(tree)
        if isinstance(node, ast.ImportFrom) and node.module is not None
    }
    for module in imported:
        assert not module.startswith(
            ("vanthor.gateway", "vanthor.runtime", "vanthor.context", "vanthor.agents")
        ), module
    # Forge's store stays Forge's: the report is handed an assignment's facts.
    assert not any("forge" in module and "sqlite" in module for module in imported)
    assert "vanthor.forge" not in " ".join(imported)
    for name in ("cli/audit.py", "cli/members.py", "cli/outfile.py"):
        text = (SRC / name).read_text(encoding="utf-8")
        assert "sqlite_forge" not in text and "from vanthor.forge" not in text, name


def test_the_text_of_a_person_or_a_model_reaches_a_report_only_through_the_marked_block():
    text = inspect.getsource(report)
    for field in (".objective", ".requirement,", ".result)", "facts.title)"):
        for match in re.finditer(re.escape(field), text):
            line = text[text.rfind("\n", 0, match.start()) : text.find("\n", match.end())]
            assert "_block(" in line, line
    assert ".plan" not in text and ".failure" not in text and ".reason" not in text
