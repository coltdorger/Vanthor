"""``vanthor members``: who is on a workspace's list, and the one role check
(ADR-0024, section 9, and 9.5 for what was built).

**A role is a recorded rule for honest use, like a budget. It is not a
security boundary.** VANTHOR has no authentication. It records the
operating-system account that ran a command, as the environment reports it,
and the database is a file: whoever can run ``vanthor`` against it can also
open it with any SQLite tool. A role stops a person from doing by accident
what their role does not do, and makes the audit log say who did what in
which role. It does not stop a person who can write the database file.

Two things live here.

**The commands.** ``members add ACCOUNT --role ROLE``, ``members remove
ACCOUNT``, ``members list`` and ``members four-eyes on | off``. Each change
asks first, and is stored with its audit record in one write. These are the
only way a list changes: no setting, no tool and no model can read or change
one.

**The check.** :func:`check` is called once, by ``cli/main.py``, for every
command, before the command opens anything that writes. It reads the list
without changing the database, asks :data:`NEEDS` what the command needs and
:func:`vanthor.memory.members.may` whether the account's role has it. A
workspace with no list is not checked at all: it behaves exactly as it did
before lists existed. A command that is not in :data:`NEEDS` needs an owner,
so a command somebody adds later is closed until it is classified (and a
test fails until it is).

**Roles never give a model anything.** An agent's authority is still its
stored tools, the policy and the approvals. A role is about which person may
type which command.
"""

from __future__ import annotations

import argparse
import json
from collections.abc import Callable, Sequence
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import Final, TextIO

from vanthor.cli import security
from vanthor.cli.approval import confirm
from vanthor.config.settings import Settings
from vanthor.core.errors import StorageError
from vanthor.memory.audit import ROLE_REFUSED, AuditEntry, AuditRecord
from vanthor.memory.members import (
    ROLES,
    Membership,
    Need,
    Role,
    account_key,
    account_of,
    may,
    roles_for,
    why_not_account,
)
from vanthor.memory.sqlite import recover
from vanthor.memory.sqlite_members import (
    put_member,
    read_membership,
    remove_member,
    set_four_eyes,
)
from vanthor.memory.sqlite_security import clear_role_in_force, set_role_in_force
from vanthor.memory.store import Scope
from vanthor.observability.events import terminal_safe

EXIT_OK, EXIT_FAILED, EXIT_USAGE = 0, 1, 2

