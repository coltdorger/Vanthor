"""Forge: repositories a person registered, and engineering assignments
(ADR-0022, slice 1).

An assignment is a bounded piece of work on one repository: a requirement in
a person's words, a base commit, the paths that may change. This module says
what a registration and an assignment *are*, and has no SQL in it. The rows
are in :mod:`vanthor.memory.sqlite_forge`.

**What slice 1 is.** Rows and a person's commands. Nothing here is read by a
run, no tool exists for any of it, and approving an assignment queues
nothing: the approval is stored, with the commit it is for, and waits for
the slices that act on it.

* **A registration is the consent.** Which directory, and which paths under
  it may ever be written. No pattern, no write.
* **A requirement is a person's text, written once.** It is stored when the
  assignment is created, and no statement changes it afterwards. What is
  approved is the text with the SHA-256 a person was shown.
* **Only a person moves an assignment.** The states and the moves between
  them are the table below (:data:`TRANSITIONS`). No model's text and no
  tool names a state.
* **The bounds are constants.** A change to one is a decision of ADR-0022
  (decision 11), not an argument.

The text of a requirement may have been pasted from somewhere (an issue, an
email). It is held to what a terminal draws (:func:`why_not_requirement`):
a person approves what they read, so a text that reads differently than it
is stored is refused, not tidied.
"""

from __future__ import annotations

import re
from collections.abc import Mapping
from datetime import datetime
from typing import Annotated, Final, Literal

from pydantic import AfterValidator, BaseModel, ConfigDict, Field, model_validator

from vanthor.memory.agents import Amount
from vanthor.memory.knowledge import content_hash, normalize_text
from vanthor.memory.proposals import shown_as_stored
from vanthor.memory.store import IDENTIFIER_PATTERN, Scope

# ---------------------------------------------------------------- bounds
# The longest requirement. A person is to read all of it before approving,
# and every run of the assignment is later shown all of it.
MAX_REQUIREMENT_CHARS = 8_000
MAX_ASSIGNMENT_TITLE_CHARS = 120
# How many patterns one list of a registration may hold, and how long one is.
MAX_PATTERNS = 32
MAX_PATTERN_CHARS = 200
MAX_CHECKOUT_PATH_CHARS = 1_000
# How many assignments of one workspace may wait as drafts. Only a person
# creates one, so this is a bound on a mistake (a script in a loop), not on
# a model.
MAX_DRAFT_ASSIGNMENTS = 50
# What an assignment may write, in all (ADR-0022, section 5 and decision
# 11). Nothing writes in slice 1: they are copied to an assignment when it
# is approved, so that what a person approved is on the row.
MAX_FILE_BYTES = 200_000
MAX_FILES = 40
MAX_ASSIGNMENT_BYTES = 1_000_000
MAX_FIX_ROUNDS = 3
# Never writable, even inside a pattern a person listed (decision 10): the
# files that decide what CI runs, what gets installed, what the security
# tests hold and what agents are told. A person can add to this list for a
# repository and can't take from it.
PROTECTED_PATHS: Final[tuple[str, ...]] = (
    ".github/**",
    "pyproject.toml",
    "uv.lock",
    "conftest.py",
    "AGENTS.md",
    "CLAUDE.md",
    "SECURITY.md",
    "tests/security/**",
)

_ASSIGNMENT_ID_PATTERN = r"^fa_[0-9a-f]{12}$"
_COMMIT_PATTERN = r"^([0-9a-f]{40}|[0-9a-f]{64})$"
# A branch as git allows it, narrowed to plain characters. The harness reads
# it from the checkout: it is never an argument.
BRANCH_PATTERN: Final = r"^[A-Za-z0-9][A-Za-z0-9._/-]{0,199}$"
_HASH_PATTERN = r"^[0-9a-f]{64}$"
# One part of a pattern: plain characters, and ``*`` for "anything in this
# part". ``**`` alone is "any number of directories".
_PATTERN_PART = re.compile(r"[A-Za-z0-9._*-]+")
# Names Windows gives to devices, whatever follows the first dot.
_DEVICE_NAMES = frozenset(
    {"con", "prn", "aux", "nul"}
    | {f"com{digit}" for digit in "123456789"}
    | {f"lpt{digit}" for digit in "123456789"}
)

