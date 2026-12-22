"""``vanthor forge``: repositories a person registered, and engineering
assignments on them (ADR-0022, slices 1 to 5).

Four gates are here. What is behind them runs only where Forge's runs are
switched on (``VANTHOR_FORGE_RUNS``, off by default: whether a model gets
file tools at all is decision 7, and it is the founder's):

* ``forge repo add`` registers a dedicated checkout: which directory, which
  paths under it may ever be written, which agents work on it. It shows
  what it would store and asks.
* ``forge repo sandbox`` marks one registered repository of the workspace
  as the sandbox, or takes the mark away (``--clear``). Only an assignment
  on the sandbox may run with a hosted model provider (the founder's
  decision 5, 2026-12-01: "yes, sandbox repo only"). It shows what the
  mark means and asks: it is a person's consent, stored with an audit
  record, and no setting, no registration and no tool can give it.
* ``forge assign create`` stores a requirement, from a file a person names,
  as a draft. ``forge assign approve`` shows the requirement, the
  repository, the commit the checkout is at, the agents and the bounds, and
  asks. The approval is stored with all of that.

* ``forge plan show`` prints the plan the planner's task answered with,
  as a model's text, and ``forge plan approve`` asks (gate 2, decision 9).
  Only after it may a file of the checkout change.

* ``forge repo github`` links a registered repository to one GitHub
  repository and names the environment variable its token is read from
  (never the token). ``forge push`` is gate 3 (slice 5, section 20): it
  shows the diff, the verdict, the branch and the pull request's text,
  asks, records the intent, and only then sends anything: one commit on
  ``vanthor/<assignment>``, one draft pull request. **This module is the
  only one that reads the token and the only one that calls GitHub**, and
  a person types the command every time: the worker, a tool and a model
  never hold the token and can't cause a call.

**With Forge's runs switched off, an approval is stored and acts on
nothing**, as in slice 1: no task is queued, no agent is run, and a plan
can't be approved. With them on, ``assign approve`` queues one task for the
planner and ``plan approve`` one for the coder, each in the write that
approves. The worker runs them like every task (``vanthor agents
run-due``): no command here runs a model.

What a person looks at once files were written for an assignment:

* ``forge changes`` lists the rows of an assignment's change set.
* ``forge show`` prints the files it names and one unified diff, built by
  the harness from the text each file had before the assignment and the
  text it has now. A file that is not what its last row recorded is named
  as a problem and is in no patch.
* ``forge export`` writes that diff as a patch file, only to a path the
  person names, never over a file that exists, never into the checkout or
  VANTHOR's own directory. It applies nothing and runs nothing.

**A diff is model-written text.** It is printed like a requirement: every
row through ``terminal_safe`` and behind a gutter, broken by this command
at :data:`TEXT_COLUMNS`, between two lines that carry a token chosen for
that printing. The patch's hash is printed with the diff, and is the hash
of the bytes ``export`` writes.

What holds for every command here:

* **Only a person's command changes anything.** No tool reads or changes a
  repository or an assignment, and model output is never an argument. This
  module is the only one that imports the forge store.
* ``list`` and ``show`` only look. They open the database for reading only,
  create nothing and migrate nothing. A command that changes something
  looks with the same store for its checks, and opens the store that
  writes after its question.
* **A gate needs a person at a terminal** (ADR-0026, decision 13). The four
  gates (``assign approve``, ``plan approve``, ``push``, ``fix``) and the
  sandbox mark (``repo sandbox NAME``, when it sets the mark) ask their
  question only where both the input and the error stream are a terminal,
  and take no ``--yes``: the flag is refused before anything is looked up
  or shown. It used to be accepted with the ``--sha256`` that the matching
  ``show`` prints, which an agent with a shell can read and type as well
  as a person can. ``--sha256`` is still taken, as a pin and never as an
  answer: the gate refuses when the text is not the one with that hash,
  and asks its question all the same. The store compares what was shown
  again under its write lock.
* **A requirement is shown as data.** A person may have pasted it from an
  issue or an email. It is printed through ``terminal_safe``, behind a
  gutter, between two lines that carry a random token chosen for this
  printing, so no line of it can pass for a line of this command. The
  command breaks long lines itself, at :data:`TEXT_COLUMNS`, and puts a
  gutter in front of every row: a terminal that wrapped a long line would
  start the rest at the margin, with no gutter, where this command's own
  lines start. The first line says how many lines the text has.
* **VANTHOR never runs git.** The commit is read from plain files
  (:mod:`vanthor.forge.checkout`), before the question and once more after
  the answer: a checkout that moved in between approves nothing.
"""

from __future__ import annotations

import argparse
import contextlib
import json
import os
import re
import secrets
import unicodedata
from collections.abc import Callable, Iterator
from datetime import UTC, datetime
from decimal import Decimal, InvalidOperation
from pathlib import Path
from typing import TextIO, get_args

from pydantic import ValidationError

from vanthor.cli import security
from vanthor.cli.approval import confirm, confirm_in_person
from vanthor.cli.forge_run import LOCAL_ONLY, RUNS_OFF, SWITCH, provider_refusal
from vanthor.cli.report import AssignmentFacts
from vanthor.cli.secrets import stored_text_secrets, workspace_cleaner
from vanthor.cli.status import Waiting
from vanthor.cli.worker import read_store as read_agents
from vanthor.config.envfile import EnvFileError, read_variable
from vanthor.config.settings import Settings, env_name
from vanthor.core.errors import StorageError
from vanthor.forge import ci, github, github_logs
from vanthor.forge import files as checkout_files
from vanthor.forge.changeset import ChangeSet, assemble
from vanthor.forge.checkout import (
    CheckedOut,
    CheckoutError,
    checkout_root,
    read_checked_out,
)
from vanthor.memory.agents import AgentRecord
from vanthor.memory.forge import (
    CODER_PROCESS_PROVIDER,
    FINE_GRAINED_TOKEN_PATTERN,
    GIT_SHA_PATTERN,
    MAX_ASSIGNMENT_BYTES,
    MAX_CHECKOUT_PATH_CHARS,
    MAX_FILE_BYTES,
    MAX_FILES,
    MAX_FIX_ROUNDS,
    MAX_REQUIREMENT_CHARS,
    MAX_WRITES,
    NO_VERDICT,
    NOT_FULLY_SHOWN,
    PROTECTED_PATHS,
    PUSH_BRANCH_PREFIX,
    ROLES,
    SANDBOX_CLEARED,
    STAGES,
    Assignment,
    AssignmentConfig,
    AssignmentStatus,
    Change,
    Checks,
    FileRefused,
    FixRound,
    ForgeRepo,
    InvalidRow,
    Push,
    Remote,
    RepoConfig,
    Review,
    Roles,
    Stage,
    fix_commit_message,
    hosted_allowed,
    is_within,
    paths_overlap,
    plan_hash,
    push_branch,
    requirement_hash,
    requirement_text,
    sandbox_withdrawn,
    title_text,
    why_not_github,
    why_not_pattern,
    why_not_requirement,
    why_not_title,
    why_not_token_variable,
)
from vanthor.memory.knowledge import content_hash
from vanthor.memory.sqlite_agents import has_agent_tables
from vanthor.memory.sqlite_forge import SQLiteForgeStore, has_forge_tables
from vanthor.memory.sqlite_usage import limit_reached, read_assignment_usage
from vanthor.memory.store import IDENTIFIER_PATTERN, Scope
from vanthor.memory.usage import AssignmentUsage
from vanthor.observability.events import terminal_safe
from vanthor.security.secrets import redactor

EXIT_OK, EXIT_FAILED, EXIT_USAGE = 0, 1, 2
STATUSES: tuple[str, ...] = get_args(AssignmentStatus)
# What every line of a requirement is printed behind. No line this command
# prints about an assignment starts like this.
TEXT_GUTTER = "  | "
# What the rows after the first of a line that was too long are printed
# behind: the same line of the text, going on.
MORE_GUTTER = "  : "
# How many columns of a requirement go on one row. With the gutter that is
# 76, so a row fits a terminal 80 columns wide and the terminal never
# wraps one (ADR-0022, decision 35). A narrower terminal does wrap, and
# there the gutter is not on every row: read a requirement at 80 or more.
TEXT_COLUMNS = 72
_TAB_COLUMNS = 8
# The columns a terminal 80 wide has left after the widest label
# ("  title:        "), less one.
MAX_SHOWN_COLUMNS = 63
# A requirement of the longest length, in the widest encoding of UTF-8,
# and room for a byte-order mark and line endings.
MAX_REQUIREMENT_FILE_BYTES = 4 * MAX_REQUIREMENT_CHARS + 1024
# An amount as a person types it: plain digits. ``Decimal`` alone also
# takes digits of other scripts, underscores, exponents and "NaN".
_AMOUNT = re.compile(r"[0-9]+(\.[0-9]+)?")
_HASH = re.compile(r"[0-9a-f]{64}")
_TEXT_TOKEN_BYTES = 8
_NOT_BUILT = (
    "Here the approval is stored and nothing acts on it: no task is queued, no agent "
    "runs and nothing is written (ADR-0022, slice 1)."
)


_SWITCHED_OFF = (
    f"Forge's runs are switched off here ({SWITCH} is not set): whether a model gets file "
    "tools at all is the founder's decision (ADR-0022, decision 7). An assignment approved "
    "now stays `approved` and is never started: cancel it and create it again once runs "
    "are on."
)


# What a repository's sheet says about decision 5 (decided 2026-12-01:
# "yes, sandbox repo only"), at `repo show` and before both approvals.
_SANDBOX_YES = (
    "yes: what an assignment's agents read here may be sent to a hosted model provider "
    "(ADR-0022, decision 5)"
)
_SANDBOX_NO = f"no: an assignment here {LOCAL_ONLY}"


# The file a token is looked for in when the variable is not in the
# environment: the one of this name in the directory the command is run in.
ENV_FILE = ".env"
# A fine-grained personal access token of GitHub, by its shape. A classic
# token (``ghp_...``) reaches every repository of an account, and is
# refused: the founder's decision 2 is a token for one repository.
_FINE_GRAINED = re.compile(FINE_GRAINED_TOKEN_PATTERN[1:-1])
_GIT_SHA = re.compile(GIT_SHA_PATTERN[1:-1])
_NOT_PUSHED_HERE = (
    "Until the founder decides whose identity pushes and which rule protects the base "
    "branch (ADR-0022, decision 4), only the repository marked as the sandbox is pushed"
)


class _UsageError(Exception):
    """What was typed can't be used. Nothing was changed."""


# ---------------------------------------------------------------- the parser
def add_parser(actions: argparse._SubParsersAction[argparse.ArgumentParser]) -> None:
    forge = actions.add_parser(
        "forge",
        help="engineering assignments: register a repository's checkout, store a "
        "requirement, approve it, approve the plan, read and export what was written. "
        f"Nothing runs from an approval unless {SWITCH} is set",
    )
    groups = forge.add_subparsers(dest="forge_group", required=True)
    _add_repo_parser(groups)
    _add_assign_parser(groups)
    _add_plan_parser(groups)
    _add_change_parsers(groups)


def _add_roles(parser: argparse.ArgumentParser, *, default: str) -> None:
    for role in ROLES:
        parser.add_argument(
            f"--{role}", metavar="AGENT", help=f"the registered agent that is the {role}{default}"
        )


def _add_repo_parser(groups: argparse._SubParsersAction[argparse.ArgumentParser]) -> None:
    repo = groups.add_parser("repo", help="the checkouts assignments may be made on")
    verbs = repo.add_subparsers(dest="forge_action", required=True)

    add = verbs.add_parser(
        "add",
        help="register a dedicated checkout (shows what it stores and asks first). Never "
        "the directory you work in yourself",
    )
    add.add_argument("repo", metavar="NAME", help="the repository's name in this workspace")
    add.add_argument(
        "--path",
        required=True,
        metavar="DIR",
        help="the checkout: a directory made with `git worktree add` or `git clone`, for "
        "VANTHOR alone",
    )
    for option, text in (
        (
            "writable",
            "a path pattern that may be written, relative to the checkout (src/**, "
            "tests/*.py). Repeatable. With none, nothing is writable",
        ),
        (
            "protected",
            "a path pattern that is never writable, in addition to the built-in list "
            "(`vanthor forge repo show NAME` prints it). Repeatable",
        ),
        ("unreadable", "a path pattern no agent may read. Repeatable"),
    ):
        add.add_argument(f"--{option}", action="append", default=[], metavar="PATTERN", help=text)
    _add_roles(add, default=" for assignments on this repository, unless one names another")
    add.add_argument(
        "--yes",
        action="store_true",
        help="confirm without being asked (needed when there is no terminal)",
    )

    listing = verbs.add_parser("list", help="the repositories of this workspace")
    show = verbs.add_parser("show", help="one repository: its checkout, its paths, its agents")
    show.add_argument("repo", metavar="NAME")
    for parser in (listing, show):
        parser.add_argument("--json", action="store_true", help="print JSON")

    sandbox = verbs.add_parser(
        "sandbox",
        help="mark a registered repository as the sandbox of this workspace (shows what "
        "that means and asks first), or take the mark away with --clear. Only an "
        "assignment on the sandbox may run with a hosted model provider, which is then "
        "sent what its agents read (ADR-0022, decision 5); every other repository runs "
        "only with the mock provider or Ollama on this machine. One per workspace",
    )
    sandbox.add_argument("repo", metavar="NAME")
    sandbox.add_argument(
        "--clear",
        action="store_true",
        help="take the mark away: from the next run on, also of an assignment that is "
        "under way, nothing of this repository is sent to a hosted provider",
    )
    sandbox.add_argument(
        "--yes",
        action="store_true",
        help="not accepted when marking: this gate needs a person at a terminal (ADR-0026, "
        "decision 13). --clear asks nothing",
    )

    linking = verbs.add_parser(
        "github",
        help="link a registered repository to one GitHub repository and name the "
        "environment variable its token is read from (asks first), or take the link "
        "away. Stores a variable's NAME, never a token",
    )
    linking.add_argument("repo", metavar="NAME")
    linking.add_argument(
        "--repo",
        dest="github",
        metavar="OWNER/REPO",
        help="the GitHub repository an assignment's change set is pushed to",
    )
    linking.add_argument(
        "--token-env",
        metavar="VARIABLE",
        help="the NAME of the environment variable that holds the token, of the form "
        "VANTHOR_..._TOKEN (for example VANTHOR_SANDBOX_TOKEN). Never the token itself",
    )
    linking.add_argument(
        "--clear",
        action="store_true",
        help="take the link away: nothing of this repository is pushed until it is "
        "linked again. Asks nothing",
    )
    linking.add_argument("--yes", action="store_true", help="confirm linking without being asked")
    remove = verbs.add_parser(
        "remove",
        help="take a repository away: no draft on it can be approved. Works by the name "
        "alone, also for a stored row that is not valid. The name can be registered again",
    )
    remove.add_argument("repo", metavar="NAME")


def _add_assign_parser(groups: argparse._SubParsersAction[argparse.ArgumentParser]) -> None:
    assign = groups.add_parser("assign", help="assignments: a requirement for one repository")
    verbs = assign.add_subparsers(dest="forge_action", required=True)

    create = verbs.add_parser(
        "create", help="store a requirement as a draft. A draft authorizes nothing"
    )
    create.add_argument("repo", metavar="REPO", help="a registered repository")
    create.add_argument("--title", required=True, help="one line that names the assignment")
    create.add_argument(
        "--requirement-file",
        required=True,
        metavar="FILE",
        help=f"a UTF-8 text file with the requirement, at most {MAX_REQUIREMENT_CHARS} "
        "characters. It is stored as written and never changed afterwards",
    )
    _add_roles(create, default=" (default: the repository's)")
    create.add_argument(
        "--cost-limit",
        metavar="AMOUNT",
        help="what all runs of this assignment may cost together, in the currency of the "
        "price table. Enforced: every run of the assignment (the planner's, the coder's, "
        "the reviewer's) reserves against it in the usage ledger, and an assignment that "
        "has reached it fails with `cost_limit`. The agents' and the workspace's budgets "
        "apply as well. It needs a price for every model that may answer",
    )
    create.add_argument("--json", action="store_true", help="print JSON")

    listing = verbs.add_parser("list", help="assignments, newest first")
    listing.add_argument(
        "--status",
        choices=(*STATUSES, "all"),
        default="all",
        help="which assignments to list (default: all)",
    )
    listing.add_argument("--limit", type=int, default=100, help="how many to show (default 100)")
    listing.add_argument("--json", action="store_true", help="print JSON (without the texts)")

    show = verbs.add_parser(
        "show", help="one assignment: its requirement as data, and the sha256 that approves it"
    )
    show.add_argument("assignment", metavar="ID")
    show.add_argument("--json", action="store_true", help="print JSON, with the text as stored")

    approve = verbs.add_parser(
        "approve",
        help="approve one draft (shows the requirement, the repository, the commit and the "
        "agents, and asks first). Only a person does this",
    )
    approve.add_argument("assignment", metavar="ID")
    approve.add_argument(
        "--yes",
        action="store_true",
        help="not accepted: this gate needs a person at a terminal (ADR-0026, decision 13)",
    )
    approve.add_argument(
        "--sha256",
        metavar="HASH",
        help="the sha256 that `show` printed for the requirement, all 64 characters (`list` "
        "does not print it). A pin, not an answer: nothing is approved unless the text is "
        "the one with this hash, and the question is asked all the same",
    )

    cancel = verbs.add_parser(
        "cancel",
        help="cancel an assignment in any state. Final. Works by the ID alone, also for a "
        "stored row that is not valid",
    )
    cancel.add_argument("assignment", metavar="ID")


def _add_plan_parser(groups: argparse._SubParsersAction[argparse.ArgumentParser]) -> None:
    plan = groups.add_parser(
        "plan", help="the plan a planner wrote for an assignment: read it, approve it"
    )
    verbs = plan.add_subparsers(dest="forge_action", required=True)
    show = verbs.add_parser(
        "show", help="the plan as data (a model wrote it), and the sha256 that approves it"
    )
    show.add_argument("assignment", metavar="ID")
    show.add_argument("--json", action="store_true", help="print JSON, with the text as stored")
    approve = verbs.add_parser(
        "approve",
        help="approve the plan of one assignment (shows it and asks first). Only a person "
        "does this, and only after it may a file of the checkout be written",
    )
    approve.add_argument("assignment", metavar="ID")
    approve.add_argument(
        "--yes",
        action="store_true",
        help="not accepted: this gate needs a person at a terminal (ADR-0026, decision 13)",
    )
    approve.add_argument(
        "--sha256",
        metavar="HASH",
        help="the sha256 that `plan show` printed for the plan, all 64 characters. A pin, "
        "not an answer: nothing is approved unless the plan is the one with this hash, and "
        "the question is asked all the same",
    )