# What every command needs (ADR-0024, section 9.2, and decision 110 for each
# line that the plan's table did not settle). The key is the command as a
# person types it, without its arguments. A command whose need depends on a
# flag has the need of its changing form here, and :func:`needed` knows the
# flag.
NEEDS: Final[dict[tuple[str, ...], Need]] = {
    # ---- asking for work
    # A run that starts a new conversation. One that continues a stored
    # session (``--session``, ``--resume``) needs an owner: :func:`needed`.
    ("run",): "request",
    ("chat", "eval"): "request",
    ("agents", "enqueue"): "request",
    ("forge", "assign", "create"): "request",
    # ---- answering what waits
    ("knowledge", "proposals", "accept"): "decide",
    ("knowledge", "proposals", "reject"): "decide",
    ("forge", "assign", "approve"): "decide",
    ("forge", "assign", "cancel"): "decide",
    ("forge", "plan", "approve"): "decide",
    ("forge", "push"): "decide",
    ("forge", "sync"): "decide",
    ("forge", "fix"): "decide",
    ("agents", "cancel"): "decide",
    ("agents", "retry"): "decide",
    ("budget", "release"): "decide",
    ("stop",): "decide",
    # ---- the worker
    ("agents", "run-due"): "work",
    ("agents", "work"): "work",
    # ---- the audit log, handed on
    ("audit", "export"): "audit",
    ("audit", "verify"): "read",
    ("audit", "list"): "read",
    ("audit", "retention"): "admin",
    # ---- a report: every role, a requester only of their own (cli/report.py)
    ("report",): "report",
    # ---- the list itself
    ("members", "list"): "member",
    ("members", "add"): "admin",
    ("members", "remove"): "admin",
    ("members", "four-eyes"): "admin",
    # ---- looking
    ("tools",): "read",
    ("status",): "read",
    ("inbox",): "read",
    ("usage",): "read",
    ("sessions", "list"): "read",
    ("sessions", "show"): "read",
    ("knowledge", "list"): "read",
    ("knowledge", "show"): "read",
    ("knowledge", "search"): "read",
    ("knowledge", "proposals", "list"): "read",
    ("knowledge", "proposals", "show"): "read",
    ("plugins", "list"): "read",
    ("plugins", "show"): "read",
    ("policy", "show"): "read",
    ("budget", "show"): "read",
    ("secrets", "list"): "read",
    ("agents", "list"): "read",
    ("agents", "show"): "read",
    ("agents", "tasks"): "read",
    ("agents", "task"): "read",
    ("agents", "log"): "read",
    ("agents", "history"): "read",
    ("agents", "metrics"): "read",
    ("agents", "tree"): "read",
    ("agents", "schedule", "list"): "read",
    ("agents", "schedule", "show"): "read",
    ("agents", "trigger", "list"): "read",
    ("agents", "trigger", "show"): "read",
    ("forge", "repo", "list"): "read",
    ("forge", "repo", "show"): "read",
    ("forge", "assign", "list"): "read",
    ("forge", "assign", "show"): "read",
    ("forge", "plan", "show"): "read",
    # With --reconcile or --abandon it decides what becomes of an
    # interrupted write (ADR-0029, amendment): what cancelling an assignment
    # needs. The plain form only looks: :func:`needed`.
    ("forge", "changes"): "decide",
    ("forge", "show"): "read",
    ("forge", "export"): "read",
    ("chat", "allowed"): "read",
    ("memory", "list"): "read",
    ("memory", "show"): "read",
    ("memory", "search"): "read",
    ("memory", "export"): "read",
    # ---- changing what the workspace is: an owner
    ("sessions", "rename"): "admin",
    ("sessions", "rewind"): "admin",
    ("sessions", "delete"): "admin",
    ("knowledge", "add"): "admin",
    ("knowledge", "remove"): "admin",
    ("plugins", "enable"): "admin",
    ("plugins", "disable"): "admin",
    ("policy", "allow"): "admin",
    ("policy", "require-approval"): "admin",
    ("policy", "deny"): "admin",
    ("policy", "providers"): "admin",
    ("budget", "set"): "admin",
    ("budget", "clear"): "admin",
    ("secrets", "map"): "admin",
    ("secrets", "unmap"): "admin",
    ("agents", "create"): "admin",
    ("agents", "update"): "admin",
    ("agents", "enable"): "admin",
    ("agents", "disable"): "admin",
    ("agents", "prune"): "admin",
    ("agents", "schedule", "add"): "admin",
    ("agents", "schedule", "update"): "admin",
    ("agents", "schedule", "enable"): "admin",
    ("agents", "schedule", "disable"): "admin",
    ("agents", "trigger", "add"): "admin",
    ("agents", "trigger", "update"): "admin",
    ("agents", "trigger", "enable"): "admin",
    ("agents", "trigger", "disable"): "admin",
    ("forge", "repo", "add"): "admin",
    ("forge", "repo", "sandbox"): "admin",
    ("forge", "repo", "github"): "admin",
    ("forge", "repo", "remove"): "admin",
    # The conversation reads and writes the assistant's memory (/remember,
    # /memory, /forget, the remember tool) and continues a stored session
    # that records no account: what `memory edit` and `sessions rewind`
    # need (decision 123).
    ("chat",): "admin",
    ("chat", "allow"): "admin",
    ("chat", "disallow"): "admin",
    ("memory", "edit"): "admin",
    ("memory", "pin"): "admin",
    ("memory", "unpin"): "admin",
    ("memory", "forget"): "admin",
}
# What a command that is in no line of the table needs. Closed, not open.
UNCLASSIFIED: Final[Need] = "admin"
# The needs of a command that changes nothing in the database. For every
# other need the check lets SQLite finish what a writer that stopped left
# behind before it reads, as the command itself would have.
_LOOKING: Final[frozenset[Need]] = frozenset({"member", "read"})
# The attributes argparse stores a command's words under, in order.
_SECOND = ("action", "forge_group")
_THIRD = ("proposal_action", "schedule_action", "trigger_action", "forge_action")


def command_of(args: argparse.Namespace) -> tuple[str, ...]:
    """The command a person typed, without its arguments: ``("forge",
    "assign", "approve")``. What :data:`NEEDS` is keyed by, and all of a
    command that an audit record of a refusal holds."""
    words = [str(args.command)]
    for names in (_SECOND, _THIRD):
        for name in names:
            value = getattr(args, name, None)
            if isinstance(value, str) and value:
                words.append(value)
                break
    return tuple(words)