RepoStatus = Literal["registered", "removed"]
# The states slice 1 can reach. ADR-0022 section 3 has more (planning,
# plan_ready, working, ...): each is added by the slice that can move an
# assignment into it (decision 23). The column has no CHECK, so adding one
# changes no table.
AssignmentStatus = Literal["draft", "approved", "cancelled"]
# Which moves exist. Every one is a person's command.
TRANSITIONS: Final[Mapping[AssignmentStatus, frozenset[AssignmentStatus]]] = {
    "draft": frozenset({"approved", "cancelled"}),
    "approved": frozenset({"cancelled"}),
    "cancelled": frozenset(),
}
# The states in which an assignment has not got, or no longer has, its
# checkout. Every other state holds it: one assignment per checkout
# (decision 20). Written this way round so that a state a later slice adds
# holds the checkout unless someone decides otherwise.
FREE_OF_CHECKOUT: Final[frozenset[str]] = frozenset({"draft", "cancelled"})
# Why the store refused to approve an assignment. Each is a word an audit
# record holds (``forge.refused``).
RefusalReason = Literal[
    # It is not a draft (any more).
    "not_draft",
    # The stored text is not the text with the hash the person was shown.
    "requirement_changed",
    # The stored text is not one that may be approved at all.
    "requirement_invalid",
    # The repository is not registered (any more).
    "repo_removed",
    # The registration is not the one the person was shown.
    "registration_changed",
    # A role has no agent, or two roles have the same one.
    "roles_incomplete",
    # An agent of the assignment does not exist or is switched off.
    "agent_unavailable",
    # Another assignment holds the checkout.
    "checkout_busy",
    # The checkout is at another commit than the one the person was shown.
    "checkout_moved",
    # A stored row could not be used.
    "invalid",
    # The step could not be written.
    "failed",
]
ROLES: Final[tuple[str, ...]] = ("planner", "coder", "reviewer")


def may_move(current: str, to: AssignmentStatus) -> bool:
    """Whether an assignment in ``current`` may be moved to ``to``."""
    return to in TRANSITIONS.get(current, frozenset())  # type: ignore[call-overload]


# ---------------------------------------------------------------- patterns
def why_not_pattern(pattern: str) -> str | None:
    """Why ``pattern`` can't be stored as a path pattern of a registration,
    in words, or None.

    A pattern is relative to the checkout, with ``/`` between its parts.
    Every rule is a refusal and none is a repair: a pattern that was
    rewritten is one nobody typed.
    """
    if not pattern or len(pattern) > MAX_PATTERN_CHARS:
        return f"must be 1 to {MAX_PATTERN_CHARS} characters"
    if pattern.startswith("/") or "\\" in pattern or ":" in pattern:
        return "must be relative to the checkout, with / between its parts"
    parts = pattern.split("/")
    for part in parts:
        if not part:
            return "has an empty part (a doubled or trailing /)"
        if part in {".", ".."}:
            return "must not hold . or .. as a part"
        if _PATTERN_PART.fullmatch(part) is None:
            return "may hold letters, digits, dots, dashes, underscores and * only"
        if "**" in part and part != "**":
            return "may use ** only as a whole part"
        if part.endswith("."):
            return "must not have a part that ends with a dot"
        if part.split(".", 1)[0].lower() in _DEVICE_NAMES:
            return "must not name a Windows device"
    if parts[0].lower() == ".git":
        # git's own: hooks and configuration there are code git runs later,
        # as the person.
        return "must not be under .git"
    if all(part in {"*", "**"} for part in parts):
        # "Everything" is not a list of paths a person looked at.
        return "must name a directory or a file, not everything"
    return None