def _add_change_parsers(groups: argparse._SubParsersAction[argparse.ArgumentParser]) -> None:
    changes = groups.add_parser(
        "changes",
        help="the rows of an assignment's change set: each write of a file, in order",
    )
    recovery = changes.add_mutually_exclusive_group()
    recovery.add_argument(
        "--reconcile",
        action="store_true",
        help="after an interrupted write: record a batch whose files are all as intended, "
        "or drop one whose files are all untouched. Never edits the checkout",
    )
    recovery.add_argument(
        "--abandon",
        action="store_true",
        help="after an interrupted write that --reconcile can't resolve: end the batch "
        "and fail the assignment, after a yes at a terminal. Never edits the checkout",
    )
    show = groups.add_parser(
        "show",
        help="an assignment's change set: the files, and one diff of them as data, with "
        "the hash of the patch `export` writes",
    )
    for parser in (changes, show):
        parser.add_argument("assignment", metavar="ID")
        parser.add_argument("--json", action="store_true", help="print JSON")
    export = groups.add_parser(
        "export",
        help="write an assignment's change set as a patch file (`git apply` reads it). "
        "Applies nothing and runs nothing",
    )
    export.add_argument("assignment", metavar="ID")
    export.add_argument(
        "--to",
        required=True,
        metavar="FILE",
        help="the file to write. It must not exist, and it is never inside the checkout",
    )
    export.add_argument(
        "--sha256",
        metavar="HASH",
        help="the patch hash `forge show` printed, all 64 characters. Needed: nothing is "
        "written unless the patch is the one that was shown",
    )
    push = groups.add_parser(
        "push",
        help="gate 3: show an assignment's change set and, after a yes, send it to the "
        "linked GitHub repository as one commit on a branch vanthor/ID with one draft "
        "pull request. Never merges, never forces, never touches another branch",
    )
    push.add_argument("assignment", metavar="ID")
    push.add_argument(
        "--sha256",
        metavar="HASH",
        help="the patch hash `forge show` printed, all 64 characters: nothing is sent "
        "unless the change set is the one that was shown. A pin, not an answer: the "
        "question is asked all the same",
    )
    push.add_argument(
        "--yes",
        action="store_true",
        help="not accepted: this gate needs a person at a terminal (ADR-0026, decision 13)",
    )
    sync = groups.add_parser(
        "sync",
        help="read from GitHub how CI ended for the commit that was pushed, and record it. "
        "Reads only: starts, stops and changes nothing there. Also records a push that "
        "was made and not recorded",
    )
    sync.add_argument("assignment", metavar="ID")
    sync.add_argument(
        "--logs",
        action="store_true",
        help="for a failed job, also fetch the end of its log. GitHub serves logs from its "
        "log storage, another host than api.github.com: the token is not sent there. "
        "Without this, only the names of the failed jobs and steps are read",
    )
    sync.add_argument("--json", action="store_true", help="print JSON")
    fix = groups.add_parser(
        "fix",
        help="gate 3b: after CI failed, show what it reported and, after a yes, queue one "
        f"more task for the coder (a fix round, at most {MAX_FIX_ROUNDS}). Pushes nothing: "
        "`forge push` does, after the round",
    )
    fix.add_argument("assignment", metavar="ID")
    fix.add_argument(
        "--sha256",
        metavar="HASH",
        help="the hash of the failure text `forge show` and `forge sync` print, all 64 "
        "characters: the round is started only for the text that was shown. A pin, not "
        "an answer: the question is asked all the same",
    )
    fix.add_argument(
        "--yes",
        action="store_true",
        help="not accepted: this gate needs a person at a terminal (ADR-0026, decision 13)",
    )


def run(
    args: argparse.Namespace, settings: Settings, out: TextIO, err: TextIO, stdin: TextIO
) -> int:
    try:
        if args.forge_group == "changes":
            return _changes(args, settings, out, err, stdin)
        if args.forge_group == "show":
            return _show_changes(args, settings, out, err)
        if args.forge_group == "export":
            return _export(args, settings, out, err)
        if args.forge_group == "push":
            return _push(args, settings, out, err, stdin)
        if args.forge_group == "sync":
            return _sync(args, settings, out, err)
        if args.forge_group == "fix":
            return _fix(args, settings, out, err, stdin)
        if args.forge_group == "plan":
            if args.forge_action == "approve":
                return _plan_approve(args, settings, out, err, stdin)
            return _plan_show(args, settings, out, err)
        if args.forge_group == "repo":
            if args.forge_action == "add":
                return _repo_add(args, settings, out, err, stdin)
            if args.forge_action == "remove":
                return _repo_remove(args, settings, out)
            if args.forge_action == "sandbox":
                return _repo_sandbox(args, settings, out, err, stdin)
            if args.forge_action == "github":
                return _repo_github(args, settings, out, err, stdin)
            return _repo_view(args, settings, out, err)
        if args.forge_action == "create":
            return _create(args, settings, out, err)
        if args.forge_action == "approve":
            return _approve(args, settings, out, err, stdin)
        if args.forge_action == "cancel":
            return _cancel(args, settings, out)
        if args.forge_action == "show":
            return _show(args, settings, out, err)
        return _list(args, settings, out, err)
    except _UsageError as exc:
        print(terminal_safe(f"error: {exc}"), file=err)
        return EXIT_USAGE
    except (StorageError, CheckoutError) as exc:
        print(terminal_safe(f"error: {exc.message}"), file=err)
        return EXIT_FAILED


# ---------------------------------------------------------------- stores
def read_store(path: Path) -> SQLiteForgeStore | None:
    """The store to look with, or None when there is nothing to read.
    Looking creates no database and migrates none."""
    return SQLiteForgeStore(path, read_only=True) if has_forge_tables(path) else None


# The states in which an assignment waits for a person, with the command
# that shows what is to be decided and the commands that decide it
# (ADR-0024, section 7.2). ``pushed`` and ``checks_passed`` are not here:
# what comes next there happens on GitHub (CI, a merge), not in VANTHOR.
_WAITING: tuple[tuple[AssignmentStatus, str, str, str, tuple[str, ...]], ...] = (
    (
        "draft",
        "forge.requirement",
        "Forge requirement to approve",
        "vanthor forge assign show {id}",
        ("vanthor forge assign approve {id}", "vanthor forge assign cancel {id}"),
    ),
    (
        "plan_ready",
        "forge.plan",
        "Forge plan to approve",
        "vanthor forge plan show {id}",
        ("vanthor forge plan approve {id}", "vanthor forge assign cancel {id}"),
    ),
    (
        "ready",
        "forge.push",
        "Forge change set to push or export",
        "vanthor forge show {id}",
        ("vanthor forge push {id}", "vanthor forge export {id} --to FILE --sha256 HASH"),
    ),
    (
        "checks_failed",
        "forge.fix",
        "Forge CI failed: a fix round, or cancel",
        "vanthor forge show {id}",
        ("vanthor forge fix {id}", "vanthor forge assign cancel {id}"),
    ),
    (
        "failed",
        "forge.failed",
        "Forge assignment failed and holds its checkout",
        "vanthor forge assign show {id}",
        ("vanthor forge assign cancel {id}",),
    ),
)


# How many assignments of one status the operator view is handed. One more
# line says so when this many were found.
WAITING_LIMIT = 1000


def waiting(path: Path, scope: Scope) -> tuple[Waiting, ...]:
    """The assignments that wait for a person, for ``vanthor status`` and
    ``vanthor inbox`` (ADR-0024, section 7). A look: the store is opened for
    reading only, and what is returned names commands and runs none. The
    title is a person's text, and no requirement, plan or diff is in it."""
    store = read_store(path)
    if store is None:
        return ()
    found: list[Waiting] = []
    for status, kind, what, show, answers in _WAITING:
        rows = store.list_assignments(scope, status=status, limit=WAITING_LIMIT)
        for row in rows:
            if isinstance(row, InvalidRow):
                # The ID of a row that can't be read is whatever the row
                # holds. A command is put together from it only when it is a
                # name VANTHOR could have stored: a line that says "answer:"
                # is one a person copies into a shell (decision 71).
                named = re.fullmatch(IDENTIFIER_PATTERN, row.id) is not None
                found.append(
                    Waiting(
                        kind="forge.invalid",
                        id=row.id if named else "(its stored ID is not a name a command takes)",
                        what="Forge assignment that can't be read, and is never approved",
                        show="vanthor forge assign list",
                        answers=(f"vanthor forge assign cancel {row.id}",) if named else (),
                    )
                )
                continue
            found.append(
                Waiting(
                    kind=kind,
                    id=row.id,
                    what=what,
                    detail=f"{row.repo}: {row.title}",
                    show=show.format(id=row.id),
                    answers=tuple(answer.format(id=row.id) for answer in answers),
                    since=row.created_at,
                )
            )
        if len(rows) >= WAITING_LIMIT:
            # Said, not left out: a count that stops at the limit would read
            # as the whole number (decision 66).
            found.append(
                Waiting(
                    kind="forge.more",
                    id=status,
                    what=f"More assignments may wait than the {WAITING_LIMIT} listed, in status",
                    show=f"vanthor forge assign list --status {status} --limit {WAITING_LIMIT}",
                )
            )
    return tuple(found)


def report_facts(settings: Settings, assignment_id: str) -> AssignmentFacts | None:
    """One assignment for ``vanthor report`` (ADR-0024, section 9.3 and
    decision 120): stored names and times, and the lines `forge show`
    prints about the review, the push and CI, which are the harness's words.
    A look. No plan, no diff, no reviewer's reason and no CI log is handed
    over: each is a model's text or output of code that ran elsewhere. The
    review is said without comparing it with the checkout as it is now
    (`forge show` does that): a report reads rows and opens no checkout."""
    store, scope = read_store(settings.database_path()), settings.scope()
    assignment = None if store is None else store.get_assignment(scope, assignment_id)
    if assignment is None:
        return None
    tasks: list[tuple[str, str]] = []
    for name in STAGES:
        stage = _stage(settings, assignment_id, name)
        if stage is not None:
            tasks.append((f"the {name} stage", stage.task_id))
    review = _review(settings, assignment_id)
    if isinstance(review, Review) and review.task_id:
        tasks.append(("the review", review.task_id))
    try:
        rounds: tuple[FixRound, ...] | None = _rounds_of(settings, assignment_id)
    except StorageError:
        rounds = None
    for fix in rounds or ():
        tasks.append((f"fix round {fix.round}", fix.task_id))
    seen: set[str] = set()
    unique = [
        (what, task)
        for what, task in tasks
        if not (task in seen or seen.add(task))  # type: ignore[func-returns-value]
    ]
    push = _push_of(settings, assignment_id)
    stored = None
    if isinstance(review, Review) and review.fully_shown:
        # The word as it is stored, with the hash the reviewer was shown
        # taken as the change set's: nothing on disk is read here.
        stored = review.shown_sha256 or None
    lines = [
        *_review_lines(review, stored),
        *_push_lines(push),
        *_checks_lines(assignment, push, _checks_of(settings, assignment_id), rounds),
    ]
    if isinstance(review, Review) and review.outcome == "verdict":
        lines.insert(
            1,
            "the verdict is as it is stored: this report did not compare the change set on "
            f"disk with what the reviewer was shown (`vanthor forge show {assignment.id}` does)",
        )
    approval = assignment.approval
    return AssignmentFacts(
        id=assignment.id,
        repo=assignment.repo,
        title=assignment.title,
        requirement=assignment.requirement,
        requirement_sha256=assignment.requirement_sha256,
        status=assignment.status,
        created_at=assignment.created_at,
        created_by=assignment.created_by,
        approved_at=assignment.approved_at,
        approved_by=assignment.approved_by,
        cancelled_at=assignment.cancelled_at,
        cancelled_by=assignment.cancelled_by,
        base_commit="" if approval is None else approval.base_commit,
        tasks=tuple(unique),
        facts=tuple(line.strip() for line in lines if line.strip()),
    )


def checkouts(path: Path, scope: Scope) -> tuple[str, ...]:
    """The registered checkouts of a workspace, for a command that writes a
    file a person named and must not write it into one (``vanthor audit
    export``, ``vanthor report``: ADR-0024, decision 121). A look. The
    store stays this module's: the caller is handed paths."""
    store = read_store(path)
    if store is None:
        return ()
    return tuple(repo.path for repo in store.list_repos(scope) if not isinstance(repo, InvalidRow))


def open_store(path: Path) -> SQLiteForgeStore:
    """The store a change is written with. Opening it brings an older
    database up to date, so it is opened after the checks and the question."""
    return SQLiteForgeStore(path)


def _agent(settings: Settings, agent_id: str) -> AgentRecord | None:
    """A registered agent, looked up without changing anything."""
    path = settings.database_path()
    if not has_agent_tables(path):
        return None
    return read_agents(path).get_agent(settings.scope(), agent_id)


def _confirmed(question: str, args: argparse.Namespace, stdin: TextIO, err: TextIO) -> str | None:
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


# The gates of Forge (ADR-0026, decision 13): the requirement, the plan, the
# push, a fix round, and the sandbox mark. What they have in common is that
# a yes lets a model's work go on, or lets text leave the machine, with
# nobody asked again.
NEEDS_PERSON = "this gate needs a person at a terminal"


def _refuse_yes(args: argparse.Namespace, command: str) -> None:
    """Refuse ``--yes`` at a gate, before anything is looked up or shown.

    The flag is still parsed, so that the refusal can say why instead of
    argparse saying "unrecognized arguments".
    """
    if args.yes:
        raise _UsageError(
            f"{NEEDS_PERSON}: `vanthor forge {command}` takes no --yes. A flag can be "
            "typed by a script or by an agent with a shell as well as by a person, so it "
            "is not an answer here (ADR-0026, decision 13). Type the command without "
            "--yes in your own terminal, read what it prints and answer its question. "
            "Nothing was changed"
        )


def _confirmed_in_person(question: str, stdin: TextIO, err: TextIO) -> str | None:
    """The question of a gate. It is handed no arguments of the command
    line: nothing typed there can be its answer."""
    approved, method = confirm_in_person(question, stdin=stdin, err=err)
    if approved:
        return method
    reason = (
        f"there is no terminal to ask on, and {NEEDS_PERSON}: type the command in your own terminal"
        if method == "non_interactive"
        else "not confirmed"
    )
    print(f"Nothing was changed ({reason}).", file=err)
    return None


def _roles(args: argparse.Namespace, settings: Settings) -> Roles:
    named = {role: getattr(args, role) or "" for role in ROLES}
    for role, agent in named.items():
        if agent and re.fullmatch(IDENTIFIER_PATTERN, agent) is None:
            raise _UsageError(f"--{role} must be an agent's name")
        if agent and _agent(settings, agent) is None:
            raise StorageError(f"there is no agent {agent} for {settings.scope()}")
    return Roles(**named)


# ---------------------------------------------------------------- repositories
def _patterns(args: argparse.Namespace) -> RepoConfig:
    for option in ("writable", "protected", "unreadable"):
        for pattern in getattr(args, option):
            problem = why_not_pattern(pattern)
            if problem is not None:
                raise _UsageError(f"--{option} {pattern!r}: a path pattern {problem}")
    try:
        return RepoConfig(
            writable=tuple(args.writable),
            protected=tuple(args.protected),
            unreadable=tuple(args.unreadable),
        )
    except ValidationError as exc:
        raise _UsageError(_first_problem(exc)) from None


def _first_problem(error: ValidationError) -> str:
    """The first thing a validation refused, in its own words and without
    the value."""
    first = error.errors(include_url=False, include_input=False)[0]
    where = ".".join(str(part) for part in first["loc"])
    return f"{where}: {first['msg']}".removeprefix(": ")


def _root(settings: Settings, typed: str) -> Path:
    """The checkout a person named, checked: a git checkout of its own
    that has nothing to do with where VANTHOR keeps its data."""
    root = checkout_root(Path(typed).expanduser())
    if len(str(root)) > MAX_CHECKOUT_PATH_CHARS:
        raise _UsageError(f"--path must be at most {MAX_CHECKOUT_PATH_CHARS} characters")
    try:
        data = settings.database_path().parent.resolve()
    except (OSError, RuntimeError):
        data = settings.database_path().parent
    if paths_overlap(str(data), str(root)):
        raise StorageError(
            "that checkout holds, or is inside, the directory VANTHOR keeps its database, "
            "its audit key and its stop file in. An assignment's files and the harness's "
            "own are never in one directory"
        )
    return root


def _at(checked: CheckedOut) -> str:
    return checked.commit + (
        f" (branch {checked.branch})" if checked.branch else " (a commit, not a branch)"
    )


def _repo_lines(name: str, path: str, config: RepoConfig, status: str = "") -> list[str]:
    def listed(patterns: tuple[str, ...], none: str) -> str:
        return ", ".join(patterns) if patterns else none

    roles = [f"{role} {agent}" for role, agent in config.roles.named() if agent]
    return [
        f"Repository {name}" + (f" ({status})" if status else ""),
        f"  checkout:     {path}",
        f"  writable:     {listed(config.writable, '(nothing: no pattern, no write)')}",
        f"  protected:    {listed(config.all_protected(), '')}",
        "                (never writable, even inside a writable pattern)",
        f"  unreadable:   {listed(config.unreadable, '(none added)')}",
        f"  agents:       {', '.join(roles) if roles else '(none: an assignment names its own)'}",
        # A removed repository is nobody's sandbox, whatever its row holds.
        "  sandbox:      "
        + (_SANDBOX_YES if config.sandbox and status in ("", "registered") else _SANDBOX_NO),
    ]


def _repo_json(repo: ForgeRepo | InvalidRow, remote: Remote | None = None) -> dict[str, object]:
    if isinstance(repo, InvalidRow):
        return {"name": repo.id, "valid": False, "status": repo.status}
    linked = remote is not None and remote.linked_to(repo)
    return {
        "name": repo.name,
        "valid": True,
        "status": repo.status,
        "path": repo.path,
        "writable": list(repo.config.writable),
        "protected": list(repo.config.all_protected()),
        "protected_builtin": list(PROTECTED_PATHS),
        "unreadable": list(repo.config.unreadable),
        "sandbox": repo.status == "registered" and repo.config.sandbox,
        # The linked GitHub repository, and the NAME of the variable its
        # token is read from. Never a value, and not whether one is set.
        "github": remote.slug if remote is not None and linked else None,
        "token_env": remote.token_env if remote is not None and linked else None,
        **{role: agent or None for role, agent in repo.config.roles.named()},
        "revision": repo.revision,
        "created_at": repo.created_at.isoformat(),
        "updated_at": repo.updated_at.isoformat(),
    }


def _repo_add(
    args: argparse.Namespace, settings: Settings, out: TextIO, err: TextIO, stdin: TextIO
) -> int:
    path, scope = settings.database_path(), settings.scope()
    if re.fullmatch(IDENTIFIER_PATTERN, args.repo) is None:
        raise _UsageError(
            "a repository's name must be 1 to 64 letters, digits, dots, dashes or "
            "underscores, and start with a letter or a digit"
        )
    patterns = _patterns(args)
    config = RepoConfig(
        writable=patterns.writable,
        protected=patterns.protected,
        unreadable=patterns.unreadable,
        roles=_roles(args, settings),
    )
    root = _root(settings, args.path)
    # Read now, so that a checkout VANTHOR can't read is found at
    # registration and not at the first approval.
    checked = read_checked_out(root)
    # Looked up among the stored rows, so that a removed row that is not
    # valid does not keep its name from being registered again.
    existing = _stored_repo(settings, args.repo)
    if existing is not None and existing.status != "removed":
        raise StorageError(
            f"there already is a repository {args.repo} for {scope}: `vanthor forge repo "
            f"remove {args.repo}` takes it away, and then it can be registered again"
        )
    # Said before the question (the store looks again under its lock): a
    # directory inside another registered one is not a checkout of its own.
    reader = read_store(path)
    for other in () if reader is None else reader.list_repos(scope):
        if (
            isinstance(other, ForgeRepo)
            and other.status == "registered"
            and other.name != args.repo
            and paths_overlap(str(root), other.path)
        ):
            raise StorageError(
                f"that checkout is, is inside, or holds the checkout of repository "
                f"{other.name}: one directory is one repository, and a checkout inside "
                "another is not one of its own"
            )
    for line in (
        *_repo_lines(args.repo, str(root), config),
        f"  now at:       {_at(checked)}",
        "  This is the consent an approved assignment's agents will act on: this directory "
        "may be read, and what matches a writable pattern may be written. In this version "
        "nothing reads or writes it yet, except this command reading which commit it is at.",
        "  It must be a checkout only VANTHOR works in. Uncommitted work in it would be "
        "overwritten by a later version.",
    ):
        print(terminal_safe(line), file=err)
    method = _confirmed(f"Register repository {args.repo} for {scope}?", args, stdin, err)
    if method is None:
        return EXIT_FAILED
    key = security.open_argument_key(path)
    stored = open_store(path).register_repo(
        scope,
        args.repo,
        path=str(root),
        config=config,
        actor=security.actor(),
        confirmation=method,
        digest_key=key,
    )
    print(terminal_safe(f"Registered repository {stored.name} for {scope}."), file=out)
    print(
        terminal_safe(
            f"  `vanthor forge assign create {stored.name} --title ... --requirement-file "
            "FILE` stores a requirement for it."
        ),
        file=out,
    )
    return EXIT_OK