def needed(args: argparse.Namespace) -> Need:
    """What the command in ``args`` needs. A command with a form that only
    looks needs less in that form, and each such form is named here."""
    command = command_of(args)
    need = NEEDS.get(command, UNCLASSIFIED)
    if command == ("run",) and (
        getattr(args, "session", None) is not None or getattr(args, "resume", False)
    ):
        # A stored session records no account, so continuing one can't be
        # held to "your own": it reads and rewrites a conversation that may
        # be somebody else's, as `sessions rewind` does (decision 123).
        return "admin"
    if command == ("agents", "prune") and not getattr(args, "apply", False):
        return "read"  # without --apply it counts and removes nothing
    if command == ("stop",) and getattr(args, "status", False):
        return "read"
    if command == ("forge", "changes") and not (
        getattr(args, "reconcile", False) or getattr(args, "abandon", False)
    ):
        return "read"  # without --reconcile or --abandon it lists and changes nothing
    if command == ("policy", "providers") and getattr(args, "mode", "") == "show":
        return "read"
    if command == ("audit", "verify") and getattr(args, "file", None):
        return "open"  # a file is verified with no database, on any machine
    if (
        command == ("audit", "retention")
        and getattr(args, "days", None) is None
        and not getattr(args, "clear", False)
    ):
        return "read"
    return need


# How every SQLite database file begins (the file format's first 16 bytes).
_SQLITE_HEADER = b"SQLite format 3\x00"


def _plainly_no_database(path: Path) -> bool:
    """Whether the file at ``path`` is plainly no SQLite database: it has
    bytes, and they don't begin as one does.

    Such a file holds no members list, because nothing could ever have
    written one into it. The role check of the command line asks this
    first, so that a command goes on to say what it said before there were
    lists (each names its own database and has its own exit code).
    ``members list`` does not ask it: it says that the file is no database.
    Everything else that can't be read (a locked database, a damaged page, a
    newer schema) is an error for the check too, never "no list": there a
    list may well exist. Decision 122.
    """
    try:
        with path.open("rb") as file:
            start = file.read(len(_SQLITE_HEADER))
    except OSError:
        return False
    return bool(start) and start != _SQLITE_HEADER


def _read(path: Path, scope: Scope, need: Need) -> Membership:
    if _plainly_no_database(path):
        # No list can be in it (decision 122): the command says what it
        # always said about such a file, with its own exit code.
        return Membership()
    if need not in _LOOKING:
        recover(path)
    return read_membership(path, scope)


def check(args: argparse.Namespace, settings: Settings, err: TextIO) -> int | None:
    """The one role check. None: the command may go on. Otherwise the exit
    code of a command that was refused, after the refusal was said on
    ``err`` and recorded.

    For a workspace with no members list this reads one table and returns
    None: nothing else happens, and nothing is recorded.
    """
    clear_role_in_force()
    need = needed(args)
    if need == "open":
        return None
    path, scope = settings.database_path(), settings.scope()
    try:
        found = _read(path, scope, need)
    except StorageError as exc:
        if command_of(args) == ("stop",) and not getattr(args, "clear", False):
            # The brake is never held back by a database that can't be
            # read: stopping only narrows, and needs no database.
            return None
        print(
            terminal_safe(
                f"error: {exc.message}. Whether {scope} has a members list can't be read, "
                "so nothing was started"
            ),
            file=err,
        )
        return EXIT_FAILED
    if not found.listed:
        return None
    actor = security.actor()
    role = found.role_of(actor)
    if may(role, need):
        if role is not None:
            set_role_in_force(actor, scope, role)
        return None
    typed = " ".join(command_of(args))
    has = f"is {role} there" if role is not None else "is not on it"
    print(
        terminal_safe(
            f"error: {scope} has a members list, and {actor} {has}. `vanthor {typed}` is "
            f"for: {', '.join(roles_for(need))}. Nothing was started. (`vanthor members "
            "list` shows the list to anyone on it. A role is a rule for honest use, not a "
            "lock.)"
        ),
        file=err,
    )
    _record_refusal(settings, scope, actor, role, typed, need, err)
    return EXIT_FAILED