def _checked_pattern(pattern: str) -> str:
    problem = why_not_pattern(pattern)
    if problem is not None:
        raise ValueError(f"a path pattern {problem}")
    return pattern


PathPattern = Annotated[str, AfterValidator(_checked_pattern)]
# An agent's name, or "" for a role nobody was named for yet.
AgentRef = Annotated[str, Field(pattern=rf"^(|{IDENTIFIER_PATTERN[1:-1]})$")]
Patterns = Annotated[tuple[PathPattern, ...], Field(max_length=MAX_PATTERNS)]


class _Frozen(BaseModel):
    model_config = ConfigDict(frozen=True, extra="forbid")


class Roles(_Frozen):
    """Which registered agent has which role in an assignment. A person
    names them. ``""``: not named yet."""

    planner: AgentRef = ""
    coder: AgentRef = ""
    reviewer: AgentRef = ""

    def named(self) -> tuple[tuple[str, str], ...]:
        """Each role and its agent, in a fixed order."""
        return tuple((role, str(getattr(self, role))) for role in ROLES)

    def problem(self) -> str | None:
        """Why these roles can't carry an assignment, or None.

        Three different agents: a reviewer is never the agent that did the
        work or the one that asked for it (ADR-0021, section 17), and an
        agent hands work to another agent, not to itself.
        """
        missing = [role for role, agent in self.named() if not agent]
        if missing:
            return "no agent is named as " + ", ".join(missing)
        if len({agent for _role, agent in self.named()}) != len(ROLES):
            return "the planner, the coder and the reviewer must be three different agents"
        return None

    def over(self, default: Roles) -> Roles:
        """These roles, with ``default``'s agent where none is named."""
        return Roles(
            **{role: agent or getattr(default, role) for role, agent in self.named()},
        )


class RepoConfig(_Frozen):
    """What a person decided about one repository, besides where it is.
    Stored as one JSON document."""

    # Default-deny: only what matches one of these may ever be written.
    writable: Patterns = ()
    # What a person added to :data:`PROTECTED_PATHS`. Never writable.
    protected: Patterns = ()
    # Never read by an agent. What is read goes to a model provider.
    unreadable: Patterns = ()
    roles: Roles = Roles()

    @model_validator(mode="after")
    def _no_repeats(self) -> RepoConfig:
        for patterns in (self.writable, self.protected, self.unreadable):
            if len(set(patterns)) != len(patterns):
                raise ValueError("a list of path patterns must not name one twice")
        return self

    def all_protected(self) -> tuple[str, ...]:
        """The built-in list, then what the person added."""
        return (*PROTECTED_PATHS, *(p for p in self.protected if p not in PROTECTED_PATHS))


class ForgeRepo(_Frozen):
    """One registered repository: a dedicated checkout on this machine."""

    name: str = Field(pattern=IDENTIFIER_PATTERN)
    scope: Scope
    status: RepoStatus
    # The checkout, as an absolute path. A person typed it.
    path: str = Field(min_length=1, max_length=MAX_CHECKOUT_PATH_CHARS)
    config: RepoConfig
    # Replaced on every change. An approval names the revision the person
    # was shown.
    revision: str = Field(min_length=1, max_length=64)
    created_at: datetime
    updated_at: datetime


class Bounds(_Frozen):
    """What one assignment may write, as it was when it was approved."""

    max_file_bytes: int = Field(default=MAX_FILE_BYTES, ge=1, le=MAX_FILE_BYTES)
    max_files: int = Field(default=MAX_FILES, ge=1, le=MAX_FILES)
    max_total_bytes: int = Field(default=MAX_ASSIGNMENT_BYTES, ge=1, le=MAX_ASSIGNMENT_BYTES)
    max_fix_rounds: int = Field(default=MAX_FIX_ROUNDS, ge=0, le=MAX_FIX_ROUNDS)