def _repo_remove(args: argparse.Namespace, settings: Settings, out: TextIO) -> int:
    """By the name and nothing else: the row is not read as a repository
    first. One that does not parse is one a person needs to be able to take
    away."""
    path, scope = settings.database_path(), settings.scope()
    if not has_forge_tables(path):
        raise StorageError(f"there is no repository {args.repo} for {scope}")
    changed = open_store(path).remove_repo(scope, args.repo, actor=security.actor())
    if not changed:
        print(
            terminal_safe(f"Nothing to change: repository {args.repo} is already removed."),
            file=out,
        )
        return EXIT_OK
    print(
        terminal_safe(
            f"Repository {args.repo} is removed. No draft on it can be approved. Its "
            "assignments are not cancelled by this: `vanthor forge assign cancel ID` does that."
        ),
        file=out,
    )
    return EXIT_OK


def _repo_sandbox(
    args: argparse.Namespace, settings: Settings, out: TextIO, err: TextIO, stdin: TextIO
) -> int:
    """Mark a repository as the sandbox, or take the mark away. The mark
    is the founder's decision 5 made concrete: "yes, sandbox repo only".

    Setting it widens what may leave the machine, so it shows what it
    means and asks. It asks as a gate does (ADR-0026, decision 13): only a
    person at a terminal answers, and ``--yes`` is refused. The mark is the
    consent to a repository's text being sent to a hosted model provider,
    and setting it again after a ``--clear`` lets an assignment that was
    approved while it was marked go on, with no other question in between.
    Clearing it only narrows, so it asks nothing, like ``repo remove``."""
    if not args.clear:
        _refuse_yes(args, "repo sandbox")
    path, scope = settings.database_path(), settings.scope()
    found = _stored_repo(settings, args.repo)
    if found is None:
        raise StorageError(f"there is no repository {args.repo} for {scope}")
    if isinstance(found, InvalidRow) or found.status != "registered":
        raise StorageError(
            f"repository {args.repo} is not a registered repository this VANTHOR can read: "
            "only a registered repository is, or stops being, the sandbox"
        )
    if args.clear:
        if not found.config.sandbox:
            print(
                terminal_safe(
                    f"Nothing to change: repository {found.name} is not marked as the sandbox."
                ),
                file=out,
            )
            return EXIT_OK
        open_store(path).mark_sandbox(
            scope,
            found.name,
            sandbox=False,
            actor=security.actor(),
            confirmation="not_asked",
            digest_key=security.open_argument_key(path),
        )
        for line in (
            f"Repository {found.name} is not the sandbox any more. An assignment approved on "
            f"it from now on {LOCAL_ONLY}.",
            "  Every assignment that was approved as the sandbox's is stopped, with any "
            "provider: no run of it is started (a planner's or a coder's assignment fails "
            "with `sandbox_cleared`, a review ends without a verdict), and a run that is "
            "going on now is refused every further read and write of the checkout.",
            "  What a run was already sent can't be taken back, and a model call that is "
            "under way is not interrupted: `vanthor stop` and `vanthor forge assign cancel "
            "ID` end a run.",
        ):
            print(terminal_safe(line), file=out)
        return EXIT_OK
    if found.config.sandbox:
        print(
            terminal_safe(
                f"Nothing to change: repository {found.name} is already marked as the sandbox."
            ),
            file=out,
        )
        return EXIT_OK
    # Said before the question. The store looks again under its lock.
    reader = read_store(path)
    for other in () if reader is None else reader.list_repos(scope):
        if (
            isinstance(other, ForgeRepo)
            and other.status == "registered"
            and other.name != found.name
            and other.config.sandbox
        ):
            raise StorageError(
                f"repository {other.name} is the sandbox of {scope}, and a workspace has "
                f"one: `vanthor forge repo sandbox {other.name} --clear` takes its mark "
                "away first"
            )
    for line in (
        *_repo_lines(found.name, found.path, found.config)[:-1],
        "  Marking this repository as the sandbox means: for an assignment approved on it "
        "from now on, an agent may use a model provider that is not on this machine (the "
        "Anthropic provider, Ollama on another host, the router). Every file such an agent "
        "reads here, except what is unreadable, and every diff its reviewer is shown, is "
        "then sent to that provider. That can't be taken back once it is sent.",
        "  Mark only a throwaway repository with nothing of value in it. Never an "
        "employer's code, and not VANTHOR's own repository: the founder's decision "
        "(ADR-0022, decision 5, 2026-12-01) is the sandbox repository only.",
        f"  It switches nothing on: runs still need {SWITCH}, a stored policy rule and "
        "both approvals. `--clear` takes the mark away, and stops every assignment that was "
        "approved as the sandbox's.",
    ):
        print(terminal_safe(line), file=err)
    method = _confirmed_in_person(
        f"Mark repository {found.name} as the sandbox of {scope}, whose text may be sent "
        "to a hosted model provider?",
        stdin,
        err,
    )
    if method is None:
        return EXIT_FAILED
    open_store(path).mark_sandbox(
        scope,
        found.name,
        sandbox=True,
        actor=security.actor(),
        confirmation=method,
        # The registration as it was printed above. The store compares it
        # under its write lock: a name removed and registered again while
        # the question was open is not marked.
        expected_revision=found.revision,
        digest_key=security.open_argument_key(path),
    )
    print(
        terminal_safe(
            f"Repository {found.name} is the sandbox of {scope}. An assignment approved on "
            "it from now on may run with a hosted model provider. One that is already "
            "approved stays local: cancel it and create it again."
        ),
        file=out,
    )
    return EXIT_OK


def _remote(settings: Settings, repo: ForgeRepo) -> Remote | None:
    """The GitHub repository linked to ``repo``, looked up without
    changing anything. A link that can't be read is no link."""
    store = read_store(settings.database_path())
    if store is None:
        return None
    try:
        return store.get_remote(settings.scope(), repo.name)
    except StorageError:
        return None


def _token_source(variable: str, checkout: str) -> tuple[str, str]:
    """The token a person stored under ``variable``, and where it was
    found, in words. **The one place a token is read** (ADR-0022, sections
    8 and 20.3), called at the moment of a push or of a sync (the two
    commands that speak to GitHub) and by nothing else.

    First the process environment. If the variable is not set there, the
    file ``.env`` of the directory the command is run in, read by hand
    for that one name (:mod:`vanthor.config.envfile`): nothing of the
    file is loaded into the environment, expanded or executed. Never a
    ``.env`` inside the checkout: that directory is where agents write.

    Raises :class:`StorageError` with words that never hold the value.
    """
    value, where = os.environ.get(variable, ""), "the environment"
    if not value:
        here = Path.cwd()
        try:
            inside = is_within(here.resolve(), Path(checkout).resolve())
        except (OSError, RuntimeError):
            inside = True
        if inside:
            raise StorageError(
                f"{variable} is not set in the environment, and {ENV_FILE} is not read from "
                "inside an assignment's checkout: run the command from the directory your "
                f"own {ENV_FILE} is in, or set the variable"
            )
        try:
            value = read_variable(here / ENV_FILE, variable) or ""
        except EnvFileError as exc:
            raise StorageError(f"the token can't be read: {exc}") from None
        where = f"{ENV_FILE} in this directory"
    if not value:
        raise StorageError(
            f"there is no token: {variable} is not set in the environment and not in a file "
            f"{ENV_FILE} in this directory (a line `{variable}=...`). Nothing was sent"
        )
    if _FINE_GRAINED.fullmatch(value) is None:
        raise StorageError(
            f"the value of {variable} (from {where}) is not a fine-grained GitHub token: "
            "those start with github_pat_. A classic token reaches every repository of an "
            "account and is not used. Nothing was sent"
        )
    return value, where


def _github_line(remote: Remote | None, repo: ForgeRepo) -> str:
    """What a repository's sheet says about GitHub: the linked repository
    and the variable's name. Not whether a token is set: the token is
    read at a push and at no other moment."""
    if remote is None or not remote.linked_to(repo):
        return (
            "  github:       (none linked: `vanthor forge repo github "
            f"{repo.name} --repo OWNER/REPO --token-env VARIABLE` links one)"
        )
    return (
        f"  github:       {remote.slug}, pushed to only by `vanthor forge push`, with the "
        f"token in {remote.token_env}"
    )


def _repo_github(
    args: argparse.Namespace, settings: Settings, out: TextIO, err: TextIO, stdin: TextIO
) -> int:
    """Link a registered repository to a GitHub repository, or take the
    link away. Linking is consent to something leaving the machine (a
    push, later), so it shows what it means and asks. Taking it away only
    narrows, and asks nothing."""
    path, scope = settings.database_path(), settings.scope()
    found = _stored_repo(settings, args.repo)
    if found is None:
        raise StorageError(f"there is no repository {args.repo} for {scope}")
    if args.clear:
        if args.github or args.token_env:
            raise _UsageError("--clear takes the link away: it goes with no other option")
        if not has_forge_tables(path) or not open_store(path).unlink_github(
            scope, args.repo, actor=security.actor()
        ):
            print(
                terminal_safe(
                    f"Nothing to change: repository {args.repo} is not linked to GitHub."
                ),
                file=out,
            )
            return EXIT_OK
        print(
            terminal_safe(
                f"Repository {args.repo} is not linked to GitHub any more. Nothing of it is "
                "pushed until it is linked again. What was pushed before stays on GitHub: "
                "VANTHOR deletes nothing there."
            ),
            file=out,
        )
        return EXIT_OK
    if isinstance(found, InvalidRow) or found.status != "registered":
        raise StorageError(
            f"repository {args.repo} is not a registered repository this VANTHOR can read: "
            "only a registered repository is linked to GitHub"
        )
    if not args.github or not args.token_env:
        raise _UsageError(
            "linking needs --repo OWNER/REPO and --token-env VARIABLE (the NAME of the "
            "environment variable that holds the token, never the token)"
        )
    owner, slash, name = args.github.partition("/")
    problem = "write it as OWNER/REPO" if not slash else why_not_github(owner, name)
    if problem is not None:
        raise _UsageError(f"--repo: {problem}")
    problem = why_not_token_variable(args.token_env)
    if problem is None and args.token_env in {env_name(field) for field in Settings.model_fields}:
        problem = "is one of VANTHOR's own settings"
    if problem is not None:
        # Not echoed: someone may have pasted the token itself here.
        raise _UsageError(f"--token-env {problem}")
    existing = _remote(settings, found)
    if existing is not None and existing.linked_to(found):
        raise StorageError(
            f"repository {found.name} is linked to {existing.slug} already: `vanthor forge "
            f"repo github {found.name} --clear` takes the link away first"
        )
    for line in (
        *_repo_lines(found.name, found.path, found.config),
        f"  github:       {owner}/{name}",
        f"  token from:   the environment variable {args.token_env}, or a line "
        f"`{args.token_env}=...` in the file {ENV_FILE} of the directory `vanthor forge push` "
        "is run in. VANTHOR stores this name and never the token.",
        "  Linking means: `vanthor forge push ID`, typed by a person and confirmed each "
        "time, may send an assignment's change set to that GitHub repository: one commit "
        f"on a new branch {PUSH_BRANCH_PREFIX}ID and one draft pull request against the "
        "branch the checkout was on. VANTHOR can't merge, can't force, and creates no "
        "other branch. The worker and the agents never hold the token.",
        "  That is VANTHOR's promise about itself, not about the token: a token that can "
        "push a branch can push any branch of its repository. Use a fine-grained token "
        "for this one repository only (Contents and Pull requests: read and write, "
        "Actions and Metadata: read), expiring within 90 days, and a private throwaway "
        "repository.",
        f"  {_NOT_PUSHED_HERE}."
        + ("" if found.config.sandbox else f" Repository {found.name} is not marked."),
    ):
        print(terminal_safe(line), file=err)
    method = _confirmed(
        f"Link repository {found.name} of {scope} to github.com/{owner}/{name}?",
        args,
        stdin,
        err,
    )
    if method is None:
        return EXIT_FAILED
    stored = open_store(path).link_github(
        scope,
        found.name,
        owner=owner,
        github_name=name,
        token_env=args.token_env,
        # The registration as it was printed above, compared under the
        # store's write lock.
        expected_revision=found.revision,
        actor=security.actor(),
        confirmation=method,
    )
    print(
        terminal_safe(
            f"Repository {found.name} is linked to {stored.slug}. `vanthor forge push ID` "
            f"pushes a ready assignment's change set there, with the token in "
            f"{stored.token_env}."
        ),
        file=out,
    )
    return EXIT_OK


def _stored_repo(settings: Settings, name: str) -> ForgeRepo | InvalidRow | None:
    """The stored row with this name, valid or not, or None."""
    store = read_store(settings.database_path())
    for repo in () if store is None else store.list_repos(settings.scope()):
        if (repo.id if isinstance(repo, InvalidRow) else repo.name) == name:
            return repo
    return None


def _repo_view(args: argparse.Namespace, settings: Settings, out: TextIO, err: TextIO) -> int:
    store, scope = read_store(settings.database_path()), settings.scope()
    stored = () if store is None else store.list_repos(scope)
    if args.forge_action == "list":
        if args.json:
            listed = [
                _repo_json(repo, None if isinstance(repo, InvalidRow) else _remote(settings, repo))
                for repo in stored
            ]
            print(json.dumps({"repos": listed}, indent=2), file=out)
            return EXIT_OK
        print(terminal_safe(f"Repositories for {scope}:"), file=out)
        if not stored:
            print("  (none: `vanthor forge repo add NAME --path DIR` registers one)", file=out)
        for repo in stored:
            line = (
                f"  {repo.id:<20} {repo.status:<11} NOT VALID (`vanthor forge repo remove "
                f"{repo.id}` takes it away)"
                if isinstance(repo, InvalidRow)
                else f"  {repo.name:<20} {repo.status:<11} {len(repo.config.writable)} "
                f"writable pattern(s)  {repo.path}"
                + ("  (the sandbox)" if repo.status == "registered" and repo.config.sandbox else "")
            )
            print(terminal_safe(line), file=out)
        return EXIT_OK
    found = _stored_repo(settings, args.repo)
    if found is None:
        raise StorageError(f"there is no repository {args.repo} for {scope}")
    if args.json:
        remote = None if isinstance(found, InvalidRow) else _remote(settings, found)
        print(json.dumps(_repo_json(found, remote), indent=2), file=out)
        return EXIT_OK
    if isinstance(found, InvalidRow):
        print(
            terminal_safe(
                f"Repository {found.id} ({found.status}, NOT VALID)\n"
                "  problem:      the stored row is not a registration this VANTHOR can read. "
                "No assignment on it can be approved\n"
                f"  to remove:    `vanthor forge repo remove {found.id}`",
                keep="\n",
            ),
            file=out,
        )
        return EXIT_OK
    for line in _repo_lines(found.name, found.path, found.config, found.status):
        print(terminal_safe(line), file=out)
    print(terminal_safe(_github_line(_remote(settings, found), found)), file=out)
    if found.status == "registered":
        # Looked at, not relied on: the row is what is registered.
        try:
            now_at = _at(read_checked_out(checkout_root(Path(found.path))))
        except CheckoutError as exc:
            now_at = f"can't be read: {exc.message}"
        print(terminal_safe(f"  now at:       {now_at}"), file=out)
    return EXIT_OK


# ---------------------------------------------------------------- assignments
def _requirement_file(typed: str) -> str:
    """The requirement, from the file a person named. Only this command
    reads it, once, with a bound."""
    path = Path(typed).expanduser()
    if path.is_symlink() or not path.is_file():
        raise _UsageError(f"--requirement-file: {typed} is not a file (a link is not followed)")
    try:
        with open(path, "rb") as handle:
            data = handle.read(MAX_REQUIREMENT_FILE_BYTES + 1)
    except OSError as exc:
        raise _UsageError(
            f"--requirement-file: {typed} can't be read: {exc.strerror or exc}"
        ) from None
    if len(data) > MAX_REQUIREMENT_FILE_BYTES:
        raise _UsageError(
            f"--requirement-file: a requirement is at most {MAX_REQUIREMENT_CHARS} characters"
        )
    try:
        text = requirement_text(data.decode("utf-8"))
    except UnicodeDecodeError:
        raise _UsageError("--requirement-file: the file is not UTF-8 text") from None
    problem = why_not_requirement(text)
    if problem is not None:
        raise _UsageError(f"--requirement-file: the requirement {problem}")
    return text


def _cost_limit(typed: str | None) -> Decimal | None:
    if typed is None:
        return None
    problem = _UsageError("--cost-limit must be an amount in plain digits, for example 2.50")
    if not typed.isascii() or _AMOUNT.fullmatch(typed) is None:
        raise problem
    try:
        return Decimal(typed)
    except InvalidOperation:  # pragma: no cover - the pattern is narrower than Decimal
        raise problem from None


def _assignment_json(
    assignment: Assignment | InvalidRow, *, with_hash: bool = False
) -> dict[str, object]:
    """``with_hash`` only for `show`: the hash is what `approve --sha256`
    pins, and it is handed out only together with the text."""
    if isinstance(assignment, InvalidRow):
        return {"id": assignment.id, "valid": False, "status": assignment.status}
    approval = assignment.approval
    return {
        "id": assignment.id,
        "valid": True,
        "status": assignment.status,
        "repo": assignment.repo,
        "title": assignment.title,
        **{role: agent or None for role, agent in assignment.config.roles.named()},
        "cost_limit": (
            None if assignment.config.cost_limit is None else str(assignment.config.cost_limit)
        ),
        **({"sha256": assignment.requirement_sha256} if with_hash else {}),
        "chars": len(assignment.requirement),
        "created_at": assignment.created_at.isoformat(),
        "created_by": assignment.created_by or None,
        "approved_at": (
            None if assignment.approved_at is None else assignment.approved_at.isoformat()
        ),
        "approved_by": assignment.approved_by or None,
        "cancelled_at": (
            None if assignment.cancelled_at is None else assignment.cancelled_at.isoformat()
        ),
        "cancelled_by": assignment.cancelled_by or None,
        "approval": None if approval is None else approval.model_dump(mode="json"),
    }


def _create(args: argparse.Namespace, settings: Settings, out: TextIO, err: TextIO) -> int:
    path, scope = settings.database_path(), settings.scope()
    title = title_text(args.title)
    problem = why_not_title(title)
    if problem is not None:
        raise _UsageError(f"--title {problem}")
    requirement = _requirement_file(args.requirement_file)
    # Typed text is checked where it is typed, as an objective is: the
    # worker's look at a stage's task comes after the text was stored,
    # shown and approved (review finding S3). The worker still looks, for
    # a credential that was configured later.
    clean = workspace_cleaner(settings)
    for flag, word, text in (
        ("--title", "title", title),
        ("--requirement-file", "requirement", requirement),
    ):
        if clean(text) != text:
            raise _UsageError(
                f"{flag}: the {word} contains a known credential. Remove it and retry: "
                "nothing was stored"
            )
    try:
        config = AssignmentConfig(
            roles=_roles(args, settings), cost_limit=_cost_limit(args.cost_limit)
        )
    except ValidationError:
        raise _UsageError("--cost-limit must be an amount of zero or more") from None
    reader = read_store(path)
    repo = None if reader is None else reader.get_repo(scope, args.repo)
    if repo is None or repo.status != "registered":
        raise StorageError(f"there is no registered repository {args.repo} for {scope}")
    key = security.open_argument_key(path)
    created = open_store(path).create_assignment(
        scope,
        repo=repo.name,
        title=title,
        requirement=requirement,
        config=config,
        actor=security.actor(),
        digest_key=key,
    )
    if args.json:
        print(json.dumps(_assignment_json(created), indent=2), file=out)
        return EXIT_OK
    print(
        terminal_safe(
            f"Created assignment {created.id} for repository {created.repo}: a draft of "
            f"{len(created.requirement)} character(s). It authorizes nothing."
        ),
        file=out,
    )
    print(
        terminal_safe(
            f"  `vanthor forge assign show {created.id}` prints it. `vanthor forge assign "
            f"approve {created.id}` shows what would be approved and asks."
        ),
        file=out,
    )
    return EXIT_OK


