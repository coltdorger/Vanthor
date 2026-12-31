"""The members list of a workspace, and what a role may do (ADR-0024, section 9).

**A role is a recorded rule for honest use, like a budget. It is not a
security boundary.** VANTHOR has no authentication: it records the
operating-system account that ran a command and claims nothing more. The
database is a file, and whoever can run ``vanthor`` against it can also open
it with any SQLite tool. A role stops a person from doing by accident what
their role does not do, and it makes the audit log say who did what in which
role. It does not stop a person who can write the database file.

This module has no SQL and decides nothing by itself. It says what a member
is, which four roles exist, and which role may do which kind of thing: one
table, :data:`MAY`, with nothing configurable about it. The SQLite adapter is
:mod:`vanthor.memory.sqlite_members`, and the one function that asks the
table on behalf of a command is in ``cli/members.py``.

A workspace with no members list behaves exactly as it did before the list
existed: the account that runs a command may do everything.
"""

from __future__ import annotations

import unicodedata
from datetime import datetime
from typing import Final, Literal, get_args

from pydantic import BaseModel, ConfigDict, Field

from vanthor.core.errors import StorageError

Role = Literal["owner", "operator", "requester", "auditor"]
ROLES: Final[tuple[Role, ...]] = get_args(Role)

# What a command needs, as one word. Which command needs which is the table
# in ``cli/members.py``. Which role has which is :data:`MAY`.
#
# ``open``     nothing is asked (a command that reads no workspace)
# ``member``   any account on the list
# ``read``     look at what the workspace holds
# ``report``   write a report: every role, a requester only of their own
# ``request``  queue work: a task, a Forge assignment, a run that starts a
#              new session (not a conversation: decision 123)
# ``decide``   answer what waits: Forge's gates, proposals, retry, cancel, stop
# ``work``     run the worker
# ``audit``    export the audit log
# ``admin``    change members, policy, agents, budgets, secrets, plugins,
#              repositories, and everything that removes stored things
Need = Literal["open", "member", "read", "report", "request", "decide", "work", "audit", "admin"]
NEEDS: Final[tuple[Need, ...]] = get_args(Need)

_ALL: Final[frozenset[Role]] = frozenset(ROLES)
# The whole rule. An owner is in every row. Nothing reads this table but
# :func:`may`, and nothing can change it at run time: a fifth role or a
# different row is an ADR.
MAY: Final[dict[Need, frozenset[Role]]] = {
    "open": _ALL,
    "member": _ALL,
    "read": frozenset({"owner", "operator", "auditor"}),
    "report": _ALL,
    "request": frozenset({"owner", "requester"}),
    "decide": frozenset({"owner", "operator"}),
    "work": frozenset({"owner", "operator"}),
    "audit": frozenset({"owner", "auditor"}),
    "admin": frozenset({"owner"}),
}

MAX_ACCOUNT_CHARS: Final = 60
MAX_MEMBERS: Final = 200
# How long "keep audit records for N days" may say. A statement, never
# enforced: nothing in VANTHOR deletes an audit record (section 9.3).
MAX_KEEP_DAYS: Final = 36_500
# The prefix of an actor that is an operating-system account
# (``cli/security.actor``).
ACCOUNT_PREFIX: Final = "os:"
# What ``actor`` says when the machine reports no account name. Nobody can
# be given a role under it: it is every account that has no name.
NO_ACCOUNT: Final = "unknown"
# The field of an audit record that holds the role its actor acted in.
ROLE_FIELD: Final = "actor_role"


def may(role: Role | None, need: Need) -> bool:
    """Whether an account with ``role`` may do what needs ``need``. ``None``
    is an account that is not on the list: it may do only what is open."""
    if need == "open":
        return True
    return role is not None and role in MAY[need]


def roles_for(need: Need) -> tuple[Role, ...]:
    """The roles that may do what needs ``need``, in the order of :data:`ROLES`."""
    return tuple(role for role in ROLES if role in MAY[need])