class Approval(_Frozen):
    """What an approval fixed. Written once, in the write that approves:
    the commit the work starts from, and the registration as it was then,
    copied, so that a later change of the registration does not widen an
    assignment that is under way."""

    base_commit: str = Field(pattern=_COMMIT_PATTERN)
    # The branch that was checked out, or "" for a detached commit.
    base_branch: str = Field(default="", pattern=rf"^(|{BRANCH_PATTERN[1:-1]})$")
    checkout: str = Field(min_length=1, max_length=MAX_CHECKOUT_PATH_CHARS)
    repo_revision: str = Field(min_length=1, max_length=64)
    writable: Patterns = ()
    # All of them: the built-in list and what the person added.
    protected: tuple[PathPattern, ...] = Field(max_length=MAX_PATTERNS + len(PROTECTED_PATHS))
    unreadable: Patterns = ()
    bounds: Bounds = Bounds()


class AssignmentConfig(_Frozen):
    """What a person decided about one assignment besides its text. Stored
    as one JSON document."""

    roles: Roles = Roles()
    # What all runs of the assignment may cost together, in the currency
    # of the price table. None: no limit of its own (the agents' and the
    # workspace's budgets apply as always). Stored and shown in slice 1.
    # Nothing spends yet.
    cost_limit: Amount | None = None


class Assignment(_Frozen):
    """One assignment. ``requirement`` is a person's text and may have been
    pasted from anywhere: it is shown as data, between delimiters."""

    id: str = Field(pattern=_ASSIGNMENT_ID_PATTERN)
    scope: Scope
    repo: str = Field(pattern=IDENTIFIER_PATTERN)
    title: str = Field(min_length=1, max_length=MAX_ASSIGNMENT_TITLE_CHARS)
    requirement: str
    # SHA-256 of the requirement as it was stored.
    requirement_sha256: str = Field(pattern=_HASH_PATTERN)
    status: AssignmentStatus
    config: AssignmentConfig
    approval: Approval | None = None
    created_at: datetime
    created_by: str = ""
    approved_at: datetime | None = None
    approved_by: str = ""
    cancelled_at: datetime | None = None
    cancelled_by: str = ""

    @model_validator(mode="after")
    def _approved_once(self) -> Assignment:
        if self.status == "approved" and self.approval is None:
            raise ValueError("an approved assignment names what was approved")
        if self.status == "draft" and self.approval is not None:
            raise ValueError("a draft was not approved")
        return self


class InvalidRow(_Frozen):
    """A stored row that is not one this VANTHOR can read: its name and the
    status it claims, so that a person can see it and take it away. It is
    never approved and never acted on."""

    id: str
    status: str


# ---------------------------------------------------------------- the text
def requirement_text(raw: str) -> str:
    """``raw`` as a requirement is stored: one line ending, no byte-order
    mark, no blank edges. Nothing else is changed: these are a person's
    words."""
    return normalize_text(raw).strip()


def why_not_requirement(text: str) -> str | None:
    """Why ``text`` (already through :func:`requirement_text`) can't be an
    assignment's requirement, in words, or None."""
    if not text:
        return "is empty"
    if len(text) > MAX_REQUIREMENT_CHARS:
        return f"is longer than {MAX_REQUIREMENT_CHARS} characters ({len(text)})"
    if not shown_as_stored(text):
        return (
            "holds characters a terminal does not draw (control characters, invisible or "
            "reordering characters). What is approved must be what can be read"
        )
    return None


def requirement_hash(text: str) -> str:
    """SHA-256 of a requirement's UTF-8 bytes."""
    return content_hash(text)


def title_text(raw: str) -> str:
    """``raw`` as a title is stored: on one line, single spaces."""
    return " ".join(raw.split())


def why_not_title(title: str) -> str | None:
    if not title or len(title) > MAX_ASSIGNMENT_TITLE_CHARS:
        return f"must be 1 to {MAX_ASSIGNMENT_TITLE_CHARS} characters on one line"
    if not shown_as_stored(title) or "\t" in title or "\n" in title:
        return "must hold only characters a terminal draws"
    return None