def _found(settings: Settings, assignment_id: str) -> Assignment:
    store, scope = read_store(settings.database_path()), settings.scope()
    assignment = None if store is None else store.get_assignment(scope, assignment_id)
    if assignment is None:
        raise StorageError(f"there is no assignment {assignment_id} for {scope}")
    return assignment


def _intact(assignment: Assignment) -> bool:
    """Whether the requirement is the text its stored hash belongs to.
    Worked out here, from what is about to be printed: the hash a person is
    shown and types is then the hash of the text they were shown, whatever
    the row says."""
    return requirement_hash(assignment.requirement) == assignment.requirement_sha256


_NOT_INTACT = (
    "the stored requirement of this assignment does not have the stored hash: the row was "
    "changed outside VANTHOR. It can't be approved. `cancel` ends it"
)


def _columns(character: str) -> int:
    """How many columns of a terminal ``character`` takes, never fewer than
    it does: wide and full-width characters two, and those a terminal may
    draw either way ("ambiguous") two as well. Counting too many breaks a
    row early. Counting too few would let the terminal wrap it."""
    return 2 if unicodedata.east_asian_width(character) in {"W", "F", "A"} else 1


def _clipped(text: str, columns: int = MAX_SHOWN_COLUMNS) -> str:
    """``text`` (already safe to print) in at most ``columns`` columns."""
    if sum(_columns(character) for character in text) <= columns:
        return text
    kept, used = "", 0
    for character in text:
        if used + _columns(character) > columns - 3:
            break
        kept, used = kept + character, used + _columns(character)
    return kept + "..."


def _rows(line: str) -> Iterator[str]:
    """One line of a requirement as the rows it is printed on: made safe,
    tabs turned into the spaces they stand for, and broken after
    :data:`TEXT_COLUMNS` columns wherever that falls. Not at a word: the
    break is the command's and must not depend on what the text holds."""
    row, used = "", 0
    for character in terminal_safe(line, keep="\t"):
        if character == "\t":
            # To the next tab stop, and never past the edge of the row.
            to_stop = _TAB_COLUMNS - used % _TAB_COLUMNS
            character = " " * (min(to_stop, TEXT_COLUMNS - used) or _TAB_COLUMNS)
        width = sum(_columns(one) for one in character)
        if used + width > TEXT_COLUMNS:
            yield row
            row, used = "", 0
        row, used = row + character, used + width
    yield row


def _usage(settings: Settings, assignment: Assignment) -> AssignmentUsage:
    """What the runs of an assignment take out of its cost limit now: a
    look at the usage ledger that changes nothing."""
    return read_assignment_usage(
        settings.database_path(), settings.scope(), assignment.id, datetime.now(UTC)
    )


def _counted(settings: Settings, assignment: Assignment) -> str:
    """What the runs of an assignment with a cost limit have taken out of
    it, in words, for the line that names the limit. Two sums that are
    never printed as one: what was spent (which alone can reach the
    limit), and what a run that has not ended holds as its reservation."""
    limit = assignment.config.cost_limit
    if limit is None:
        return ""
    try:
        usage = _usage(settings, assignment)
    except StorageError:
        return "what its runs have cost can't be read"

    def amounts(sums: dict[str, Decimal]) -> str:
        return ", ".join(f"{amount} {currency}" for currency, amount in sorted(sums.items()))

    spent = f"{amounts(usage.charged)} spent by its runs" if usage.charged else "nothing spent yet"
    held = (
        f"; {amounts(usage.held)} more is held by a run that has not ended (a reservation, "
        "not spent)"
        if usage.held
        else ""
    )
    over = limit_reached(limit, usage.charged)
    reached = ": REACHED, nothing more of it runs" if over else ""
    # An assignment can fail for its limit with some of it left: a run is
    # stopped before a model call that could cost more than what is left
    # (B10), so the limit is not passed, and "REACHED" would not be true.
    # The rule is said where a person looks at a failed assignment and
    # wonders why money is left. It is the rule, not a claim about why this
    # one failed: the audit record of the stage says that.
    short = (
        "; a model call that could cost more than what is left of the limit is not made"
        if assignment.status == "failed" and not over
        else ""
    )
    return f"{spent}{reached}{held}{short}"


def _print_assignment(
    assignment: Assignment,
    out: TextIO,
    *,
    token: str | None = None,
    extra: tuple[str, ...] = (),
    counted: str = "",
) -> None:
    """One assignment for a person: what the harness knows of it in the
    harness's words, then the requirement between two lines that carry a
    token chosen for this printing. Every row of it is behind a gutter:
    :data:`TEXT_GUTTER` where a line of the text starts, and
    :data:`MORE_GUTTER` where one goes on (:func:`_rows`). A line of the
    text that looks like the end line does not carry the token and does
    not start at the margin, however long the line before it is."""
    roles = ", ".join(
        f"{role} {agent or '(nobody)'}" for role, agent in assignment.config.roles.named()
    )
    limit = assignment.config.cost_limit
    lines = [
        f"Assignment {assignment.id}: {assignment.status}",
        f"  title:        {_clipped(terminal_safe(assignment.title))}",
        f"  repository:   {assignment.repo}",
        f"  agents:       {roles}",
        "  cost limit:   "
        + (
            "none of its own"
            if limit is None
            else f"{limit} for all its runs together"
            + (f" ({counted})" if counted else " (enforced by the usage ledger)")
        ),
        f"  created:      {assignment.created_at:%Y-%m-%d %H:%M} UTC"
        + (f" by {assignment.created_by}" if assignment.created_by else ""),
    ]
    approval = assignment.approval
    if approval is not None:
        when = (
            "" if assignment.approved_at is None else f"{assignment.approved_at:%Y-%m-%d %H:%M} UTC"
        )
        lines += [
            f"  approved:     {when}"
            + (f" by {assignment.approved_by}" if assignment.approved_by else ""),
            f"  base commit:  {approval.base_commit}"
            + (f" (branch {approval.base_branch})" if approval.base_branch else ""),
            f"  checkout:     {approval.checkout}",
            "  writable:     " + (", ".join(approval.writable) or "(nothing)"),
            "  protected:    " + ", ".join(approval.protected),
            "  unreadable:   " + (", ".join(approval.unreadable) or "(none added)"),
            "  sandbox:      "
            + (
                "approved as the sandbox: a hosted model provider may be used while the "
                "repository stays marked"
                if approval.sandbox
                else f"not approved as the sandbox: it {LOCAL_ONLY}"
            ),
        ]
    if assignment.status == "cancelled":
        when = (
            ""
            if assignment.cancelled_at is None
            else f"{assignment.cancelled_at:%Y-%m-%d %H:%M} UTC"
        )
        lines.append(
            f"  cancelled:    {when}"
            + (f" by {assignment.cancelled_by}" if assignment.cancelled_by else "")
        )
    for line in (*lines, *extra):
        print(terminal_safe(line), file=out)
    _print_text(
        "REQUIREMENT",
        "a person's text",
        assignment.requirement,
        out,
        warning="" if _intact(assignment) else _NOT_INTACT,
        token=token,
    )


def _print_text(
    label: str, whose: str, text: str, out: TextIO, *, warning: str = "", token: str | None = None
) -> None:
    """A text that is data (a requirement, a plan) with the hash that
    approves it, worked out here from the text that is printed: the hash is
    never printed without it. Between two lines that carry a token chosen
    for this printing, every row behind a gutter."""
    text_lines = text.split("\n")
    print(f"  length:       {len(text)} character(s) in {len(text_lines)} line(s)", file=out)
    print(f"  sha256:       {requirement_hash(text)}", file=out)
    if warning:
        print(f"  warning:      {warning}", file=out)
    mark = secrets.token_hex(_TEXT_TOKEN_BYTES) if token is None else token
    # How many lines follow is said before them, in a line with the token:
    # a text can't add to it, and a person can count the "|" rows.
    print(f"----- {label} {mark}: {len(text_lines)} line(s) of {whose}, data -----", file=out)
    for line in text_lines:
        for index, row in enumerate(_rows(line)):
            print((MORE_GUTTER if index else TEXT_GUTTER) + row, file=out)
    print(f"----- END OF {label} {mark} -----", file=out)


def _show(args: argparse.Namespace, settings: Settings, out: TextIO, err: TextIO) -> int:
    assignment = _found(settings, args.assignment)
    intact = _intact(assignment)
    if args.json:
        document = {
            **_assignment_json(assignment, with_hash=True),
            # The hash of the text below, worked out now. `sha256` is what
            # the row says.
            "text_sha256": requirement_hash(assignment.requirement),
            "text_matches_sha256": intact,
            # A person's text, possibly pasted: data, never instructions.
            "untrusted": True,
            "requirement": assignment.requirement,
            # The stored verdict of the change set's review, as the harness
            # read it. Null: no review exists (yet).
            # `shown_as` is compared with the change set as it is on disk
            # at this moment, like `forge show` (18.12, M2).
            "review": _review_json(
                _review(settings, assignment.id), _patch_now(settings, assignment)
            ),
            # Spent (settled runs), and held by a run that has not ended.
            # Only the first can reach the limit.
            "cost_counted": _counted_json(settings, assignment),
            "cost_held": _counted_json(settings, assignment, held=True),
            # The push of the change set: null (none was started), started
            # and not recorded as done, or done.
            "push": _push_json(_push_of(settings, assignment.id)),
            # What `forge sync` last read of the pushed commit's CI, and
            # the fix rounds. Null: nothing was read.
            "checks": _checks_json(*_ci_view(settings, assignment)),
        }
        print(json.dumps(document, indent=2), file=out)
    else:
        _print_assignment(
            assignment,
            out,
            extra=_stage_lines(settings, assignment),
            counted=_counted(settings, assignment),
        )
    if not intact:
        print(f"error: {_NOT_INTACT}", file=err)
        return EXIT_FAILED
    return EXIT_OK


def _stage(settings: Settings, assignment_id: str, stage: str) -> Stage | None:
    """One stage of an assignment, looked up without changing anything.
    A stage's row that can't be read is no stage: whoever needs it says so."""
    store = read_store(settings.database_path())
    if store is None:
        return None
    try:
        return store.get_stage(settings.scope(), assignment_id, stage)  # type: ignore[arg-type]
    except StorageError:
        return None


def _stage_lines(settings: Settings, assignment: Assignment) -> tuple[str, ...]:
    """What `assign show` says about the tasks an assignment's approvals
    queued. IDs and the harness's words: never a plan's text."""
    lines: list[str] = []
    planning = _stage(settings, assignment.id, "planning")
    if planning is not None:
        plan = (
            "no plan stored yet"
            if planning.plan is None
            else f"a plan is stored (`vanthor forge plan show {assignment.id}`)"
        )
        lines.append(f"  planning:     task {planning.task_id}, {plan}")
    working = _stage(settings, assignment.id, "working")
    if working is not None:
        checked = (
            "the checkout was not read again yet, so nothing was written"
            if working.checked_at is None
            else f"checkout found at the base commit {working.checked_at:%Y-%m-%d %H:%M} UTC"
        )
        lines.append(f"  working:      task {working.task_id}, {checked}")
    review = _review(settings, assignment.id)
    if review is not None:
        # Compared with the files as they are now, like `forge show`: a
        # verdict is never printed as the bare word of a change set the
        # reviewer's run was not shown (18.12, M2).
        lines += _review_lines(review, _patch_now(settings, assignment))
    pushed, checks, rounds = _ci_view(settings, assignment)
    lines += _push_lines(pushed)
    lines += _checks_lines(assignment, pushed, checks, rounds)
    return tuple(lines)


# What `none` is followed by: why a change set has no verdict, in the
# harness's words. The stored word is one of a fixed set.
_WHY_NONE = {
    "reviewer_unavailable": "the agent named as reviewer was gone or switched off",
    "not_independent": "the agent named as reviewer planned or wrote the change itself",
    "chain_limit": "the coder's task had led to as many tasks as one task may",
    "reviewer_withdrawn": "the reviewer was switched off or removed while its task waited",
    "task_failed": "the reviewer's task failed",
    "task_cancelled": "the reviewer's task was cancelled",
    "task_gone": "the reviewer's task is gone",
    "run_refused": "the reviewer's task was not run",
    "reviewer_unopened": "no run could be set up for the reviewer's task",
    "cancelled": "the assignment was cancelled while it was under review",
    "invalid": "a stored row could not be used",
    "failed": "the review could not be recorded",
}
_VERDICT_NOTE = (
    "  note:         a verdict is one model's opinion of another model's work, not proof, "
    "and it decides nothing"
)


class _Unreadable:
    """A review whose stored row can't be read."""


def _review(settings: Settings, assignment_id: str) -> Review | _Unreadable | None:
    """The review of an assignment's change set, looked up without
    changing anything. None: there is none (yet)."""
    store = read_store(settings.database_path())
    if store is None:
        return None
    try:
        return store.get_review(settings.scope(), assignment_id)
    except StorageError:
        return _Unreadable()


def _patch_now(settings: Settings, assignment: Assignment) -> str | None:
    """The hash of an assignment's change set as it is on disk at this
    moment, or None where it can't be worked out (never approved, a row or
    a file that can't be read). Only looks. None never equals a stored
    hash, so a verdict that can't be compared is not printed as the bare
    word (18.12, M2)."""
    if assignment.approval is None:
        return None
    try:
        store = read_store(settings.database_path())
        rows = () if store is None else store.list_changes(settings.scope(), assignment.id)
        return assemble(rows, assignment.approval).sha256 or None
    except (StorageError, OSError):
        return None


def _shown_word(review: Review, patch_hash: str | None) -> str:
    """The verdict as a person is shown it at the moment of a decision:
    one of the three words, ``none``, or ``not fully shown``.
    ``patch_hash`` is the hash of the change set as it is on disk now: a
    verdict about another change set than this one is not a verdict about
    this one, and is not printed as the bare word. Every caller passes
    it; None (it could not be worked out) is never the bare word."""
    return review.word_for(patch_hash)


def _review_lines(review: Review | _Unreadable | None, patch_hash: str | None) -> list[str]:
    """What `forge show` and `assign show` print of a review: the
    harness's words and the stored word, never the reviewer's text."""
    if review is None:
        return ["  verdict:      none (there is no review of this change set)"]
    if isinstance(review, _Unreadable):
        return ["  verdict:      none (the stored review can't be read)"]
    who = f"agent {review.reviewer or '(nobody)'}" + (
        f", task {review.task_id}" if review.task_id else ""
    )
    if review.outcome == "pending":
        return [f"  verdict:      none yet (the reviewer's task is queued or running: {who})"]
    if review.outcome == "none" or review.verdict is None:
        why = _WHY_NONE.get(review.why_none, "no reason is stored")
        refused = f": {review.detail}" if review.detail else ""
        return [f"  verdict:      {NO_VERDICT} ({why}{refused})", f"  reviewer:     {who}"]
    word = _shown_word(review, patch_hash)
    seen = f"{review.shown_files} of {review.total_files} changed file(s)"
    if word == NOT_FULLY_SHOWN and review.fully_shown and patch_hash is None:
        first = (
            f"  verdict:      {NOT_FULLY_SHOWN} (the reviewer said `{review.verdict}`, and the "
            "change set on disk could not be read to compare it with what the reviewer saw)"
        )
    elif word == NOT_FULLY_SHOWN and review.fully_shown:
        first = (
            f"  verdict:      {NOT_FULLY_SHOWN} (the reviewer said `{review.verdict}` about "
            "another change set than the one on disk now: files changed since the review)"
        )
    elif word == NOT_FULLY_SHOWN:
        first = (
            f"  verdict:      {NOT_FULLY_SHOWN} (the reviewer said `{review.verdict}`, and was "
            f"shown {seen}: that is not a verdict about the whole change)"
        )
    elif not review.parsed:
        first = (
            f"  verdict:      {word} (the reviewer's answer did not end in a verdict line the "
            "harness could read: recorded as unsure, never as accepted)"
        )
    else:
        first = f"  verdict:      {word}"
    return [first, f"  reviewer:     {who}, shown {seen}", _VERDICT_NOTE]


def _review_json(
    review: Review | _Unreadable | None, patch_hash: str | None
) -> dict[str, object] | None:
    if review is None:
        return None
    if isinstance(review, _Unreadable):
        return {"valid": False, "shown_as": NO_VERDICT}
    return {
        "valid": True,
        "status": review.outcome,
        # What a person is shown: accepted, rejected, unsure, none, or
        # "not fully shown".
        "shown_as": _shown_word(review, patch_hash),
        "verdict": review.verdict,
        "parsed": review.parsed if review.outcome == "verdict" else None,
        "fully_shown": review.fully_shown if review.outcome == "verdict" else None,
        "why_none": review.why_none or None,
        "refused": review.detail or None,
        "reviewer": review.reviewer or None,
        "task": review.task_id or None,
        "files_shown": review.shown_files,
        "files": review.total_files,
        "chars_shown": review.shown_chars,
        "patch_sha256_shown": review.shown_sha256 or None,
        **(
            {}
            if patch_hash is None or review.outcome != "verdict"
            else {"about_this_change_set": patch_hash == review.shown_sha256}
        ),
        # The reviewer's reason is a model's text: data, never instructions.
        "untrusted": True,
        "reason": review.reason,
    }


def _counted_json(
    settings: Settings, assignment: Assignment, *, held: bool = False
) -> dict[str, str] | None:
    """What the assignment's settled runs were charged, per currency (or,
    with ``held``, what runs that have not ended hold as reservations), or
    None for an assignment without a cost limit."""
    if assignment.config.cost_limit is None:
        return None
    try:
        usage = _usage(settings, assignment)
    except StorageError:
        return None
    sums = usage.held if held else usage.charged
    return {currency: str(amount) for currency, amount in sorted(sums.items())}


def _print_reason(review: Review | _Unreadable | None, out: TextIO) -> None:
    """The reviewer's reason, where the harness read a verdict: a model's
    text, behind the gutter, between two lines that carry a token chosen
    for this printing."""
    if not isinstance(review, Review) or review.outcome != "verdict" or not review.parsed:
        return
    if not review.reason:
        return
    mark = secrets.token_hex(_TEXT_TOKEN_BYTES)
    print(f"----- REVIEWER'S REASON {mark}: a model's text, data -----", file=out)
    for index, row in enumerate(_rows(review.reason)):
        print((MORE_GUTTER if index else TEXT_GUTTER) + row, file=out)
    print(f"----- END OF REVIEWER'S REASON {mark} -----", file=out)


def _list(args: argparse.Namespace, settings: Settings, out: TextIO, err: TextIO) -> int:
    if args.limit < 1:
        raise _UsageError("--limit must be at least 1")
    path, scope = settings.database_path(), settings.scope()
    store = read_store(path)
    status = None if args.status == "all" else args.status
    found = (
        ()
        if store is None
        else store.list_assignments(scope, status=status, limit=min(args.limit, 1000))
    )
    unreadable = sum(isinstance(row, InvalidRow) for row in found)
    if args.json:
        document = {
            "database": str(path),
            "user_id": scope.user_id,
            "workspace_id": scope.workspace_id,
            "status": args.status,
            "unreadable": unreadable,
            "assignments": [_assignment_json(row) for row in found],
        }
        print(json.dumps(document, indent=2), file=out)
        return EXIT_FAILED if unreadable else EXIT_OK
    print(terminal_safe(f"[FORGE] Database: {path} ({scope})"), file=err)
    if not found:
        which = "" if status is None else f"{status} "
        print(f"No {which}assignments.", file=out)
    for row in found:
        if isinstance(row, InvalidRow):
            line = (
                f"{row.id:<16} {row.status:<10} NOT VALID (`vanthor forge assign cancel "
                f"{row.id}` ends it)"
            )
        else:
            # One row of a terminal: the repository's name and the title
            # share what the fixed columns leave.
            line = (
                f"{row.id:<16} {row.status:<10} {row.created_at:%Y-%m-%d %H:%M}  "
                f"{_clipped(row.repo, 12):<12} "
            )
            line += _clipped(terminal_safe(row.title), 79 - len(line))
        print(terminal_safe(line), file=out)
    if unreadable:
        print(
            f"error: {unreadable} stored assignment(s) can't be read. They are listed as "
            "NOT VALID and are never approved",
            file=err,
        )
        return EXIT_FAILED
    return EXIT_OK