def brake_refusal(settings: Settings, setter: Scope, set_by: str, err: TextIO) -> bool:
    """Whether this command may not release a brake that was set in the
    workspace ``setter`` (``vanthor stop --clear``; decision 126). True
    after the refusal was said on ``err`` and recorded.

    The stop file covers every workspace of the data directory, and the
    role check of ``main`` asked about the workspace this command runs in.
    So a brake that was set in a workspace with a members list is released
    from that workspace, where its list is asked: from anywhere else it is
    refused. A workspace without a list holds nobody, as before.
    """
    scope = settings.scope()
    if setter == scope:
        return False  # `check` asked this workspace's list already
    try:
        found = read_membership(settings.database_path(), setter)
    except StorageError as exc:
        print(
            terminal_safe(
                f"error: {exc.message}. Runs were stopped from {setter}, and whether it has "
                "a members list can't be read, so the stop file was left"
            ),
            file=err,
        )
        return True
    if not found.listed:
        return False
    actor = security.actor()
    role = found.role_of(actor)
    print(
        terminal_safe(
            f"error: runs were stopped by {set_by or 'an account'} in {setter}, which has a "
            f"members list. Release the brake from that workspace, where `vanthor stop "
            f"--clear` is for: {', '.join(roles_for('decide'))}. You are in {scope}. The stop "
            "file was left. (A role is a rule for honest use, not a lock.)"
        ),
        file=err,
    )
    _record_refusal(settings, setter, actor, role, "stop --clear", "decide", err)
    return True


def forget() -> None:
    """Drop the role in force. The role belongs to one command: ``main``
    calls this when the command is over."""
    clear_role_in_force()


# How many of the newest ``role.refused`` records are looked at for one that
# says the same thing in the same hour.
_REPEAT_SCAN: Final = 500


def _recorded_this_hour(
    records: Sequence[AuditRecord], actor: str, typed: str, now: datetime
) -> int | None:
    """The sequence number of a ``role.refused`` record of ``actor`` for the
    command ``typed`` in the UTC hour of ``now``, or None."""
    hour = now.astimezone(UTC).replace(minute=0, second=0, microsecond=0)
    for record in reversed(records):
        moment = record.timestamp.astimezone(UTC)
        if moment < hour:
            break
        if moment - hour >= timedelta(hours=1):
            continue  # a clock that was ahead: not this hour either
        if record.actor == actor and record.data.get("command") == typed:
            return record.sequence
    return None


def _record_refusal(
    settings: Settings,
    scope: Scope,
    actor: str,
    role: Role | None,
    typed: str,
    need: Need,
    err: TextIO,
) -> None:
    """Append ``role.refused``, once for an account and a command in one UTC
    hour (decision 136). A timer whose account is not on the list is refused
    every minute for ever, and a log that nothing may delete must not grow by
    a record a minute that says what the one before it said. The refusal
    itself is said every time."""
    try:
        store = security.open_store(settings.database_path())
        before = _recorded_this_hour(
            store.list_records(scope, limit=_REPEAT_SCAN, type_prefix=ROLE_REFUSED),
            actor,
            typed,
            datetime.now(UTC),
        )
        if before is not None:
            print(
                f"note: this refusal is in the audit log already (record {before}, within "
                "this hour): a repeat is not recorded again.",
                file=err,
            )
            return
        store.append(
            scope,
            AuditEntry(
                type=ROLE_REFUSED,
                actor=actor,
                data={"command": typed, "role": role or "none", "needs": need},
            ),
        )
    except (StorageError, ValueError):
        # The refusal stands either way. It says so, because a refusal that
        # left no record is the one an auditor would ask about.
        print("note: this refusal could not be written to the audit log.", file=err)


def may_look(settings: Settings) -> Callable[[Scope], bool]:
    """For ``vanthor status --all-workspaces``: whether this account may be
    shown another workspace of the same user. A workspace with a list shows
    itself only to an account with a role that reads there."""
    path, actor = settings.database_path(), security.actor()

    def allowed(scope: Scope) -> bool:
        found = read_membership(path, scope)
        return not found.listed or may(found.role_of(actor), "read")

    return allowed


def note(path: Path, scope: Scope) -> tuple[str, ...]:
    """For ``vanthor status``: one line that says the workspace has a
    members list, how many are on it, and whether the four-eyes rule is on.
    No line for a workspace without a list."""
    found = read_membership(path, scope)
    if not found.listed:
        return ()
    counts = ", ".join(
        f"{sum(member.role == role for member in found.members)} {role}"
        for role in ROLES
        if any(member.role == role for member in found.members)
    )
    return (
        f"members: {counts}. Four-eyes rule {'on' if found.rules.four_eyes else 'off'}. "
        "A role is a recorded rule for honest use, not a security boundary",
    )