def why_not_account(name: str) -> str | None:
    """Why ``name`` can't be an account on a members list, or None.

    An account is the name the operating system reports, as
    ``cli/security.actor`` records it: printable, with no space. No
    ``DOMAIN\\name`` and no path: VANTHOR never sees one, so a list that
    held one would match nobody. ``name@domain`` is allowed (decision 133):
    a machine joined to a directory (sssd, Active Directory) reports exactly
    that as the account's name, and the whole of it is compared.
    """
    if not 1 <= len(name) <= MAX_ACCOUNT_CHARS:
        return f"must be 1 to {MAX_ACCOUNT_CHARS} characters"
    if any(not ch.isprintable() or ch.isspace() for ch in name):
        return "must be printable characters with no space"
    if any(ch in name for ch in "\\/:"):
        return (
            "must be the bare account name, with no domain prefix and no path part (none of \\ / :)"
        )
    if name.count("@") > 1 or name.startswith("@") or name.endswith("@"):
        return "may hold one @ with a name on both sides (name@domain), as a directory reports"
    if account_key(name) == NO_ACCOUNT:
        return f"can't be {NO_ACCOUNT!r}: that is what every account without a name is called"
    return None


def account_key(name: str) -> str:
    """What two spellings of one account have in common.

    Account names are compared without regard to case, on every platform.
    Windows treats ``Colt`` and ``colt`` as one account and reports whichever
    spelling it was created with, and a list that means one thing on the
    laptop and another on the box is worse than a list that can't tell two
    Linux accounts apart that differ only in case.

    The name is first brought to one Unicode form (NFC), so that a name one
    machine reports with a composed letter and another with a letter and a
    combining mark is one account. ``casefold`` also reads ``ß`` as ``ss``:
    two accounts that differ only in that are one here, which is the same
    accepted cost as two that differ only in case (decision 133).
    """
    return unicodedata.normalize("NFC", name).casefold()


def account_of(actor: str) -> str | None:
    """The account name in an actor (``os:colt`` gives ``colt``), or None for
    an actor that is not a named operating-system account."""
    if not actor.startswith(ACCOUNT_PREFIX):
        return None
    name = actor[len(ACCOUNT_PREFIX) :]
    return None if not name or account_key(name) == NO_ACCOUNT else name


class _Frozen(BaseModel):
    model_config = ConfigDict(frozen=True, extra="forbid")


class Member(_Frozen):
    """One account of a workspace's members list."""

    account: str = Field(min_length=1, max_length=MAX_ACCOUNT_CHARS)
    role: Role
    added_at: datetime
    added_by: str = ""


class Rules(_Frozen):
    """What a workspace states beside its members: the four-eyes rule, and
    how long audit records are meant to be kept."""

    # On: the account that created an assignment or queued a task is not the
    # account that approves its gates. Off by default.
    four_eyes: bool = False
    # "Keep audit records for N days". Reported, never enforced.
    audit_keep_days: int | None = Field(default=None, ge=1, le=MAX_KEEP_DAYS)


class Membership(_Frozen):
    """A workspace's members and rules, as one look found them."""

    members: tuple[Member, ...] = ()
    rules: Rules = Rules()

    @property
    def listed(self) -> bool:
        """Whether the workspace has a members list at all. Without one,
        every account may do everything, as before the list existed."""
        return bool(self.members)

    def role_of(self, actor: str) -> Role | None:
        """The role of the account in ``actor``, or None if it has none."""
        name = account_of(actor)
        if name is None:
            return None
        key = account_key(name)
        for member in self.members:
            if account_key(member.account) == key:
                return member.role
        return None

    def owners(self) -> int:
        return sum(member.role == "owner" for member in self.members)


class MembersRefused(StorageError):
    """A change to a members list that the store would not make. Nothing
    was written."""

    code = "members_refused"


def same_account(actor: str, recorded: str) -> bool:
    """Whether two recorded actors are the same operating-system account:
    the comparison of the four-eyes rule. An actor that is not a named
    account (a schedule, the worker, a row from before the account was
    recorded) is the same as nobody: there is nothing to compare."""
    one, other = account_of(actor), account_of(recorded)
    return one is not None and other is not None and account_key(one) == account_key(other)