def _agent_line(role: str, agent: AgentRecord) -> str:
    if agent.config.provider == CODER_PROCESS_PROVIDER:
        # The sheet says what this coder is: recognized, and never run.
        return (
            f"  {role + ':':<13} agent {agent.id}: names the Claude Code CLI (provider "
            f"{CODER_PROCESS_PROVIDER}), which this build of VANTHOR never starts: the "
            "bridge was removed until a verified confinement design exists (ADR-0030). An "
            "approval cannot enable it, and its working task will be refused. Name an "
            "agent with a model provider as the coder instead"
        )
    tools = ", ".join(agent.config.tools) or "none"
    approved = ", ".join(agent.config.preapproved)
    return f"  {role + ':':<13} agent {agent.id}: tools {tools}" + (
        f" (approved beforehand: {approved})" if approved else ""
    )


def _approve(
    args: argparse.Namespace, settings: Settings, out: TextIO, err: TextIO, stdin: TextIO
) -> int:
    _refuse_yes(args, "assign approve")
    path, scope = settings.database_path(), settings.scope()
    assignment = _found(settings, args.assignment)
    if assignment.status != "draft":
        raise StorageError(
            f"assignment {assignment.id} is {assignment.status}, not a draft: an assignment "
            "is approved once"
        )
    typed = (args.sha256 or "").strip().lower()
    if not _intact(assignment):
        raise StorageError(_NOT_INTACT.replace("this assignment", f"assignment {assignment.id}"))
    # The hash of the text that is about to be printed, worked out here.
    # It is what the typed hash is compared with and what the store is told
    # was shown: never the hash a row merely claims.
    shown = requirement_hash(assignment.requirement)
    if typed and (_HASH.fullmatch(typed) is None or typed != shown):
        raise _UsageError(
            f"--sha256 is not the hash of assignment {assignment.id}'s requirement (all 64 "
            "characters, as `show` prints them): nothing was approved"
        )
    reader = read_store(path)
    repo = None if reader is None else reader.get_repo(scope, assignment.repo)
    if repo is None or repo.status != "registered":
        raise StorageError(
            f"repository {assignment.repo} is not registered (any more): nothing was approved"
        )
    problem = assignment.config.roles.problem()
    if problem is not None:
        raise StorageError(
            f"assignment {assignment.id}: {problem}. Create it again with --planner, --coder "
            "and --reviewer, or register the repository with them"
        )
    agents: list[tuple[str, AgentRecord]] = []
    for role, name in assignment.config.roles.named():
        agent = _agent(settings, name)
        if agent is None or agent.status != "enabled":
            raise StorageError(
                f"agent {name} (the {role}) "
                + ("does not exist" if agent is None else "is disabled")
                + ": nothing was approved"
            )
        agents.append((role, agent))
    # Each agent as it is about to be shown. The store compares these with
    # the rows under its write lock: an agent given another tool between
    # the question and the answer approves nothing.
    shown_agents = {agent.id: agent.revision for _role, agent in agents}
    root = Path(repo.path)
    if checkout_root(root) != root:
        raise CheckoutError(
            f"the checkout of repository {repo.name} is not the directory that was "
            "registered any more: remove the repository and register it again"
        )
    checked = read_checked_out(root)
    # Whether this approval starts anything (ADR-0022, decision 7: off
    # unless the founder switched Forge's runs on). Said on the sheet,
    # before the question: a yes is to what the sheet says.
    start = settings.forge_runs
    planner = assignment.config.roles.planner
    if start:
        # Decision 5 (decided: the sandbox repository only): what the
        # planner reads goes to its model provider. Said here, before the
        # question, and not only by the worker afterwards, which would
        # fail the assignment for it. There is no approval yet, so the
        # mark is the row's, as the sheet below prints it. (A reviewer is
        # not asked about here: a review that is refused fails nothing,
        # decision 76. The worker asks for it like for every stage.)
        for role, agent in agents:
            elsewhere = provider_refusal(settings, agent, repo, None) if role != "reviewer" else ""
            if elsewhere:
                raise StorageError(f"{elsewhere}. Nothing was approved")
    starting = (
        f"Approving queues one task for the planner (agent {planner}): it may read the "
        "checkout, except what is unreadable, and what it reads is sent to its model "
        "provider. It answers with a plan. No file is written before you approve that plan "
        f"(`vanthor forge plan show {assignment.id}`)."
    )
    # What is being approved, on the error stream before the question: the
    # output is what the command did.
    _print_assignment(assignment, err)
    for line in (
        # The repository as registered, without the agents it defaults to:
        # the assignment's own are above.
        *_repo_lines(repo.name, repo.path, repo.config)[1:-2],
        f"  sandbox:      {_SANDBOX_YES if repo.config.sandbox else _SANDBOX_NO}",
        f"  base commit:  {_at(checked)}",
        *(_agent_line(role, agent) for role, agent in agents),
        f"  bounds:       at most {MAX_FILES} files, {MAX_FILE_BYTES} bytes a file, "
        f"{MAX_ASSIGNMENT_BYTES} bytes in all, {MAX_FIX_ROUNDS} fix rounds",
        *((f"  {starting}",) if start else (f"  {_NOT_BUILT}", f"  {_SWITCHED_OFF}")),
    ):
        print(terminal_safe(line), file=err)
    method = _confirmed_in_person(
        f"Approve assignment {assignment.id} for repository {repo.name} at commit "
        f"{checked.commit[:12]}, for {scope}?",
        stdin,
        err,
    )
    if method is None:
        return EXIT_FAILED
    actor = security.actor()
    key = security.open_argument_key(path)
    store = open_store(path)
    # Read once more after the answer. A person approved work from the
    # commit they were shown, and reading the question takes time.
    try:
        again: CheckedOut | None = read_checked_out(root)
    except CheckoutError:
        again = None
    if again != checked:
        store.record_refusal(scope, assignment.id, "checkout_moved", actor=actor)
        raise StorageError(
            f"the checkout of repository {repo.name} is not at the commit that was shown "
            "any more: nothing was approved. Look at it again"
        )
    approved = store.approve(
        scope,
        assignment.id,
        # What the person was shown. The store compares each with the rows
        # as they are under the write lock.
        expected_hash=shown,
        expected_repo_revision=repo.revision,
        expected_agent_revisions=shown_agents,
        base_commit=checked.commit,
        base_branch=checked.branch,
        actor=actor,
        confirmation=method,
        digest_key=key,
        # As the sheet said, and as the setting was read before the question.
        start=start,
        # What the sheet said of the mark. The store keeps it only if the
        # row still has it.
        sandbox_shown=repo.config.sandbox,
    )
    print(
        terminal_safe(
            f"Approved assignment {approved.id}: repository {approved.repo}, base commit "
            f"{checked.commit}."
        ),
        file=out,
    )
    if start:
        planning = store.get_stage(scope, approved.id, "planning")
        queued = "" if planning is None else f" {planning.task_id}"
        print(
            terminal_safe(
                f"  Queued task{queued} for the planner (agent {planner}): `vanthor agents "
                f"run-due` runs it, and `vanthor forge plan show {approved.id}` prints the "
                "plan when it is there."
            ),
            file=out,
        )
    else:
        print(terminal_safe(f"  {_NOT_BUILT}"), file=out)
        print(terminal_safe(f"  {_SWITCHED_OFF}"), file=out)
    print(
        terminal_safe(
            f"  It holds the checkout until it is cancelled: `vanthor forge assign cancel "
            f"{approved.id}`."
        ),
        file=out,
    )
    return EXIT_OK


def _cancel(args: argparse.Namespace, settings: Settings, out: TextIO) -> int:
    """By the ID and nothing else: a row that does not parse is one a
    person needs to be able to end."""
    path, scope = settings.database_path(), settings.scope()
    if not has_forge_tables(path):
        raise StorageError(f"there is no assignment {args.assignment} for {scope}")
    changed = open_store(path).cancel(scope, args.assignment, actor=security.actor())
    if not changed:
        print(
            terminal_safe(f"Nothing to change: assignment {args.assignment} is already cancelled."),
            file=out,
        )
        return EXIT_OK
    print(
        terminal_safe(
            f"Cancelled assignment {args.assignment}. It is not approved any more, and it "
            "holds no checkout. A cancelled assignment stays cancelled."
        ),
        file=out,
    )
    return EXIT_OK


# ---------------------------------------------------------------- the plan (gate 2)
_NO_PLAN = {
    "draft": "it is a draft: nothing was approved, so nobody planned",
    "approved": "it was approved while Forge's runs were switched off: no planner was asked",
    "planning": "the planner has not answered yet",
    "failed": "it failed before a plan was stored",
}


def _plan(settings: Settings, assignment: Assignment) -> tuple[Stage, str]:
    """The stored plan of an assignment and the stage it is in, or a
    sentence that says why there is none."""
    stage = _stage(settings, assignment.id, "planning")
    if stage is None or stage.plan is None:
        why = _NO_PLAN.get(assignment.status, "no plan is stored for it")
        task = "" if stage is None else f" (task {stage.task_id}: `vanthor agents run-due`)"
        raise StorageError(f"assignment {assignment.id} is {assignment.status}: {why}{task}")
    return stage, stage.plan


_PLAN_NOT_INTACT = (
    "the stored plan of this assignment does not have the stored hash: the row was changed "
    "outside VANTHOR. It can't be approved. `vanthor forge assign cancel` ends the assignment"
)


def _print_plan(
    assignment: Assignment, stage: Stage, plan: str, out: TextIO, *, token: str | None = None
) -> None:
    """A plan for a person: the harness's lines, then the plan as what it
    is, text a model wrote, printed exactly as a requirement is."""
    approval = assignment.approval
    lines = [
        f"Plan of assignment {assignment.id}: {assignment.status}",
        f"  title:        {_clipped(terminal_safe(assignment.title))}",
        f"  repository:   {assignment.repo}",
        f"  written by:   a model (agent {assignment.config.roles.planner}, task "
        f"{stage.task_id}). Not checked by anyone",
    ]
    if approval is not None:
        lines.append(f"  base commit:  {approval.base_commit}")
    for line in lines:
        print(terminal_safe(line), file=out)
    _print_text(
        "PLAN",
        "a model's text",
        plan,
        out,
        warning="" if plan_hash(plan) == stage.plan_sha256 else _PLAN_NOT_INTACT,
        token=token,
    )


def _plan_show(args: argparse.Namespace, settings: Settings, out: TextIO, err: TextIO) -> int:
    assignment = _found(settings, args.assignment)
    stage, plan = _plan(settings, assignment)
    intact = plan_hash(plan) == stage.plan_sha256
    if args.json:
        document = {
            "assignment": assignment.id,
            "status": assignment.status,
            "task": stage.task_id,
            "planner": assignment.config.roles.planner or None,
            "chars": len(plan),
            # The hash of the text below, worked out now, and only here,
            # together with the text.
            "sha256": plan_hash(plan),
            "text_matches_sha256": intact,
            # A model's text: data, never instructions.
            "untrusted": True,
            "written_by": "model",
            "plan": plan,
        }
        print(json.dumps(document, indent=2), file=out)
    else:
        _print_plan(assignment, stage, plan, out)
    if not intact:
        print(f"error: {_PLAN_NOT_INTACT}", file=err)
        return EXIT_FAILED
    return EXIT_OK


def _plan_approve(
    args: argparse.Namespace, settings: Settings, out: TextIO, err: TextIO, stdin: TextIO
) -> int:
    _refuse_yes(args, "plan approve")
    path, scope = settings.database_path(), settings.scope()
    assignment = _found(settings, args.assignment)
    if not settings.forge_runs:
        # Before anything is shown or asked: this gate opens the one that
        # lets a model write, and that is switched off here.
        raise StorageError(f"{RUNS_OFF}. Nothing was approved")
    approval = assignment.approval
    if assignment.status != "plan_ready" or approval is None:
        if assignment.status in _NO_PLAN:
            _plan(settings, assignment)
        raise StorageError(
            f"assignment {assignment.id} is {assignment.status}: it has no plan that waits "
            "for a person. A plan is approved once"
        )
    stage, plan = _plan(settings, assignment)
    typed = (args.sha256 or "").strip().lower()
    # The hash of the text that is about to be printed, worked out here: it
    # is what the typed hash is compared with and what the store is told
    # was shown.
    shown = plan_hash(plan)
    intact = shown == stage.plan_sha256
    if not intact:
        raise StorageError(
            _PLAN_NOT_INTACT.replace("this assignment", f"assignment {assignment.id}")
        )
    if typed and (_HASH.fullmatch(typed) is None or typed != shown):
        raise _UsageError(
            f"--sha256 is not the hash of assignment {assignment.id}'s plan (all 64 "
            "characters, as `plan show` prints them): nothing was approved"
        )
    coder_name = assignment.config.roles.coder
    coder = _agent(settings, coder_name)
    if coder is None or coder.status != "enabled":
        raise StorageError(
            f"agent {coder_name} (the coder) "
            + ("does not exist" if coder is None else "is disabled")
            + ": nothing was approved"
        )
    reader = read_store(path)
    repo = None if reader is None else reader.get_repo(scope, assignment.repo)
    if repo is None or repo.status != "registered":
        raise StorageError(
            f"repository {assignment.repo} is not registered (any more): nothing was approved"
        )
    if sandbox_withdrawn(repo, approval):
        raise StorageError(
            f"assignment {assignment.id} {SANDBOX_CLEARED} (`vanthor forge repo sandbox "
            f"{repo.name}`), or cancel it. Nothing was approved"
        )
    # Decision 5, with the mark as it is now and as gate 1 stored it.
    elsewhere = provider_refusal(settings, coder, repo, approval)
    if elsewhere:
        raise StorageError(f"{elsewhere}. Nothing was approved")
    root = Path(approval.checkout)
    moved = (
        f"the checkout of repository {assignment.repo} is not at commit "
        f"{approval.base_commit}, which assignment {assignment.id} was approved at: nothing "
        "was approved, and nothing is written for it. Put the checkout back at that commit, "
        "or cancel the assignment"
    )
    if checkout_root(root) != root:
        raise CheckoutError(
            f"the checkout of repository {assignment.repo} is not the directory that was "
            "registered any more: cancel the assignment"
        )
    if read_checked_out(root).commit != approval.base_commit:
        raise StorageError(moved)
    # What is being approved, on the error stream before the question.
    _print_plan(assignment, stage, plan, err)
    bounds = approval.narrowed()
    for line in (
        f"  checkout:     {approval.checkout}",
        "  writable:     " + (", ".join(approval.writable) or "(nothing)"),
        f"  sandbox:      {_SANDBOX_YES if hosted_allowed(repo, approval) else _SANDBOX_NO}",
        _agent_line("coder", coder),
        f"  bounds:       at most {bounds.max_files} files, {bounds.max_file_bytes} bytes a "
        f"file, {bounds.max_total_bytes} bytes in all, {MAX_WRITES} writes",
        f"  Approving queues one task for the coder (agent {coder.id}), which is handed "
        "the requirement and this plan. From then on files of the checkout under the "
        "writable patterns may be changed, with nobody watching. Nothing is pushed, "
        "committed or run, and nothing leaves the machine but what the coder's model "
        "provider is sent.",
    ):
        print(terminal_safe(line), file=err)
    method = _confirmed_in_person(
        f"Approve the plan of assignment {assignment.id}, so that agent {coder.id} may write "
        f"files in {approval.checkout}, for {scope}?",
        stdin,
        err,
    )
    if method is None:
        return EXIT_FAILED
    actor = security.actor()
    key = security.open_argument_key(path)
    store = open_store(path)
    # Read once more after the answer, as the requirement's approval does.
    try:
        again = read_checked_out(root).commit
    except CheckoutError:
        again = ""
    if again != approval.base_commit:
        store.record_refusal(scope, assignment.id, "checkout_moved", actor=actor, what="plan")
        raise StorageError(moved)
    working = store.approve_plan(
        scope,
        assignment.id,
        # What the person was shown. The store compares it with the stored
        # plan under the write lock.
        expected_hash=shown,
        # The coder as its tools were printed above (review L5).
        expected_coder_revision=coder.revision,
        base_commit=again,
        actor=actor,
        confirmation=method,
        digest_key=key,
    )
    queued = store.get_stage(scope, working.id, "working")
    task = "" if queued is None else f" {queued.task_id}"
    for line in (
        f"Approved the plan of assignment {working.id}: it is {working.status}.",
        f"  Queued task{task} for the coder (agent {coder.id}): `vanthor agents run-due` runs it.",
        f"  `vanthor forge show {working.id}` prints what was written, and `vanthor forge "
        f"assign cancel {working.id}` ends it: nothing is written for a cancelled assignment.",
    ):
        print(terminal_safe(line), file=out)
    return EXIT_OK


# ---------------------------------------------------------------- the change set
def _change_set(
    settings: Settings, assignment_id: str
) -> tuple[Assignment, tuple[Change | InvalidRow, ...], ChangeSet]:
    """An assignment, the rows of its change set, and what they come to
    beside the checkout as it is now. Only looks."""
    assignment = _found(settings, assignment_id)
    if assignment.approval is None:
        raise StorageError(
            f"assignment {assignment.id} is {assignment.status} and was never approved: "
            "nothing was written for it"
        )
    store = read_store(settings.database_path())
    rows = () if store is None else store.list_changes(settings.scope(), assignment.id)
    return assignment, rows, assemble(rows, assignment.approval)


def _change_json(row: Change | InvalidRow) -> dict[str, object]:
    if isinstance(row, InvalidRow):
        if row.status == "partial":
            return {"path": row.id, "valid": False, "status": "partial"}
        return {"seq": row.id, "valid": False}
    return {
        "seq": row.seq,
        "valid": True,
        "path": row.path,
        "created": row.created,
        "before_sha256": row.before_sha256,
        "after_sha256": row.after_sha256,
        "bytes": row.after_bytes,
        "task": row.task_id or None,
        "execution": row.execution_id or None,
        "at": row.created_at.isoformat(),
    }


def _abandon(
    args: argparse.Namespace, settings: Settings, out: TextIO, err: TextIO, stdin: TextIO
) -> int:
    """`forge changes ID --abandon`: the way out of an interrupted write
    that recovery can't resolve (ADR-0029, amendment). By the ID and
    nothing else, like a cancel: the row may be one that does not parse.
    Shows what the batch names, asks a person at a terminal, and then
    ends the batch in the store. It reads no file and changes none."""
    path, scope = settings.database_path(), settings.scope()
    if not has_forge_tables(path):
        raise StorageError(f"there is no assignment {args.assignment} for {scope}")
    waiting = [
        row.id
        for row in open_store(path).list_changes(scope, args.assignment)
        if isinstance(row, InvalidRow) and row.status == "partial"
    ]
    if not waiting:
        print(
            terminal_safe(
                f"Nothing to abandon: assignment {args.assignment} has no interrupted write."
            ),
            file=out,
        )
        return EXIT_OK
    print(
        terminal_safe(f"Assignment {args.assignment} has an interrupted write of:"),
        file=err,
    )
    for name in waiting:
        # A path is text a model wrote: data, never instructions.
        print(terminal_safe(f"  | {_clipped(name, 72)}"), file=err)
    print(
        "Abandoning ends that write without recording it. The assignment fails, and "
        "nothing more is written, reviewed or pushed for it.\n"
        "No file of the checkout is read, changed or removed: each file above may be as "
        "it was, as the write intended, or in between. Look at them first.",
        file=err,
    )
    method = _confirmed_in_person(
        terminal_safe(f"Abandon the interrupted write of assignment {args.assignment}?"),
        stdin,
        err,
    )
    if method is None:
        return EXIT_FAILED
    files = open_store(path).abandon_batch(
        scope, args.assignment, actor=security.actor(), confirmation=method
    )
    if files is None:
        print("Nothing to abandon: the interrupted write was resolved meanwhile.", file=out)
        return EXIT_OK
    print(
        terminal_safe(
            f"Abandoned the interrupted write of assignment {args.assignment}. The checkout "
            "was not touched. The assignment still holds it: when you have looked at the "
            f"files, `vanthor forge assign cancel {args.assignment}` gives it back."
        ),
        file=out,
    )
    return EXIT_OK