# ---------------------------------------------------------------- commands
def add_parser(sub: argparse._SubParsersAction[argparse.ArgumentParser]) -> None:
    members = sub.add_parser(
        "members",
        help="who is on this workspace's list, by operating-system account, and in which "
        "role. A recorded rule for honest use, not a security boundary",
    )
    actions = members.add_subparsers(dest="action", required=True)

    listing = actions.add_parser("list", help="the members list, and the four-eyes rule")
    listing.add_argument("--json", action="store_true", help="print JSON")

    add = actions.add_parser(
        "add", help="put an account on the list, or give a listed account another role"
    )
    add.add_argument("account", help="the operating-system account name, without a domain")
    add.add_argument("--role", required=True, choices=ROLES)

    remove = actions.add_parser(
        "remove", help="take an account off the list. With nobody left there is no list"
    )
    remove.add_argument("account")

    eyes = actions.add_parser(
        "four-eyes",
        help="on: the account that created an assignment or queued a task is not the "
        "account that approves its gates. Off by default",
    )
    eyes.add_argument("state", choices=("on", "off"))
    for parser in (add, remove, eyes):
        parser.add_argument(
            "--yes",
            action="store_true",
            help="confirm without being asked (needed when there is no terminal)",
        )


def run(
    args: argparse.Namespace, settings: Settings, out: TextIO, err: TextIO, stdin: TextIO
) -> int:
    try:
        if args.action == "list":
            return _list(args, settings, out, err)
        if args.action == "add":
            return _add(args, settings, out, err, stdin)
        if args.action == "remove":
            return _remove(args, settings, out, err, stdin)
        return _four_eyes(args, settings, out, err, stdin)
    except StorageError as exc:
        print(terminal_safe(f"error: {exc.message}"), file=err)
        return EXIT_FAILED


def _list(args: argparse.Namespace, settings: Settings, out: TextIO, err: TextIO) -> int:
    path, scope = settings.database_path(), settings.scope()
    found = read_membership(path, scope)
    actor = security.actor()
    role = found.role_of(actor)
    if args.json:
        document = {
            "database": str(path),
            "user_id": scope.user_id,
            "workspace_id": scope.workspace_id,
            "listed": found.listed,
            "security_boundary": False,
            "four_eyes": found.rules.four_eyes,
            "you": {"actor": actor, "role": role},
            "members": [
                {
                    "account": member.account,
                    "role": member.role,
                    "added_at": member.added_at.isoformat(),
                    "added_by": member.added_by,
                }
                for member in found.members
            ],
        }
        print(json.dumps(document, indent=2), file=out)
        return EXIT_OK
    print(terminal_safe(f"[MEMBERS] Database: {path} ({scope})"), file=err)
    if not found.listed:
        print(
            terminal_safe(
                f"No members list for {scope}: the account that runs a command may do "
                f"everything. You are {actor}."
            ),
            file=out,
        )
        return EXIT_OK
    for member in found.members:
        line = (
            f"{member.account:<24} {member.role:<10} added {member.added_at:%Y-%m-%d} "
            f"by {member.added_by}"
        )
        print(terminal_safe(line), file=out)
    print(f"Four-eyes rule: {'on' if found.rules.four_eyes else 'off'}.", file=out)
    print(terminal_safe(f"You are {actor}: {role or 'not on the list'}."), file=out)
    print(
        "A role is a recorded rule for honest use. It is not a security boundary: whoever "
        "can write the database file is held by none of it.",
        file=out,
    )
    return EXIT_OK


def _asked(question: str, args: argparse.Namespace, stdin: TextIO, err: TextIO) -> str | None:
    """Ask, and return how it was confirmed, or None after saying why not."""
    approved, method = confirm(question, stdin=stdin, err=err, assume_yes=args.yes)
    if approved:
        return method
    reason = (
        "there is no terminal to ask on: use --yes to confirm"
        if method == "non_interactive"
        else "not confirmed"
    )
    print(f"Nothing was changed ({reason}).", file=err)
    return None