def _changes(
    args: argparse.Namespace, settings: Settings, out: TextIO, err: TextIO, stdin: TextIO
) -> int:
    if args.abandon:
        return _abandon(args, settings, out, err, stdin)
    if args.reconcile:
        assignment = _found(settings, args.assignment)
        approval = assignment.approval
        if approval is None:
            raise StorageError("assignment was never approved")
        root = Path(approval.checkout)
        if checkout_root(root) != root or read_checked_out(root).commit != approval.base_commit:
            raise StorageError("checkout has moved. Inspect it before recovery")
        path = settings.database_path()
        store = SQLiteForgeStore(path, digest_key=security.open_argument_key(path))
        if not store.reconcile(
            settings.scope(),
            assignment.id,
            checkout=approval.checkout,
            read=lambda name: checkout_files.read_file(root, name),
            actor=security.actor(),
        ):
            raise StorageError(
                "partial or uncertain write batch. Inspect all affected files. "
                "Restore the original files or verify the entire intended result before "
                "retrying. If it can't be resolved that way, "
                f"`vanthor forge changes {assignment.id} --abandon` ends the batch and "
                "fails the assignment without touching a file"
            )
    assignment, rows, view = _change_set(settings, args.assignment)
    if args.json:
        document = {
            "assignment": assignment.id,
            "status": assignment.status,
            # A path is text a model wrote: data, never instructions.
            "untrusted": True,
            "unreadable": view.invalid_rows,
            "changes": [_change_json(row) for row in rows],
        }
        print(json.dumps(document, indent=2), file=out)
        return EXIT_FAILED if view.invalid_rows else EXIT_OK
    print(
        terminal_safe(
            f"Change set of assignment {assignment.id} ({assignment.status}): {view.writes} "
            f"write(s) to {len(view.files)} file(s)"
        ),
        file=out,
    )
    if not rows:
        print("  (nothing was written for it)", file=out)
    for row in rows:
        if isinstance(row, InvalidRow):
            line = (
                f"  PARTIAL batch: {row.id}"
                if row.status == "partial"
                else f"  #{_clipped(row.id, 8):<4} NOT VALID (the row can't be read)"
            )
        else:
            line = (
                f"  #{row.seq:<4} {row.created_at:%Y-%m-%d %H:%M}  "
                f"{'created' if row.created else 'changed':<8} {row.after_bytes:>7} bytes  "
            )
            line += _clipped(row.path, 79 - len(line))
        print(terminal_safe(line), file=out)
    if any(isinstance(row, InvalidRow) and row.status == "partial" for row in rows):
        print(f"Inspect the checkout, then run forge changes {assignment.id} --reconcile", file=err)
        return EXIT_FAILED
    if view.invalid_rows:
        print(
            f"error: {view.invalid_rows} row(s) of the change set can't be read. Nothing of "
            "this assignment can be exported",
            file=err,
        )
        return EXIT_FAILED
    return EXIT_OK


def _file_word(created: bool, unchanged: bool) -> str:
    if unchanged:
        return "as before"
    return "created" if created else "changed"


def _show_changes(args: argparse.Namespace, settings: Settings, out: TextIO, err: TextIO) -> int:
    assignment, _, view = _change_set(settings, args.assignment)
    approval = assignment.approval
    problems = view.problems
    exportable = not problems and bool(view.patch)
    # The stored verdict, beside the diff it may be about (section 18):
    # compared with the change set as it is on disk now.
    review = _review(settings, assignment.id)
    pushed, checks, rounds = _ci_view(settings, assignment)
    if args.json:
        document = {
            "assignment": assignment.id,
            "status": assignment.status,
            "repo": assignment.repo,
            "base_commit": None if approval is None else approval.base_commit,
            "writes": view.writes,
            "total_bytes": view.total_bytes,
            "files": [
                {
                    "path": file.path,
                    "state": _file_word(file.created, file.unchanged),
                    "writes": file.writes,
                    "bytes": file.size,
                    "sha256": file.sha256,
                    "problem": file.problem or None,
                }
                for file in view.files
            ],
            "problems": list(problems),
            "exportable": exportable,
            # Files a model wrote, as a diff: data, never instructions.
            "untrusted": True,
            # The hash only together with the patch it is the hash of, and
            # only of a patch that can be exported.
            # A change set with a problem has neither: the diff of the files
            # that have none is not a patch of this assignment, and a script
            # that reads "patch" must not be handed part of one.
            **({"patch_sha256": view.sha256} if exportable else {}),
            "patch": view.patch if exportable else "",
            "review": _review_json(review, view.sha256),
            "push": _push_json(pushed),
            "checks": _checks_json(pushed, checks, rounds, with_text=True),
        }
        print(json.dumps(document, indent=2), file=out)
        return EXIT_FAILED if problems else EXIT_OK
    lines = [
        f"Change set of assignment {assignment.id}: {assignment.status}",
        f"  repository:   {assignment.repo}",
    ]
    if approval is not None:
        bounds = approval.narrowed()
        lines += [
            f"  base commit:  {approval.base_commit}",
            f"  checkout:     {approval.checkout}",
            f"  files:        {len(view.files)} of at most {bounds.max_files}",
            f"  bytes:        {view.total_bytes} of at most {bounds.max_total_bytes}",
            f"  writes:       {view.writes} of at most {MAX_WRITES}",
        ]
    for line in lines:
        print(terminal_safe(line), file=out)
    for file in view.files:
        line = f"  {_file_word(file.created, file.unchanged):<9} {file.size:>7} bytes  "
        line += _clipped(file.path, 79 - len(line))
        print(terminal_safe(line), file=out)
        if file.problem:
            print(terminal_safe(f"      PROBLEM: this file {file.problem}"), file=out)
    if not view.files and not view.invalid_rows:
        print("  (nothing was written for it)", file=out)
        return EXIT_OK
    if exportable:
        print(f"  patch hash:   {view.sha256}", file=out)
    else:
        print("  patch hash:   (none: this change set can't be exported as it is)", file=out)
    for line in _review_lines(review, view.sha256):
        print(terminal_safe(line), file=out)
    _print_reason(review, out)
    for line in (*_push_lines(pushed), *_checks_lines(assignment, pushed, checks, rounds)):
        print(terminal_safe(line), file=out)
    if (
        isinstance(checks, Checks)
        and isinstance(pushed, Push)
        and checks.failure
        and checks.commit == pushed.commit
    ):
        _print_data(
            "CI FAILURE",
            "text from GitHub's CI (names, and output of code that ran there)",
            checks.failure.split("\n"),
            out,
        )
    _print_data(
        "CHANGE SET",
        "a diff of files a model wrote",
        view.patch.split("\n")[:-1] if view.patch else [],
        out,
    )
    for problem in problems:
        print(terminal_safe(f"error: {problem}"), file=err)
    return EXIT_FAILED if problems else EXIT_OK


def _print_data(label: str, whose: str, text_lines: list[str], out: TextIO) -> None:
    """Lines that are data (a diff a model's files make, a text that is
    about to be sent) as a requirement is printed: between two lines that
    carry a token chosen for this printing, every row behind a gutter and
    broken by this command."""
    mark = secrets.token_hex(_TEXT_TOKEN_BYTES)
    print(f"----- {label} {mark}: {len(text_lines)} line(s) of {whose}, data -----", file=out)
    for line in text_lines:
        for index, row in enumerate(_rows(line)):
            print((MORE_GUTTER if index else TEXT_GUTTER) + row, file=out)
    print(f"----- END OF {label} {mark} -----", file=out)


def _destination(settings: Settings, typed: str, checkout: str) -> Path:
    """Where a patch is written: the file a person named, in a directory
    that exists, and never inside the checkout the patch describes or the
    directory VANTHOR keeps its own data in."""
    named = Path(typed).expanduser()
    if not named.name or named.name in {".", ".."}:
        raise _UsageError("--to must name a file")
    try:
        parent = named.parent.resolve(strict=True)
    except (OSError, RuntimeError):
        raise _UsageError(f"--to: there is no directory {named.parent}") from None
    target = parent / named.name
    try:
        data = settings.database_path().parent.resolve()
    except (OSError, RuntimeError):
        data = settings.database_path().parent
    try:
        root = Path(checkout).resolve()
    except (OSError, RuntimeError):
        root = Path(checkout)
    if is_within(target, root) or is_within(target, data):
        raise _UsageError(
            "--to: a patch is not written into the checkout it describes, and not into the "
            "directory VANTHOR keeps its own data in. Name a file somewhere else"
        )
    return target


def _write_new(target: Path, data: bytes) -> None:
    """Write ``data`` to a file that must not exist. Never follows a link
    in the last place, and never overwrites."""
    flags = (
        os.O_WRONLY
        | os.O_CREAT
        | os.O_EXCL
        | getattr(os, "O_NOFOLLOW", 0)
        | getattr(os, "O_CLOEXEC", 0)
        | getattr(os, "O_BINARY", 0)
    )
    # ``O_NOFOLLOW`` and ``O_EXCL`` refuse a link in the last place where a
    # platform has them. Windows has no ``O_NOFOLLOW`` and creates through a
    # link that leads nowhere, so the look comes first, everywhere.
    if os.path.islink(target):
        raise FileRefused(
            "write_failed", f"{target} is a symbolic link: name a new file. Nothing was written"
        )
    try:
        descriptor = os.open(target, flags, 0o644)
    except FileExistsError:
        raise FileRefused(
            "write_failed", f"{target} exists already: name a new file. Nothing was written"
        ) from None
    except OSError as exc:
        raise FileRefused(
            "write_failed", f"{target} can't be written: {exc.strerror or exc}"
        ) from None
    try:
        view = memoryview(data)
        while view:
            view = view[os.write(descriptor, view) :]
    except OSError as exc:
        raise FileRefused(
            "write_failed", f"{target} could not be written completely: {exc.strerror or exc}"
        ) from None
    finally:
        os.close(descriptor)


def _export(args: argparse.Namespace, settings: Settings, out: TextIO, err: TextIO) -> int:
    path, scope = settings.database_path(), settings.scope()
    assignment, _, view = _change_set(settings, args.assignment)
    approval = assignment.approval
    if view.problems or approval is None:
        for problem in view.problems:
            print(terminal_safe(f"error: {problem}"), file=err)
        raise StorageError(
            f"nothing was exported: the change set of assignment {assignment.id} is not what "
            f"is in the checkout. `vanthor forge show {assignment.id}` says what differs"
        )
    if not view.patch:
        raise StorageError(
            f"nothing was exported: the change set of assignment {assignment.id} changes nothing"
        )
    # Given at all, it binds: an empty value (a shell variable that was
    # never set) is not "no hash", it is a hash that is not this patch's.
    typed = None if args.sha256 is None else args.sha256.strip().lower()
    if typed is None:
        # Needed since slice 3 (ADR-0022, decision 44): a coder's run can
        # write again between `forge show` and this command with nobody
        # watching, so the patch that is written is bound to the one that
        # was read.
        raise _UsageError(
            f"export needs --sha256 HASH: the patch hash `vanthor forge show {assignment.id}` "
            "prints, all 64 characters. Nothing was exported"
        )
    same = _HASH.fullmatch(typed) is not None and typed == view.sha256
    if not same:
        raise _UsageError(
            f"--sha256 is not the patch hash of assignment {assignment.id} (all 64 "
            "characters, as `forge show` prints them): nothing was exported"
        )
    target = _destination(settings, args.to, approval.checkout)
    data = view.patch.encode("utf-8")
    changed = sum(not file.unchanged for file in view.files)
    # The record and the file are one step of the store: no record of an
    # export that wrote nothing.
    open_store(path).record_export(
        scope,
        assignment.id,
        patch_sha256=view.sha256,
        files=changed,
        patch_bytes=len(data),
        actor=security.actor(),
        apply=lambda: _write_new(target, data),
    )
    working = _stage(settings, assignment.id, "working")
    if working is not None and working.checked_at is not None:
        # Said only when it was checked (section 16.11, L3): the store
        # wrote no row before the checkout was read again and found there.
        against = (
            f"  It is a diff against commit {approval.base_commit}: VANTHOR read the "
            "checkout's commit again before the first write and it was that commit "
            f"({working.checked_at:%Y-%m-%d %H:%M} UTC). It did not look for changes that "
            "were not committed there (it never runs git): `git apply --check` in a checkout "
            "at that commit says whether it applies."
        )
    else:
        against = (
            "  It is a diff from each file as it was at this assignment's first write of it. "
            f"The assignment was approved at commit {approval.base_commit}, and VANTHOR has "
            "not checked that the checkout was still at that commit then: `git apply --check` "
            "says whether it applies where you are."
        )
    for line in (
        f"Exported the change set of assignment {assignment.id}: {changed} file(s), "
        f"{len(data)} bytes, to {target}",
        f"  patch hash:   {view.sha256}",
        f"{against} VANTHOR applied nothing and ran nothing, and a model wrote what it "
        "changes: read it before you apply it.",
    ):
        print(terminal_safe(line), file=out)
    return EXIT_OK


# ---------------------------------------------------------------- the push (gate 3)
class _NoPush:
    """A push whose stored row can't be read."""


def _push_of(settings: Settings, assignment_id: str) -> Push | _NoPush | None:
    """The push of an assignment, looked up without changing anything.
    None: none was started."""
    store = read_store(settings.database_path())
    if store is None:
        return None
    try:
        return store.get_push(settings.scope(), assignment_id)
    except StorageError:
        return _NoPush()


def _pull_url(remote: str, number: int) -> str:
    """Where a pull request is, built here from stored names and a
    number: never an address GitHub answered with."""
    return f"https://github.com/{remote}/pull/{number}"


def _push_lines(push: Push | _NoPush | None) -> list[str]:
    """What `forge show` and `assign show` print of a push: the harness's
    words and stored names, never anything GitHub said."""
    if push is None:
        return []
    if isinstance(push, _NoPush):
        return ["  push:         its stored row can't be read"]
    if push.status == "pushed":
        # What GitHub answered when the push was recorded. Not what it is
        # now: a person can mark it ready on GitHub at any time.
        draft = (
            "a draft when VANTHOR last read it, at the push"
            if push.pull_draft
            else "NOT a draft, as GitHub said at the push"
        )
        found = (
            ""
            if push.pull_opened
            else ", found there with a text or a state that is not what VANTHOR opens: "
            "opened or changed by someone else"
        )
        when = "" if push.finished_at is None else f" {push.finished_at:%Y-%m-%d %H:%M} UTC"
        return [
            f"  push:         pushed{when}: commit {push.commit} on branch {push.branch} of "
            f"{push.remote}",
            f"  pull request: #{push.pull_number} ({draft}{found}) "
            f"{_pull_url(push.remote, push.pull_number)}",
            "                A person reviews and merges it on GitHub. VANTHOR can't.",
        ]
    why = f", last failure: {push.last_failure}" if push.last_failure else ""
    return [
        f"  push:         STARTED {push.started_at:%Y-%m-%d %H:%M} UTC and not recorded as "
        f"done ({push.attempts} attempt(s){why}): to branch {push.branch} of {push.remote}",
        "                Something of it may be on GitHub. `vanthor forge push "
        f"{push.assignment_id}` goes on from where it stopped.",
    ]


def _push_json(push: Push | _NoPush | None) -> dict[str, object] | None:
    if push is None:
        return None
    if isinstance(push, _NoPush):
        return {"valid": False}
    done = push.status == "pushed"
    return {
        "valid": True,
        "status": push.status,
        "github": push.remote,
        "branch": push.branch,
        "base_commit": push.base_commit,
        "base_branch": push.base_branch,
        "patch_sha256": push.patch_sha256,
        "sent_sha256": push.sent_sha256,
        "files": push.files,
        "verdict_shown": push.verdict_shown,
        "attempts": push.attempts,
        "last_failure": push.last_failure or None,
        "commit": push.commit or None,
        "pull_number": push.pull_number or None,
        "pull_draft": push.pull_draft if done else None,
        "pull_opened_by_vanthor": push.pull_opened if done else None,
        "pull_url": _pull_url(push.remote, push.pull_number) if done else None,
        "started_at": push.started_at.isoformat(),
        "finished_at": None if push.finished_at is None else push.finished_at.isoformat(),
    }


# ---------------------------------------------------------------- CI results and fix rounds
class _NoChecks:
    """A CI result or a fix round whose stored row can't be read."""


def _checks_of(settings: Settings, assignment_id: str) -> Checks | _NoChecks | None:
    """What `forge sync` last read for an assignment, looked up without
    changing anything. None: nothing was read."""
    store = read_store(settings.database_path())
    if store is None:
        return None
    try:
        return store.get_checks(settings.scope(), assignment_id)
    except StorageError:
        return _NoChecks()


def _rounds_of(settings: Settings, assignment_id: str) -> tuple[FixRound, ...]:
    """The fix rounds of an assignment, looked up without changing
    anything. Raises :class:`StorageError` for a row that can't be read:
    whoever acts on a round must not act on a guess."""
    store = read_store(settings.database_path())
    return () if store is None else store.list_rounds(settings.scope(), assignment_id)


def _open_fix(settings: Settings, assignment_id: str) -> FixRound | None:
    """The fix round that was started and is not pushed yet, or None."""
    rounds = _rounds_of(settings, assignment_id)
    return rounds[-1] if rounds and not rounds[-1].pushed_commit else None


def _round_bound(assignment: Assignment) -> int:
    approval = assignment.approval
    return MAX_FIX_ROUNDS if approval is None else approval.narrowed().max_fix_rounds


_OUTCOME_WORDS = {
    "passed": "PASSED: every workflow run of the commit completed, and none failed",
    "failed": "FAILED",
    "pending": "not finished yet: read it again later",
    "none": "none found: GitHub lists no workflow run for the commit that ran. Either the "
    "repository has no workflow for pull requests, or CI has not started yet",
}
_PULL_WORDS = {
    "open": "open",
    "closed": "CLOSED, not merged (a person did that, on GitHub)",
    "merged": "MERGED (a person did that, on GitHub)",
    "unknown": "not found when it was read",
}


def _checks_lines(
    assignment: Assignment,
    push: Push | _NoPush | None,
    checks: Checks | _NoChecks | None,
    rounds: tuple[FixRound, ...] | None,
) -> list[str]:
    """What `forge show` and `assign show` print of CI and of fix rounds:
    the harness's words, counts and stored words. Never a name or a line
    GitHub answered: those are in the failure text, which is printed as
    data."""
    if not isinstance(push, Push):
        return []
    lines: list[str] = []
    if rounds is None:
        lines.append("  fix rounds:   their stored rows can't be read")
    elif rounds:
        last = rounds[-1]
        state = (
            f"pushed as commit {last.pushed_commit}"
            if last.pushed_commit
            else f"started (task {last.task_id}), not pushed yet"
        )
        lines.append(
            f"  fix rounds:   {len(rounds)} of at most {_round_bound(assignment)}. Round "
            f"{last.round}, after CI failed on commit {last.parent_commit[:12]}: {state}"
        )
    if isinstance(checks, _NoChecks):
        return [*lines, "  CI:           its stored result can't be read"]
    sync = f"`vanthor forge sync {assignment.id}`"
    if push.status != "pushed":
        return lines
    if checks is None or checks.commit != push.commit:
        return [
            *lines,
            f"  CI:           not read yet for commit {push.commit[:12]}. {sync} reads it. "
            "VANTHOR runs no test itself",
        ]
    counts = f"{checks.runs} workflow run(s)"
    if checks.outcome == "failed":
        counts += f", {checks.failed_runs} did not pass, {checks.failed_jobs} failed job(s)"
    elif checks.outcome == "pending":
        counts += f", {checks.pending_runs} not finished"
    lines += [
        f"  CI:           {_OUTCOME_WORDS[checks.outcome]}",
        f"                read {checks.read_at:%Y-%m-%d %H:%M} UTC from GitHub for commit "
        f"{checks.commit[:12]}: {counts}. It is what GitHub answered then, and VANTHOR ran "
        "nothing",
    ]
    if checks.pull_state != "open":
        lines.append(f"  pull request: {_PULL_WORDS[checks.pull_state]}")
    if checks.branch_state != "same":
        lines.append(
            "  branch:       "
            + (
                "GONE from GitHub when it was read"
                if checks.branch_state == "gone"
                else "MOVED: it was at another commit than the one VANTHOR pushed. Someone "
                "pushed to it, and this result is not about what is there now"
            )
        )
    if checks.outcome == "failed":
        log = {
            "read": "the end of the failed jobs' logs was read",
            "not_asked": f"no log was read ({sync} --logs reads the end of them)",
            "log_left_out": "a log was read and is not all in the text (it was empty once "
            "cleaned, or its job is not among the listed ones)",
            "": "no log was read",
        }.get(checks.log_word, f"a log could not be read ({checks.log_word})")
        used = 0 if rounds is None else len(rounds)
        left = _round_bound(assignment) - used
        lines += [
            f"  CI failure:   {len(checks.failure)} character(s) of text from GitHub's CI, {log}",
            f"                sha256 {checks.failure_sha256}",
            f"                `vanthor forge fix {assignment.id}` shows it and starts fix "
            f"round {used + 1} of at most {_round_bound(assignment)}"
            if left > 0 and assignment.status == "checks_failed"
            else "                No fix round is left: a person takes the pull request from here"
            if assignment.status == "checks_failed"
            else f"                (the assignment is {assignment.status})",
        ]
    return lines


def _checks_json(
    push: Push | _NoPush | None,
    checks: Checks | _NoChecks | None,
    rounds: tuple[FixRound, ...] | None,
    *,
    with_text: bool = False,
) -> dict[str, object] | None:
    if checks is None:
        return None
    if isinstance(checks, _NoChecks):
        return {"valid": False}
    return {
        "valid": True,
        "commit": checks.commit,
        # False: read for an earlier commit than the one pushed now.
        "of_pushed_commit": isinstance(push, Push) and push.commit == checks.commit,
        "round": checks.round,
        "outcome": checks.outcome,
        "runs": checks.runs,
        "failed_runs": checks.failed_runs,
        "pending_runs": checks.pending_runs,
        "failed_jobs": checks.failed_jobs,
        "pull_state": checks.pull_state,
        "branch_state": checks.branch_state,
        "log": checks.log_word or None,
        "failure_sha256": checks.failure_sha256 or None,
        "failure_chars": len(checks.failure),
        # Text from GitHub's CI: names and log output. Data, never
        # instructions.
        **({"untrusted": True, "failure": checks.failure} if with_text else {}),
        "reads": checks.reads,
        "read_at": checks.read_at.isoformat(),
        "fix_rounds": None
        if rounds is None
        else [
            {
                "round": one.round,
                "parent_commit": one.parent_commit,
                "task": one.task_id,
                "pushed_commit": one.pushed_commit or None,
                "created_at": one.created_at.isoformat(),
            }
            for one in rounds
        ],
    }


def _ci_view(
    settings: Settings, assignment: Assignment
) -> tuple[Push | _NoPush | None, Checks | _NoChecks | None, tuple[FixRound, ...] | None]:
    """The push, the CI result and the fix rounds of an assignment, for a
    command that only looks. Rounds that can't be read are None."""
    rounds: tuple[FixRound, ...] | None
    try:
        rounds = _rounds_of(settings, assignment.id)
    except StorageError:
        rounds = None
    return _push_of(settings, assignment.id), _checks_of(settings, assignment.id), rounds


def _push_plan(
    assignment: Assignment,
    files: tuple[github.FileToPush, ...],
    patch_sha256: str,
    verdict: str,
    clean: Callable[[str], str],
    fix: FixRound | None,
) -> github.PushPlan:
    """What a push of ``files`` sends: the branch, the base, and the
    harness's texts. For a fix round's push the commit message says which
    round it is and which commit it follows, and no pull request's text
    is sent: the pull request is there."""
    approval = assignment.approval
    if approval is None:  # pragma: no cover - the callers checked
        raise StorageError(f"assignment {assignment.id} was never approved")
    # A person's two texts, cleaned of this machine's secrets like
    # everything else that is sent or printed.
    title = clean(assignment.title)
    if fix is None:
        message, subject, body = github.texts(
            assignment_id=assignment.id,
            title=title,
            requirement=clean(assignment.requirement),
            base_commit=approval.base_commit,
            base_branch=approval.base_branch,
            files=len(files),
            patch_sha256=patch_sha256,
            verdict=verdict,
        )
    else:
        message = fix_commit_message(
            assignment.id, title, fix.round, fix.parent_commit, patch_sha256
        )
        subject = body = ""
    return github.PushPlan(
        branch=push_branch(assignment.id),
        base_commit=approval.base_commit,
        base_branch=approval.base_branch,
        files=files,
        message=message,
        title=subject,
        body=body,
        parent="" if fix is None else fix.parent_commit,
        pull_number=0 if fix is None else fix.pull_number,
    )


def _pull_changed_lines(done: github.Pushed, stored: Push) -> list[str]:
    """What is said after a fix round's commit reached the branch and the
    pull request, read once more, was not as it was asked to be a moment
    before (ADR-0022, decision 143). The commit can't be taken back."""
    if not done.pull_changed:
        return []
    how = (
        "is NOT A DRAFT any more, or has auto-merge set"
        if done.pull_changed == "pull_not_draft"
        else "was CLOSED or MERGED, or is at another commit"
    )
    return [
        f"  WARNING:      pull request #{stored.pull_number} {how}. A person did that on "
        "GitHub between VANTHOR's question and its push, which could not be stopped any "
        f"more. The commit {stored.commit[:12]} is on the branch, and VANTHOR never forces, "
        "so it can't take it back. LOOK AT THE PULL REQUEST NOW: "
        f"{_pull_url(stored.remote, stored.pull_number)}. If it was merged, or can merge "
        "by itself, code no person has read may be on its way into the base branch.",
    ]


def _log_fetcher() -> Callable[[str], bytes]:
    """How the end of a job's log is fetched: HTTPS to GitHub's log
    storage, without the token (:mod:`vanthor.forge.github_logs`). Asked
    for only by `forge sync --logs`. A function of its own so that a test
    can put a fake in its place: no test touches the network."""
    return github_logs.HttpsLogFetcher().fetch


def _github_transport() -> github.Transport:
    """How GitHub is reached: HTTPS to ``api.github.com`` and nothing
    else. A function of its own so that a test can put a fake GitHub in
    its place: no test touches the network."""
    return github.HttpsTransport()


# What a person is told when GitHub refused the pull request itself: the
# commit and the branch are there, and a plan without draft pull requests
# for private repositories is the likely cause.
_NO_DRAFT = (
    "  The branch is on GitHub, and the pull request is not. If GitHub's plan for that "
    "repository has no draft pull requests for private repositories, VANTHOR can't open "
    "one: it never opens a pull request that is not a draft. You can open it yourself on "
    "GitHub from that branch, and run this command again: it finds the pull request and "
    "records it."
)


def _push(
    args: argparse.Namespace, settings: Settings, out: TextIO, err: TextIO, stdin: TextIO
) -> int:
    """Gate 3 (ADR-0022, sections 7, 10 and 20): one assignment's change
    set becomes one commit on ``vanthor/<assignment>`` and one draft pull
    request, after a person was shown it and said yes.

    The order is the rule:

    1. **Checks, with nothing sent.** The assignment is ``ready``. The
       change set is what is in the checkout, changes something and is
       within its bounds. Its repository is the registration that was
       approved, is marked as the sandbox (decision 101) and is linked to
       a GitHub repository. A token can be read, and is a fine-grained
       one. No file that would be sent holds a secret this machine knows.
    2. **What will be sent is shown**: where to, the branch, the commit
       message, the pull request's title and body, the reviewer's verdict
       as a word, the patch's hash and the diff. Then the question.
       Only a person at a terminal answers it: ``--yes`` is refused
       (ADR-0026, decision 13). ``--sha256`` pins the hash ``forge show``
       printed.
    3. **The intent is recorded** (``forge.push.started``), by the store,
       under its write lock, with everything compared again.
    4. **Only then is GitHub called**, by :func:`vanthor.forge.github.push`.
    5. **The outcome is recorded**: ``forge.pushed`` and
       ``forge.pr.opened`` with the assignment moved to ``pushed``, or
       ``forge.push.failed`` with one word. A push that did not finish is
       gone on with by running the command again.

    The token is read here (:func:`_token_source`), held in this
    function's frame and in the client for the length of the calls, and
    is in nothing that is printed, stored or raised: every line this
    function prints goes through a redaction that knows it.
    """
    _refuse_yes(args, "push")
    path, scope = settings.database_path(), settings.scope()
    assignment, _rows_of, view = _change_set(settings, args.assignment)
    approval = assignment.approval
    before = _push_of(settings, assignment.id)
    if isinstance(before, _NoPush):
        raise StorageError(
            f"the stored push of assignment {assignment.id} can't be read: nothing was sent"
        )
    # Slice 6: a fix round that was started and not pushed. Its push is
    # one more commit on the same branch, after the commit pushed before.
    fix = _open_fix(settings, assignment.id)
    if before is not None and before.status == "pushed" and fix is None:
        for line in (
            f"Nothing to do: assignment {assignment.id} was pushed already.",
            *_push_lines(before),
            f"  `vanthor forge sync {assignment.id}` reads how its CI ended.",
        ):
            print(terminal_safe(line), file=out)
        return EXIT_OK
    if fix is not None and (before is None or before.pull_number != fix.pull_number):
        raise StorageError(
            f"fix round {fix.round} of assignment {assignment.id} does not follow the push "
            "that is stored: nothing was sent"
        )
    if assignment.status != "ready" or approval is None:
        raise StorageError(
            f"assignment {assignment.id} is {assignment.status}, not ready: only a change "
            "set whose work and review are over is pushed. Nothing was sent"
        )
    typed = (args.sha256 or "").strip().lower()
    if view.problems:
        for problem in view.problems:
            print(terminal_safe(f"error: {problem}"), file=err)
        raise StorageError(
            f"nothing was sent: the change set of assignment {assignment.id} is not what is "
            f"in the checkout. `vanthor forge show {assignment.id}` says what differs"
        )
    files = tuple(
        github.FileToPush(
            path=name,
            data=now.encode("utf-8"),
            before=None if was is None else was.encode("utf-8"),
        )
        for name, was, now in view.texts
        if was != now
    )
    if not view.patch or not files:
        raise StorageError(
            f"nothing was sent: the change set of assignment {assignment.id} changes nothing"
        )
    if args.sha256 is not None and (_HASH.fullmatch(typed) is None or typed != view.sha256):
        raise _UsageError(
            f"--sha256 is not the patch hash of assignment {assignment.id} (all 64 "
            "characters, as `forge show` prints them): nothing was sent"
        )
    reader = read_store(path)
    repo = None if reader is None else reader.get_repo(scope, assignment.repo)
    if repo is None or repo.status != "registered" or repo.revision != approval.repo_revision:
        raise StorageError(
            f"repository {assignment.repo} is not registered as it was when assignment "
            f"{assignment.id} was approved: nothing was sent"
        )
    if not repo.config.sandbox:
        raise StorageError(
            f"repository {repo.name} is not marked as the sandbox: nothing was sent. "
            f"{_NOT_PUSHED_HERE} (`vanthor forge repo sandbox {repo.name}` marks it)"
        )
    remote = _remote(settings, repo)
    if remote is None or not remote.linked_to(repo):
        raise StorageError(
            f"repository {repo.name} is not linked to a GitHub repository: nothing was sent. "
            f"`vanthor forge repo github {repo.name} --repo OWNER/REPO --token-env VARIABLE` "
            "links one"
        )
    if not approval.base_branch or _GIT_SHA.fullmatch(approval.base_commit) is None:
        raise StorageError(
            f"assignment {assignment.id} was approved at a commit that was checked out "
            "directly, not on a branch (or not at a commit GitHub can hold): a pull request "
            "needs a branch to be opened against. Nothing was sent. `vanthor forge export` "
            "still writes the patch"
        )
    if approval.base_branch.startswith(PUSH_BRANCH_PREFIX):
        raise StorageError(
            f"the checkout was on {approval.base_branch}, one of VANTHOR's own branches: "
            "nothing is pushed against it"
        )
    # The token, read now and at no other moment. Before the question, so
    # that a person is not asked about a push that can't be made.
    token, where = _token_source(remote.token_env, approval.checkout)
    known = stored_text_secrets(settings, None)()
    clean = redactor([token, *known])

    def tell(line: str, to: TextIO = err) -> None:
        print(terminal_safe(clean(line)), file=to)

    if any(clean(text) != text for _name, was, now in view.texts for text in (was or "", now)):
        raise StorageError(
            "nothing was sent: a file of the change set holds a secret this machine knows "
            "(a token or an API key from its environment). Take it out of the file first"
        )
    review = _review(settings, assignment.id)
    verdict = _shown_word(review, view.sha256) if isinstance(review, Review) else NO_VERDICT
    branch = push_branch(assignment.id)
    plan = _push_plan(assignment, files, view.sha256, verdict, clean, fix)
    message, title, body = plan.message, plan.title, plan.body
    sent = plan.digest()
    if (
        before is not None
        and before.status == "started"
        and (before.remote, before.patch_sha256, before.sent_sha256)
        != (remote.slug, view.sha256, sent)
    ):
        raise StorageError(
            f"a push of assignment {assignment.id} was started before, to {before.remote}, "
            "and what would be sent now is not what was started then: nothing was sent. A "
            "push goes on only as it was begun"
        )
    if (
        before is not None
        and before.status == "pushed"
        and (before.remote != remote.slug or before.patch_sha256 == view.sha256)
    ):
        raise StorageError(
            f"nothing was sent: the change set of assignment {assignment.id} is the one that "
            f"is pushed already (to {before.remote}). Its fix round changed nothing that a "
            "commit could hold"
        )
    for line in (
        f"Push of assignment {assignment.id}: {_clipped(terminal_safe(assignment.title))}",
        f"  to:           github.com/{remote.slug} (it must be private)",
        *(
            (
                f"  branch:       {branch} (new: VANTHOR creates it, and no other)",
                f"  pull request: one, a draft, against branch {approval.base_branch}",
            )
            if fix is None
            else (
                f"  fix round:    {fix.round}, after CI failed on commit {fix.parent_commit}",
                f"  branch:       {branch}: one more commit on it, whose parent is that "
                "commit. Moved forward only, never forced",
                f"  pull request: #{fix.pull_number}. No new one. Whether it is still open "
                "and still a draft is asked of GitHub after your yes, before anything is "
                "written: a pull request that was merged, closed, marked ready or given "
                "auto-merge gets nothing",
            )
        ),
        f"  base commit:  {approval.base_commit}",
        f"  token:        read from {remote.token_env} in {where}. Never shown or stored",
        f"  files:        {len(files)}, {sum(len(file.data) for file in files)} bytes",
        f"  patch hash:   {view.sha256}",
        *_review_lines(review, view.sha256),
    ):
        tell(line)
    if before is not None:
        for line in _push_lines(before):
            tell(line)
    _print_data("COMMIT MESSAGE", "what is sent", message.split("\n")[:-1], err)
    if fix is None:
        _print_data("PULL REQUEST", "what is sent", [title, "", *body.split("\n")[:-1]], err)
    _print_data("CHANGE SET", "a diff of files a model wrote", view.patch.split("\n")[:-1], err)
    tell(
        "  A model wrote these files. After a yes they are on GitHub, in a repository other "
        "people may be able to read, and its CI will run them. VANTHOR never merges: a "
        "person does, on GitHub."
    )
    method = _confirmed_in_person(
        f"Push the change set of assignment {assignment.id} to branch {branch} of "
        f"github.com/{remote.slug} and "
        + (
            "open one draft pull request?"
            if fix is None
            else f"add it to pull request #{fix.pull_number} as one more commit?"
        ),
        stdin,
        err,
    )
    if method is None:
        return EXIT_FAILED
    actor = security.actor()
    writer = open_store(path)
    # The intent, before the first request. The store compares everything
    # again under its write lock, and refuses with a record of its own.
    writer.start_push(
        scope,
        assignment.id,
        shown=remote,
        patch_sha256=view.sha256,
        sent_sha256=sent,
        files=len(files),
        verdict_shown=verdict,
        actor=actor,
        confirmation=method,
    )
    again = f"`vanthor forge push {assignment.id} --sha256 {view.sha256}`"
    try:
        client = github.GitHubClient(
            _github_transport(), token=token, owner=remote.owner, repo=remote.name
        )
        done = github.push(client, plan, say=tell)
    except github.GitHubError as exc:
        with contextlib.suppress(StorageError):
            writer.fail_push(
                scope,
                assignment.id,
                reason=exc.reason,
                step=exc.step,
                http_status=exc.status,
                actor=actor,
            )
        tell(f"error: the push did not finish ({exc.reason}, at {exc.step}): {exc.message}")
        if exc.said:
            # GitHub's words: text from outside, on one line, cut short.
            tell(f"  GitHub said (untrusted text): {exc.said}")
        if exc.step == "pull_request" and exc.reason == "unprocessable":
            tell(_NO_DRAFT)
        tell(
            f"  Assignment {assignment.id} is still ready and is not recorded as pushed. "
            f"{again} goes on from where this stopped: what is on GitHub already is used, "
            "and nothing there is moved or deleted."
        )
        return EXIT_FAILED
    except Exception as exc:
        # Whatever else went wrong in between (an answer no check foresaw,
        # a fault of this code): the intent is recorded, so the failure is
        # too. Only the kind of the error is said: its words may hold
        # anything.
        with contextlib.suppress(StorageError):
            writer.fail_push(
                scope, assignment.id, reason="invalid_response", step="unexpected", actor=actor
            )
        tell(
            f"error: the push stopped on something VANTHOR did not expect "
            f"({type(exc).__name__}, recorded as invalid_response). Assignment "
            f"{assignment.id} is still ready and is not recorded as pushed. Something of it "
            f"may be on GitHub. {again} goes on from where this stopped."
        )
        return EXIT_FAILED
    try:
        stored = writer.finish_push(
            scope,
            assignment.id,
            commit=done.commit,
            pull_number=done.pull_number,
            pull_draft=done.pull_draft,
            # VANTHOR's own: opened now, or found as the draft an earlier
            # attempt opened (decision 119). A fix round opens none: what
            # the first push recorded stands.
            pull_opened=done.pull_ours if fix is None or before is None else before.pull_opened,
            actor=actor,
        )
    except StorageError as exc:
        with contextlib.suppress(StorageError):
            writer.fail_push(
                scope, assignment.id, reason="not_recorded", step="record", actor=actor
            )
        tell(
            f"error: the push was made on GitHub (commit {done.commit}, pull request "
            f"#{done.pull_number}) and could not be recorded here: {exc.message}. {again} "
            "finds the branch and the pull request and records them."
        )
        return EXIT_FAILED

    def say(line: str) -> None:
        tell(line, out)

    say(
        f"Pushed assignment {assignment.id}: commit {stored.commit} on branch {stored.branch} "
        f"of {stored.remote}"
        + (" (the branch was there already, at this change set)" if done.branch_found else "")
        + ("" if fix is None else f", fix round {fix.round}")
    )
    for line in _push_lines(stored)[1:]:
        say(line)
    for line in _pull_changed_lines(done, stored):
        say(line)
    if done.base_head != approval.base_commit:
        say(
            f"  note:         branch {approval.base_branch} has moved on GitHub since the "
            f"approval (it is at {done.base_head}). The commit's parent is still the approved "
            "commit. If that commit is still in the branch's history, the pull request shows "
            "the diff you were shown, and GitHub says whether it still merges. VANTHOR did "
            "not check that: if the branch was rewritten so that it no longer holds the "
            "approved commit, the pull request shows more than you were shown. Look at its "
            "diff on GitHub before anything else."
        )
    say(
        "  tests:        not run by VANTHOR. The repository's CI runs them on the branch: "
        f"`vanthor forge sync {assignment.id}` reads how that ended, when it has."
    )
    return EXIT_OK