def _add(
    args: argparse.Namespace, settings: Settings, out: TextIO, err: TextIO, stdin: TextIO
) -> int:
    path, scope = settings.database_path(), settings.scope()
    account, role = str(args.account), args.role
    problem = why_not_account(account)
    if problem is not None:
        print(terminal_safe(f"error: an account name {problem}"), file=err)
        return EXIT_USAGE
    found = read_membership(path, scope)
    actor = security.actor()
    if not found.listed:
        mine = account_of(actor)
        question = (
            f"Start a members list for {scope} with {account} as owner? From then on only "
            "accounts on the list can use this workspace, each in its role."
        )
        if role == "owner" and (mine is None or account_key(mine) != account_key(account)):
            question += (
                f" You are {actor}, and would not be on it: you could not change it afterwards."
            )
    else:
        was = next(
            (m.role for m in found.members if account_key(m.account) == account_key(account)), None
        )
        if was == role:
            print(terminal_safe(f"Nothing to change: {account} is already {role}."), file=out)
            return EXIT_OK
        question = (
            f"Add {account} to {scope} as {role}?"
            if was is None
            else f"Change {account} in {scope} from {was} to {role}?"
        )
    method = _asked(question, args, stdin, err)
    if method is None:
        return EXIT_FAILED
    listed, record = put_member(path, scope, account, role, actor=actor, confirmation=method)
    if record is None:
        print(terminal_safe(f"Nothing to change: {account} is already {role}."), file=out)
        return EXIT_OK
    print(
        terminal_safe(f"{account} is {role} in {scope} ({len(listed.members)} on the list)."),
        file=out,
    )
    print(f"  recorded as audit record {record.sequence}", file=out)
    print(
        "  A role is a recorded rule for honest use, not a security boundary.",
        file=out,
    )
    return EXIT_OK


def _remove(
    args: argparse.Namespace, settings: Settings, out: TextIO, err: TextIO, stdin: TextIO
) -> int:
    path, scope = settings.database_path(), settings.scope()
    account = str(args.account)
    found = read_membership(path, scope)
    existing = next(
        (m for m in found.members if account_key(m.account) == account_key(account)), None
    )
    if existing is None:
        print(terminal_safe(f"Nothing to change: {account} is not on the list."), file=out)
        return EXIT_OK
    last = len(found.members) == 1
    question = f"Remove {existing.account} ({existing.role}) from {scope}?"
    if last:
        question += (
            " It is the last account on the list: afterwards there is no list, every "
            "account may do everything here again, and the four-eyes rule is off."
        )
    method = _asked(question, args, stdin, err)
    if method is None:
        return EXIT_FAILED
    listed, record = remove_member(
        path, scope, account, actor=security.actor(), confirmation=method
    )
    if record is None:
        print(terminal_safe(f"Nothing to change: {account} is not on the list."), file=out)
        return EXIT_OK
    left = (
        f"{len(listed.members)} on the list"
        if listed.listed
        else "no list is left: every account may do everything here again"
    )
    print(terminal_safe(f"{existing.account} was removed from {scope} ({left})."), file=out)
    print(f"  recorded as audit record {record.sequence}", file=out)
    return EXIT_OK


def _four_eyes(
    args: argparse.Namespace, settings: Settings, out: TextIO, err: TextIO, stdin: TextIO
) -> int:
    path, scope = settings.database_path(), settings.scope()
    on = args.state == "on"
    found = read_membership(path, scope)
    if found.rules.four_eyes == on:
        print(f"Nothing to change: the four-eyes rule is already {args.state}.", file=out)
        return EXIT_OK
    # Both directions ask, as every change to a list or a rule does (section
    # 9.2: "confirmed"; decision 137). Off widens what one account may do
    # alone. On can stop the only person who is there from approving their
    # own assignment, which is worth one question too.
    method = _asked(
        (
            f"Switch the four-eyes rule on for {scope}? The account that created an "
            "assignment or queued a task can then not approve its gates: another account "
            "must."
            if on
            else f"Switch the four-eyes rule off for {scope}? The account that created an "
            "assignment or queued a task may then approve its gates itself."
        ),
        args,
        stdin,
        err,
    )
    if method is None:
        return EXIT_FAILED
    record = set_four_eyes(path, scope, on, actor=security.actor(), confirmation=method)
    if record is None:
        print(f"Nothing to change: the four-eyes rule is already {args.state}.", file=out)
        return EXIT_OK
    print(terminal_safe(f"The four-eyes rule is {args.state} for {scope}."), file=out)
    if on:
        print(
            "  The account that created an assignment does not approve it, approve its "
            "plan, push it or start a fix round for it, and the account that queued a task "
            "does not accept its answer as knowledge. Compared in the write that approves.",
            file=out,
        )
    print(f"  recorded as audit record {record.sequence}", file=out)
    return EXIT_OK