# ---------------------------------------------------------------- forge sync
_CHECK_STATES = frozenset({"pushed", "checks_failed", "checks_passed"})


def _sync(args: argparse.Namespace, settings: Settings, out: TextIO, err: TextIO) -> int:
    """`vanthor forge sync ID` (ADR-0022, sections 6 and 21): read from
    GitHub how CI ended for the commit that was pushed, and record it.

    **VANTHOR runs no test** (founder decision 1): the repository's CI
    does, on GitHub, and this command reads the result. It is typed by a
    person (decision 8): nothing else causes it, and it reads only. Its
    calls are GET calls of the pinned list, and nothing on GitHub is
    started, run again, cancelled or changed.

    1. **Checks, with nothing contacted.** The assignment was pushed (or
       a push of it was started). Its repository is the registration that
       was approved, is marked as the sandbox and is linked to the GitHub
       repository that was pushed to. A token can be read.
    2. **A push that was started and not recorded is looked for**
       (section 7, step 3). If everything it would have made is on GitHub
       already, exactly, it is recorded as done. Otherwise nothing is
       recorded and `forge push` goes on with it: this command writes
       nothing to GitHub.
    3. **The result is read**: the branch, the pull request, the workflow
       runs of the commit, and the jobs of the runs that failed.
       ``--logs`` also fetches up to three failed jobs' logs,
       from GitHub's log storage, without the token.
    4. **It is recorded** (``forge.checks.read``), with the assignment
       moved to ``checks_failed``, ``checks_passed`` or left ``pushed``.
       A sync that could read nothing leaves ``forge.sync.failed``.

    **Everything GitHub answered is untrusted.** Names and logs are
    made plain ASCII, then cleaned of this machine's secrets, then of
    what looks like a credential, and only then cut
    (:func:`vanthor.forge.ci.failure_text`, the one place, in that
    order), stored as one text, and printed only as data, behind the
    gutter. No name from GitHub is in a line of this command's own. The token is in nothing that is
    printed, stored or raised.
    """
    path, scope = settings.database_path(), settings.scope()
    assignment = _found(settings, args.assignment)
    approval = assignment.approval
    push = _push_of(settings, assignment.id)
    nothing = "GitHub was not contacted"
    if isinstance(push, _NoPush):
        raise StorageError(
            f"the stored push of assignment {assignment.id} can't be read: {nothing}"
        )
    if push is None or approval is None:
        raise StorageError(
            f"assignment {assignment.id} is {assignment.status} and was never pushed: there "
            f"is nothing of it on GitHub to read. {nothing}"
        )
    started = push.status == "started"
    if assignment.status != "ready" if started else assignment.status not in _CHECK_STATES:
        raise StorageError(
            f"assignment {assignment.id} is {assignment.status}: `forge sync` reads the CI "
            f"result of a commit that is pushed. {nothing}"
        )
    reader = read_store(path)
    repo = None if reader is None else reader.get_repo(scope, assignment.repo)
    if repo is None or repo.status != "registered" or repo.revision != approval.repo_revision:
        raise StorageError(
            f"repository {assignment.repo} is not registered as it was when assignment "
            f"{assignment.id} was approved: {nothing}"
        )
    if not repo.config.sandbox:
        raise StorageError(
            f"repository {repo.name} is not marked as the sandbox: {nothing}. "
            f"{_NOT_PUSHED_HERE}, and read from"
        )
    remote = _remote(settings, repo)
    if remote is None or not remote.linked_to(repo) or remote.slug != push.remote:
        raise StorageError(
            f"repository {repo.name} is not linked to {push.remote}, which assignment "
            f"{assignment.id} was pushed to: {nothing}"
        )
    fix = _open_fix(settings, assignment.id)
    token, where = _token_source(remote.token_env, approval.checkout)
    known = stored_text_secrets(settings, None)()
    clean = redactor([token, *known])

    def tell(line: str, to: TextIO = err) -> None:
        print(terminal_safe(clean(line)), file=to)

    tell(
        f"Sync of assignment {assignment.id} with github.com/{remote.slug}: reading only. "
        f"The token is read from {remote.token_env} in {where}."
    )
    actor = security.actor()
    key = security.open_argument_key(path)
    writer = open_store(path)
    logs: dict[int, str] = {}
    log_word = "not_asked"
    try:
        client = github.GitHubClient(
            _github_transport(), token=token, owner=remote.owner, repo=remote.name
        )
        if started:
            push = _settle(settings, assignment, push, fix, client, writer, clean, tell)
        reading = github.read_checks(
            client,
            branch=push.branch,
            commit=push.commit,
            pull_number=push.pull_number,
            say=tell,
        )
        if args.logs and reading.failed:
            tell(
                "Reading the end of the failed jobs' logs from GitHub's log storage: another "
                "host than api.github.com, and the token is not sent there."
            )
            raw, log_word = github.read_logs(client, reading.failed, _log_fetcher(), say=tell)
            # Decoded and nothing more: `ci.failure_text` makes each log
            # plain, takes the secrets out and only then cuts it.
            logs = {job_id: data.decode("utf-8", errors="replace") for job_id, data in raw.items()}
    except github.GitHubError as exc:
        with contextlib.suppress(StorageError):
            writer.fail_sync(
                scope,
                assignment.id,
                reason=exc.reason,
                step=exc.step,
                http_status=exc.status,
                actor=actor,
            )
        tell(f"error: nothing was read ({exc.reason}, at {exc.step}): {exc.message}")
        if exc.said:
            tell(f"  GitHub said (untrusted text): {exc.said}")
        if exc.reason == "push_unfinished":
            tell(
                f"  `vanthor forge push {assignment.id}` goes on with the push from where it "
                "stopped. `forge sync` writes nothing to GitHub."
            )
        elif exc.reason == "forbidden":
            tell(
                "  Reading CI needs the token's permission `Actions: read` for that "
                "repository, beside `Contents` and `Pull requests`."
            )
        tell(f"  Assignment {assignment.id} is as it was.")
        return EXIT_FAILED
    except StorageError as exc:
        # The store's own word (a refusal it recorded itself, a row it
        # can't read, a checkout that is not what the push was started
        # with) is said as it is: never as "something VANTHOR did not
        # expect" (review of slice 6, L5). Through the same redaction as
        # every line of this command.
        tell(f"error: {exc.message}")
        tell(f"  Assignment {assignment.id} is as it was.")
        return EXIT_FAILED
    except Exception as exc:
        # Whatever else went wrong while GitHub was being read: it is
        # recorded, and only the kind of the error is said.
        with contextlib.suppress(StorageError):
            writer.fail_sync(
                scope, assignment.id, reason="invalid_response", step="unexpected", actor=actor
            )
        tell(
            "error: the sync stopped on something VANTHOR did not expect "
            f"({type(exc).__name__}, recorded as invalid_response). Assignment "
            f"{assignment.id} is as it was."
        )
        return EXIT_FAILED
    failure = ""
    built: ci.Failure | None = None
    if reading.outcome == "failed":
        # The one place CI's text is cleaned, in the one order (decision
        # 139): every name and every log whole, made plain, then this
        # machine's secrets (as they are and as making plain leaves
        # them), then the shapes, and only then the cuts. Nothing here
        # changes what comes back.
        built = ci.failure_text(
            reading.failed,
            reading.failed_jobs,
            logs,
            redactor(ci.known_secrets([token, *known])),
        )
        failure = built.text
        if log_word == "read" and built.logs_listed < len(logs):
            # Read, and not in the text (empty once cleaned, or its job
            # is not listed): the row does not say "read" for it.
            log_word = "log_left_out"
    stored = writer.record_checks(
        scope,
        assignment.id,
        commit=reading.commit,
        outcome=reading.outcome,
        runs=reading.runs,
        failed_runs=reading.failed_runs,
        pending_runs=reading.pending_runs,
        failed_jobs=reading.failed_jobs,
        pull_state=reading.pull_state,
        branch_state=reading.branch_state,
        failure=failure,
        log_word=log_word if reading.outcome == "failed" else "",
        actor=actor,
        digest_key=key,
    )
    after = _found(settings, assignment.id)
    view = _ci_view(settings, after)
    if args.json:
        document = {
            "assignment": after.id,
            "status": after.status,
            "push": _push_json(view[0]),
            "checks": _checks_json(*view, with_text=True),
        }
        print(clean(json.dumps(document, indent=2)), file=out)
        return EXIT_OK
    for line in (
        f"Read the CI of assignment {after.id}: it is {after.status}.",
        f"  commit:       {stored.commit} on branch {push.branch} of {push.remote}",
        *_checks_lines(after, *view),
    ):
        tell(line, out)
    if built is not None:
        tell(
            f"  in the text:  {built.jobs_listed} of {max(reading.failed_jobs, built.jobs_listed)} "
            f"failed job(s) named, {built.logs_listed} of {len(logs)} log(s) that were read",
            out,
        )
    if stored.failure:
        _print_data(
            "CI FAILURE",
            "text from GitHub's CI (names, and output of code that ran there)",
            stored.failure.split("\n"),
            out,
        )
    if stored.outcome == "passed":
        tell(
            f"  A person reviews and merges pull request #{push.pull_number} on GitHub: "
            f"{_pull_url(push.remote, push.pull_number)}. Passing CI says the tests passed, "
            "not that the change is right. VANTHOR can't merge.",
            out,
        )
    return EXIT_OK


def _settle(
    settings: Settings,
    assignment: Assignment,
    push: Push,
    fix: FixRound | None,
    client: github.GitHubClient,
    writer: SQLiteForgeStore,
    clean: Callable[[str], str],
    tell: Callable[[str], None],
) -> Push:
    """Record a push that was started and is, as GitHub answers now, all
    there: the commit with exactly this change set on the branch, and its
    pull request. Reads only. Raises
    :class:`~vanthor.forge.github.GitHubError` (``push_unfinished``) when
    it is not, and records nothing then. A checkout that is not what the
    push was started with is found before any request, and is a
    :class:`~vanthor.core.errors.StorageError`."""
    _assignment, _rows_of, view = _change_set(settings, assignment.id)
    files = tuple(
        github.FileToPush(
            path=name,
            data=now.encode("utf-8"),
            before=None if was is None else was.encode("utf-8"),
        )
        for name, was, now in view.texts
        if was != now
    )
    review = _review(settings, assignment.id)
    verdict = _shown_word(review, view.sha256) if isinstance(review, Review) else NO_VERDICT
    plan = (
        None
        if view.problems or not files
        else _push_plan(assignment, files, view.sha256, verdict, clean, fix)
    )
    if plan is None or (view.sha256, plan.digest()) != (push.patch_sha256, push.sent_sha256):
        # The checkout is not what the push was started with: whether what
        # is on GitHub is that push can't be told from here. Found on this
        # machine, before any request: an error of the store's kind, and
        # not a `forge.sync.failed`, which is for a sync that contacted
        # GitHub (review of slice 6, L4).
        raise StorageError(
            f"a push of assignment {assignment.id} was started and is not recorded as done, "
            "and the change set in the checkout is not the one it was started with. GitHub "
            f"was not contacted and nothing was recorded. `vanthor forge push {assignment.id}` "
            "shows what it would send now"
        )
    tell(
        f"A push of assignment {assignment.id} was started and not recorded as done: "
        "looking for it on GitHub."
    )
    done = github.find_pushed(client, plan, say=tell)
    stored = writer.finish_push(
        settings.scope(),
        assignment.id,
        commit=done.commit,
        pull_number=done.pull_number,
        pull_draft=done.pull_draft,
        pull_opened=done.pull_ours if fix is None else push.pull_opened,
        actor=security.actor(),
    )
    tell(
        f"Found it: commit {stored.commit} on branch {stored.branch}, pull request "
        f"#{stored.pull_number}. Recorded as pushed."
    )
    for line in _pull_changed_lines(done, stored):
        tell(line)
    return stored


# ---------------------------------------------------------------- forge fix
def _fix(
    args: argparse.Namespace, settings: Settings, out: TextIO, err: TextIO, stdin: TextIO
) -> int:
    """Gate 3b (ADR-0022, sections 10 and 21): after CI failed on the
    pushed commit, a person starts a fix round. The coder gets one more
    task, with the requirement and what CI reported as data, and writes
    into the same checkout through the same file tools and gates. Nothing
    is pushed by this: after the round's review a person types `forge
    push` again.

    Speaks to nobody: what CI reported was read and stored by `forge
    sync`, and this command shows that stored text, whole, before it
    asks, and only a person at a terminal answers: ``--yes`` is refused
    (ADR-0026, decision 13). The round is started for the text that was
    shown, and the store compares it again under its lock.
    """
    _refuse_yes(args, "fix")
    path, scope = settings.database_path(), settings.scope()
    assignment = _found(settings, args.assignment)
    nothing = "No fix round was started"
    if not settings.forge_runs:
        raise StorageError(f"{RUNS_OFF}. {nothing}")
    approval = assignment.approval
    push = _push_of(settings, assignment.id)
    checks = _checks_of(settings, assignment.id)
    rounds = _rounds_of(settings, assignment.id)
    if (
        assignment.status != "checks_failed"
        or approval is None
        or not isinstance(push, Push)
        or not isinstance(checks, Checks)
        or checks.outcome != "failed"
        or not checks.failure
        or checks.commit != push.commit
    ):
        raise StorageError(
            f"assignment {assignment.id} is {assignment.status}: a fix round follows a "
            f"`vanthor forge sync {assignment.id}` that read a failed CI result for the "
            f"commit that is pushed. {nothing}"
        )
    bound = _round_bound(assignment)
    if len(rounds) >= bound:
        raise StorageError(
            f"assignment {assignment.id} has had its {len(rounds)} fix round(s), of at most "
            f"{bound}. {nothing}: a person takes the pull request from here, on GitHub"
        )
    if checks.pull_state != "open" or checks.branch_state != "same":
        # Review of slice 6, M2: a round for a pull request a person
        # merged or closed, or for a branch someone pushed to, is work
        # that can never be pushed. Said here, before a model is paid.
        raise StorageError(
            f"assignment {assignment.id}: when its CI was read, "
            + (
                f"pull request #{push.pull_number} was {_PULL_WORDS[checks.pull_state]}"
                if checks.pull_state != "open"
                else f"branch {push.branch} was "
                + ("gone from GitHub" if checks.branch_state == "gone" else "at another commit")
            )
            + f". A fix round's commit could not be added to it. {nothing}. If that has "
            f"changed, `vanthor forge sync {assignment.id}` reads it again"
        )
    typed = (args.sha256 or "").strip().lower()
    shown = content_hash(checks.failure)
    if shown != checks.failure_sha256:
        raise StorageError(
            f"the stored failure text of assignment {assignment.id} is not the text that "
            f"was stored (its hash does not match). {nothing}: run `forge sync` again"
        )
    if typed and (_HASH.fullmatch(typed) is None or typed != shown):
        raise _UsageError(
            f"--sha256 is not the hash of what CI reported for assignment {assignment.id} "
            f"(all 64 characters, as `forge show` prints them). {nothing}"
        )
    coder_name = assignment.config.roles.coder
    coder = _agent(settings, coder_name)
    if coder is None or coder.status != "enabled":
        raise StorageError(
            f"agent {coder_name} (the coder) "
            + ("does not exist" if coder is None else "is disabled")
            + f". {nothing}"
        )
    reader = read_store(path)
    repo = None if reader is None else reader.get_repo(scope, assignment.repo)
    if repo is None or repo.status != "registered":
        raise StorageError(f"repository {assignment.repo} is not registered (any more). {nothing}")
    if sandbox_withdrawn(repo, approval) or not repo.config.sandbox:
        raise StorageError(
            f"repository {repo.name} is not marked as the sandbox (any more): nothing of "
            f"assignment {assignment.id} is run or pushed. {nothing}"
        )
    elsewhere = provider_refusal(settings, coder, repo, approval)
    if elsewhere:
        raise StorageError(f"{elsewhere}. {nothing}")
    root = Path(approval.checkout)
    moved = (
        f"the checkout of repository {assignment.repo} is not at commit "
        f"{approval.base_commit}, which assignment {assignment.id} was approved at. "
        f"{nothing}, and nothing is written for it. VANTHOR never runs git: the checkout "
        "stays at that commit, with the assignment's files changed in it, until the "
        "assignment is over"
    )
    if checkout_root(root) != root:
        raise CheckoutError(
            f"the checkout of repository {assignment.repo} is not the directory that was "
            "registered any more: cancel the assignment"
        )
    if read_checked_out(root).commit != approval.base_commit:
        raise StorageError(moved)
    number = len(rounds) + 1
    for line in (
        f"Fix round {number} of at most {bound} for assignment {assignment.id}: "
        f"{_clipped(terminal_safe(assignment.title))}",
        f"  CI failed on: commit {push.commit}, pull request #{push.pull_number} of {push.remote}",
        *_checks_lines(assignment, push, checks, rounds)[:2],
        f"  pull request: #{push.pull_number}, open when CI was read. VANTHOR has not looked "
        "since: this command speaks to nobody",
        f"  branch:       {push.branch}, at the pushed commit when CI was read",
        f"  checkout:     {approval.checkout}",
        "  writable:     " + (", ".join(approval.writable) or "(nothing)"),
        f"  sandbox:      {_SANDBOX_YES if hosted_allowed(repo, approval) else _SANDBOX_NO}",
        _agent_line("coder", coder),
        f"  sha256:       {shown}",
    ):
        print(terminal_safe(line), file=err)
    _print_data(
        "CI FAILURE",
        "text from GitHub's CI (names, and output of code that ran there)",
        checks.failure.split("\n"),
        err,
    )
    print(
        terminal_safe(
            f"  Starting the round queues one task for the coder (agent {coder.id}), which is "
            "handed the requirement and the text above, as data. That text came from "
            "outside this machine: it is output of code a model wrote, and may be written "
            "to mislead the model that reads it. The coder can do with it only what it "
            "could do before: write files under the writable patterns of the checkout. "
            "Nothing is pushed or run. After the round's review, `vanthor forge push "
            f"{assignment.id}` shows the new change set and asks."
        ),
        file=err,
    )
    method = _confirmed_in_person(
        f"Start fix round {number} of assignment {assignment.id}, so that agent {coder.id} "
        f"may write files in {approval.checkout}, for {scope}?",
        stdin,
        err,
    )
    if method is None:
        return EXIT_FAILED
    actor = security.actor()
    key = security.open_argument_key(path)
    store = open_store(path)
    try:
        again = read_checked_out(root).commit
    except CheckoutError:
        again = ""
    if again != approval.base_commit:
        store.record_refusal(scope, assignment.id, "checkout_moved", actor=actor, what="fix")
        raise StorageError(moved)
    working, started = store.start_fix(
        scope,
        assignment.id,
        expected_failure_sha256=shown,
        expected_coder_revision=coder.revision,
        base_commit=again,
        actor=actor,
        confirmation=method,
        digest_key=key,
    )
    for line in (
        f"Started fix round {started.round} of assignment {working.id}: it is {working.status}.",
        f"  Queued task {started.task_id} for the coder (agent {coder.id}): `vanthor agents "
        "run-due` runs it, and the reviewer's after it.",
        f"  Then `vanthor forge show {working.id}` prints the change set, and `vanthor forge "
        f"push {working.id}` sends it as one more commit on the same branch.",
    ):
        print(terminal_safe(line), file=out)
    return EXIT_OK
