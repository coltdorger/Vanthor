"""The Claude Code coder bridge: one process of the Claude Code CLI as the
coder of one stage of Forge (ADR-0026). Launches disabled by ADR-0030.

**This is the second, and the only other, module in ``src/`` that may start
a process.** The first is the plugin host (``plugins/host_process.py``,
ADR-0019). AGENTS.md forbids ``subprocess`` everywhere else, the founder
decided this exception on 2026-12-11 ("this claude code sub can be the
forge", ADR-0026, decision 2), and
``tests/security/test_security_invariants.py`` holds both halves: these two
files may, nothing else does. The rules this file follows are the plugin
host's, and are pinned by the same test so that the exception can't grow
quietly:

* **One call site, an argument list, never a shell.** The program is an
  absolute path a person configured (``VANTHOR_CLAUDE_CODE_PATH``). The
  arguments are the constants of :data:`FLAGS` and a model name of a fixed
  shape. Nothing a model wrote, nothing of a requirement and nothing read
  from a repository is on the command line.
* **The prompt goes to the child's stdin**: no length limit of a command
  line, nothing in the process list, and nothing to quote.
* **A minimal, explicit environment**, built from an allowlist of names
  (:func:`child_environment`). No ``VANTHOR_*`` variable, no token and no
  API key can be on it: they are not on the list, and a name that looks
  like one is refused even if it were. This module does not read
  ``os.environ``: the caller hands the environment in.
* **A working directory of its own** (:func:`make_copy`): a fresh directory
  below one only this account may enter, holding a copy of what the
  coder's ``repo_read`` could read, without ``.git``, without the files
  Claude Code treats as instructions and without anything Windows would
  run by its name. Never the checkout.
* **Bounded.** One deadline for the whole process, a cap on one line and on
  all of stdout, nothing kept of stderr, and the child and whatever it
  started can always be ended (a process group on POSIX, a job object on
  Windows, and without a job object nothing is started there).
* **A tripwire, not a wall** (:func:`watch`, :func:`changed_outside`): the
  real checkout and the parts of its ``.git`` that run or configure
  something are hashed before the process and again after it. A
  difference means the CLI's confinement did not hold, and the caller
  takes nothing. It sees a write after it happened, in those places only.
* **Called by one module**: ``cli/forge_run.py``. The runtime, the gateway,
  every tool and ``agents/`` name nothing of this file.

**What this module does not do.** It opens no store, reads no setting and
decides nothing about an assignment: it imports the pure path rules of
``memory/forge.py`` and the file walk of ``forge/files.py`` and nothing
else of VANTHOR. It writes nothing into a checkout. Whether a file the
child changed in its copy becomes a change is decided by
``cli/forge_run.py``, which records each one with the store's
``record_write``, the call ``repo_write`` makes.

**The init check** (:func:`run`). With ``--output-format stream-json`` the
CLI says, before its first model call, which tools, MCP servers, permission
mode and credential the process really has, and which version it is. This
module reads that event and ends the process at once unless it is exactly
what the command line asked for. A flag that silently stopped working in a
CLI update shows here, on every run.

**It is a process boundary, not a confinement.** The child runs under the same
operating-system account. What keeps its file tools in the working
directory is the CLI's own ``--restricted`` mode, which is the CLI's
promise and not VANTHOR's. The tripwire notices a broken promise in the
checkout. It does not notice a file that was read, or one written
anywhere else. See ADR-0026, "Review fixes" and "What could go wrong", and
SECURITY.md.
"""

from __future__ import annotations

import contextlib
import ctypes  # the job object on Windows, and nothing else (ADR-0026, decision 12)
import hashlib
import json
import os
import re
import shutil
import signal
import stat
import subprocess  # the second recorded exception to the no-subprocess rule (ADR-0026)
import sys
import tempfile
import threading
import time
from collections.abc import Callable, Iterator, Mapping, Sequence
from dataclasses import dataclass, field, replace
from pathlib import Path, PurePath
from typing import IO, Any

from vanthor.forge import files
from vanthor.memory.forge import (
    MAX_FILE_BYTES,
    Approval,
    FileRefused,
    is_within,
    read_refusal,
    why_not_path,
)

# ---------------------------------------------------------------- the command line
# The five built-in tools of Claude Code the coder is given: read, search,
# write. No Bash, no PowerShell, no WebFetch, no WebSearch, no Agent, no
# notebook. Adding one is an ADR (ADR-0026, decision 5).
TOOLS = ("Read", "Edit", "Write", "Glob", "Grep")
# File edits are not asked about (nobody is there), and anything else that
# would ask is denied, not waited for (decision 6).
PERMISSION_MODE = "acceptEdits"
# Everything on the command line but the program and the model's name. Each
# flag is explained in ADR-0026, section 3, with what the CLI's own help
# says of it. Checked against `claude --help` of 2.1.340 and 2.1.345.
FLAGS = (
    "-p",
    "--restricted",
    "--safe-mode",
    "--tools",
    "Read,Edit,Write,Glob,Grep",
    "--permission-mode",
    "acceptEdits",
    "--permission-prompts",
    "none",
    "--strict-mcp-config",
    "--disable-slash-commands",
    "--no-chrome",
    "--no-session-persistence",
    "--max-turns",
    "40",
    "--output-format",
    "stream-json",
    "--verbose",
)
MAX_TURNS = 40
# A model's name as it may stand on the command line (decision 10: a named
# model is required). Nothing with a space, a quote or a leading dash.
MODEL_PATTERN = re.compile(r"[A-Za-z0-9][A-Za-z0-9._-]{0,99}")
# The versions of the CLI the init check was repeated against (decision
# 11), lowest and highest. A version outside is refused until a person has
# run the check of ADR-0026, section 3, and this constant is changed.
TESTED_VERSIONS = ((2, 1, 340), (2, 1, 345))
_VERSION = re.compile(r"(\d{1,6})\.(\d{1,6})\.(\d{1,6})")

# ---------------------------------------------------------------- bounds
# One deadline for the whole process.
DEADLINE_SECONDS = 900.0
# With ``--verbose`` the CLI prints every tool result, so every file it
# reads comes back on stdout: 40 turns on a copy of up to 20 MB pass 4 MiB
# (ADR-0015's figure, for a CLI with no tool) on an ordinary run, and each
# such end would cost one of the day's six runs. Nothing of stdout is kept
# but the result event, so what needs a bound is memory, which is one
# line's. The total is a guard against a process that prints for ever, and
# the deadline is the other one (ADR-0026, "Review fixes", L6).
MAX_LINE_BYTES = 8 * 1024 * 1024
MAX_STDOUT_BYTES = 256 * 1024 * 1024
MAX_STDERR_BYTES = 64 * 1024
# What a count from the CLI's result event is cut to: a number a process
# printed is not written into a ledger as it came.
MAX_COUNT = 10**9
# How much of the checkout is copied, or the stage is refused before
# anything starts.
MAX_COPY_FILES = 2_000
MAX_COPY_BYTES = 20_000_000
# How many names of a tree are looked at, in the checkout or in the copy.
MAX_WALK_ENTRIES = 50_000
# The tripwire (:func:`watch`) looks at every name of the checkout, also
# the ones no coder may read, so its bound is wider. Past it nothing is
# started: a tree that is watched in part is not watched. Up to this many
# bytes are hashed, in the order of the walk, and a file after that is
# compared by its size and its time of change.
MAX_WATCH_ENTRIES = 200_000
MAX_WATCH_HASH_BYTES = 256 * 1024 * 1024
# What of ``.git`` the tripwire reads: what git runs (hooks) and what tells
# git what to run or where to send (config, info/attributes), and HEAD.
# Not the index and not the objects: `git status` in another window, or an
# editor with a git panel, rewrites the index, and a tripwire that goes off
# by itself costs a run of the day and teaches a person to ignore it.
WATCHED_GIT = frozenset({"config", "head", "hooks", "info"})
# How long a group is given after "terminate" before "kill".
TERMINATE_GRACE_SECONDS = 1.0
# How often the caller's reasons to stop are asked while the child runs.
STOP_CHECK_SECONDS = 1.0
_POLL_SECONDS = 0.05
_REAP_SECONDS = 10.0
_READ_CHUNK_BYTES = 64 * 1024
# The Win32 process creation flag of that name.
_CREATE_NEW_PROCESS_GROUP = 0x00000200

# ---------------------------------------------------------------- the copy
# Never in the working directory, at any depth, in any case: the files
# Claude Code treats as instructions and configuration. They are written by
# whoever wrote the repository. ``.git`` is left out before these.
NEVER_COPIED = frozenset({"claude.md", "claude.local.md", "agents.md", ".claude", ".mcp.json"})
# The same files in a directory **above** the working directory: Claude
# Code looks for instructions upwards from where it runs. One of them
# there, and nothing is started. ``.claude`` is not in this set: the
# account's own one is in its home directory, which may be above.
NEVER_ABOVE = frozenset({"claude.md", "claude.local.md", "agents.md", ".mcp.json"})
# Files Windows runs, or loads into a program, when it is asked for a bare
# name, and it looks in the current directory before ``PATH``. The CLI's
# current directory is the root of the copy, so a ``git.exe`` or ``rg.cmd``
# there could be started in place of the real one by whatever the CLI
# starts. Never copied and never taken back, by extension, in any case, on
# every platform (ADR-0026, "Review fixes", M2):
# * binaries and shortcuts, at any depth: no coder writes one as text;
# * scripts too, at the root of the copy only. At any depth this would
#   take every JavaScript and PowerShell repository away from the coder,
#   and Windows does not search a subdirectory of the current one.
NEVER_ANYWHERE = frozenset({".exe", ".com", ".dll", ".msi", ".scr", ".lnk"})
NEVER_AT_ROOT = NEVER_ANYWHERE | {".bat", ".cmd", ".ps1", ".vbs", ".js"}
# The one directory of a run's own directory: the CLI's current directory.
COPY_NAME = "repo"

# ---------------------------------------------------------------- the environment
# What the child may be told about the machine. Names only: a value is
# copied when the name is set, and nothing that is not named here is passed.
# The CLI finds its own saved login through its home directory.
_POSIX_ENV = (
    "PATH",
    "HOME",
    "USER",
    "LANG",
    "LC_ALL",
    "TMPDIR",
    "XDG_CONFIG_HOME",
    "CLAUDE_CONFIG_DIR",
)
_WINDOWS_ENV = (
    "SystemRoot",
    "SystemDrive",
    "windir",
    "PATH",
    "PATHEXT",
    "ComSpec",
    "TEMP",
    "TMP",
    "USERPROFILE",
    "HOMEDRIVE",
    "HOMEPATH",
    "APPDATA",
    "LOCALAPPDATA",
    "USERNAME",
    "CLAUDE_CONFIG_DIR",
)
# Set for every run, whatever the caller's environment says. The CLI sends
# usage telemetry unless it is told not to, and a coder's run is no
# reason to send more than the model call itself. Checked on Claude Code
# 2.1.345 (2026-12-11): with this variable the init event says
# ``"analytics_disabled": true``, without it ``false``, and the init check
# reads that field (ADR-0026, "Review fixes", L7).
_ALWAYS_SET = (("DISABLE_TELEMETRY", "1"),)
# Never passed, whatever a list above says: the harness's own configuration,
# every credential of a model provider (with an API key in its environment
# the CLI may bill that key per token instead of using the subscription),
# and anything that is named like a credential.
_NEVER_PASSED = re.compile(
    r"^(VANTHOR_.*|ANTHROPIC_.*|AWS_.*|GH_.*|GITHUB_.*|CLAUDE_CODE_OAUTH_TOKEN"
    r"|.*(API_?KEY|TOKEN|SECRET|PASSWORD).*|.*_KEY)$",
    re.I,
)

# How a run ended, as one word for the audit record and the task's error
# code. ``completed`` is the only one after which anything is taken.
Ended = str
COMPLETED = "completed"


class CopyRefused(Exception):
    """The working directory could not be made as it must be. Nothing was
    started. ``word`` is one word for the audit record."""

    def __init__(self, word: str, message: str) -> None:
        super().__init__(message)
        self.word = word


@dataclass
class Copy:
    """The working directory of one run: where it is, the directory of the
    run that holds it and nothing else, and what was put there (each path
    with the SHA-256 of its bytes)."""

    root: Path
    holder: Path
    manifest: dict[str, str] = field(default_factory=dict)
    total_bytes: int = 0

    def remove(self) -> None:
        """Remove the directory this module made, and only that one."""
        shutil.rmtree(self.holder, ignore_errors=True)


@dataclass(frozen=True)
class Program:
    """The CLI's program as it was found when the stage was prepared: its
    real path (no link left in it), and what the file was then."""

    path: str
    identity: tuple[int, int, int, int]


@dataclass(frozen=True)
class Watched:
    """What :func:`watch` saw of a checkout: one text per name."""

    states: dict[str, str]


@dataclass(frozen=True)
class Outside:
    """What changed where the CLI must not write, as counts: names of the
    checkout's working tree, names of its ``.git``, and names beside the
    working directory in the run's own directory."""

    tree: int = 0
    git: int = 0
    beside: int = 0

    def __bool__(self) -> bool:
        return bool(self.tree or self.git or self.beside)


@dataclass(frozen=True)
class Candidate:
    """A file of the copy that is new or different after the run."""

    path: str
    data: bytes


@dataclass(frozen=True)
class Found:
    """What the copy holds after a run, compared with what was put there."""

    candidates: tuple[Candidate, ...]
    # A path (as far as it can be spelled) and why nothing of the run is
    # taken because of it: a word of ``ToolRefusal``.
    refused: tuple[tuple[str, str], ...]
    # Files that were copied and are gone. Not a change: Forge has no delete.
    deleted: int


@dataclass(frozen=True)
class Result:
    """How one process ended. Only ``ended == "completed"`` is a clean end."""

    ended: Ended
    # The harness's words for a person. Never the child's output.
    detail: str = ""
    version: str = ""
    model: str = ""
    turns: int = 0
    input_tokens: int = 0
    output_tokens: int = 0
    # What the CLI printed as its result. A model's text: untrusted.
    answer: str = ""


# ================================================================ the environment
def child_environment(environ: Mapping[str, str], *, windows: bool | None = None) -> dict[str, str]:
    """The whole environment of the CLI's process.

    ``environ`` is the environment to copy the allowlisted names from. The
    caller hands it in: this module does not read ``os.environ``. On Windows
    a variable's name is case-insensitive, so a name is looked up without
    regard to case and passed once.
    """
    on_windows = sys.platform == "win32" if windows is None else windows
    names = _WINDOWS_ENV if on_windows else _POSIX_ENV
    lookup: Mapping[str, str] = (
        {name.upper(): value for name, value in environ.items()} if on_windows else environ
    )
    passed: dict[str, str] = {}
    for name in names:
        if name in passed or _NEVER_PASSED.fullmatch(name):
            continue
        value = lookup.get(name.upper() if on_windows else name)
        if value:
            passed[name] = value
    passed.update(_ALWAYS_SET)
    return passed


# ================================================================ the program
def program_problem(
    program: str, *, apart_from: Sequence[Path] = (), windows: bool | None = None
) -> str | None:
    """Why ``program`` can't be the CLI this module starts, or None.

    It must be an absolute path to a file that exists, outside every
    directory of ``apart_from`` (the checkout, VANTHOR's data directory: a
    program a model could have written is not started). On Windows it must
    be an ``.exe``: a ``.cmd`` shim is run by ``cmd.exe``, which reads its
    arguments as a shell does. That is refused, not escaped.
    """
    on_windows = sys.platform == "win32" if windows is None else windows
    if not program or "\x00" in program:
        return "is not set"
    if not os.path.isabs(program):
        return "must be an absolute path"
    if on_windows and not program.lower().endswith(".exe"):
        return (
            "must be an .exe on Windows (a .cmd or .bat shim is run by cmd.exe, which reads "
            "its arguments as a shell does)"
        )
    try:
        real = os.path.realpath(program, strict=True)
    except (OSError, ValueError):
        return "does not exist"
    if not os.path.isfile(real):
        return "is not a file"
    if on_windows and not real.lower().endswith(".exe"):
        return "is a link to a file that is not an .exe"
    if not on_windows and not os.access(real, os.X_OK):
        return "is not a program this account may run"
    for directory in apart_from:
        try:
            outer = os.path.realpath(directory)
        except (OSError, ValueError):
            continue
        if is_within(PurePath(real), PurePath(outer)) or is_within(
            PurePath(os.path.abspath(program)), PurePath(outer)
        ):
            return "is inside a directory VANTHOR writes to or a model's files are in"
    return None


def _identity(path: str) -> tuple[int, int, int, int] | None:
    try:
        status = os.stat(path, follow_symlinks=False)
    except (OSError, ValueError):
        return None
    if not stat.S_ISREG(status.st_mode):
        return None
    return (status.st_dev, status.st_ino, status.st_size, status.st_mtime_ns)


def resolve_program(program: str) -> Program | None:
    """The real path of ``program``, resolved **once**, with what the file
    is now, or None when there is no such file. The process is started by
    this path and by no other spelling: a link that is turned to another
    file after :func:`program_problem` was asked is not followed again."""
    try:
        real = os.path.realpath(program, strict=True)
    except (OSError, ValueError):
        return None
    identity = _identity(real)
    return None if identity is None else Program(path=real, identity=identity)


def program_changed(found: Program) -> bool:
    """Whether the file at ``found.path`` is no longer the file that was
    resolved: a part of the path is a link now, or it is another file, or
    it was written to. Asked just before the process is started. It
    narrows the moment in which the program can be swapped. It does not
    close it: the operating system opens the path once more."""
    try:
        if os.path.realpath(found.path, strict=True) != found.path:
            return True
    except (OSError, ValueError):
        return True
    return _identity(found.path) != found.identity


def model_problem(model: str | None) -> str | None:
    """Why ``model`` can't stand on the command line, or None."""
    if not model:
        return "the agent names no model (`--model NAME`)"
    if MODEL_PATTERN.fullmatch(model) is None:
        return "the agent's model is not a plain name (letters, digits, `.`, `_`, `-`)"
    return None


def version_problem(version: str) -> str | None:
    """Why a CLI that says it is ``version`` is not started on, or None."""
    match = _VERSION.fullmatch(version.strip())
    low, high = TESTED_VERSIONS
    shown = ".".join(str(part) for part in low) + " to " + ".".join(str(part) for part in high)
    if match is None:
        return f"the CLI did not say which version it is (tested: {shown})"
    found = tuple(int(part) for part in match.groups())
    if not low <= found <= high:
        return (
            f"Claude Code {'.'.join(str(part) for part in found)} is outside the tested range "
            f"({shown}): repeat the check of ADR-0026, section 3, before it is used"
        )
    return None


# ================================================================ walking a tree
def _each(
    root: Path, enter: Callable[[str, str], bool], *, limit: int | None = None
) -> Iterator[tuple[str, str]]:
    """Every name below ``root`` that ``enter`` takes, as (path with ``/``,
    kind), never following a link. ``kind`` is ``file``, ``dir`` or
    ``other`` (a link, a junction, a FIFO, a device). ``enter`` is asked
    about every name that is met, and a directory it does not take is not
    gone into. Raises :class:`CopyRefused` past ``limit`` names
    (:data:`MAX_WALK_ENTRIES` where none is given)."""
    limit = MAX_WALK_ENTRIES if limit is None else limit
    seen = 0
    pending: list[str] = [""]
    while pending:
        relative = pending.pop()
        directory = root / relative if relative else root
        try:
            with os.scandir(directory) as entries:
                found = sorted(entries, key=lambda entry: entry.name)
        except OSError:
            continue
        for entry in found:
            seen += 1
            if seen > limit:
                raise CopyRefused(
                    "bound", f"the tree has more than {limit} names: it is not walked"
                )
            path = f"{relative}/{entry.name}" if relative else entry.name
            try:
                junction = getattr(entry, "is_junction", lambda: False)()
                if entry.is_symlink() or junction:
                    kind = "other"
                elif entry.is_dir(follow_symlinks=False):
                    kind = "dir"
                elif entry.is_file(follow_symlinks=False):
                    kind = "file"
                else:
                    kind = "other"
            except OSError:
                kind = "other"
            if not enter(path, kind):
                continue
            yield path, kind
            if kind == "dir":
                pending.append(path)


def _sha256(data: bytes) -> str:
    return hashlib.sha256(data).hexdigest()


# ================================================================ the copy
def runs_by_name(path: str) -> bool:
    """Whether the file ``path`` (relative, with ``/``) is one Windows
    could run or load by its bare name from where the CLI runs:
    :data:`NEVER_ANYWHERE` at any depth, :data:`NEVER_AT_ROOT` at the
    root. By the extension, in any case."""
    name = path.rsplit("/", 1)[-1].casefold().rstrip(" .")
    dot = name.rfind(".")
    extension = name[dot:] if dot >= 0 else ""
    return extension in (NEVER_ANYWHERE if "/" in path else NEVER_AT_ROOT)


def _private_directory(under: Path) -> Path:
    """``under``, made if it is not there, as a directory only this
    account can enter: its real path. Raises :class:`CopyRefused` when it
    is something else. On POSIX that is checked (the owner, and no bit for
    a group or for others). On Windows a directory takes the access list
    of the one it is made in, and this module reads no access list."""
    refused = CopyRefused(
        "invalid",
        f"{under} is not a directory that only this account can enter: no working "
        "directory of the Claude Code coder is made there. Remove it, and it is made again",
    )
    try:
        with contextlib.suppress(FileExistsError):
            os.mkdir(under, 0o700)
        status = os.lstat(under)
    except (OSError, ValueError):
        raise refused from None
    if not stat.S_ISDIR(status.st_mode):
        raise refused
    if hasattr(os, "geteuid") and (
        status.st_uid != os.geteuid() or stat.S_IMODE(status.st_mode) & 0o077
    ):
        raise refused
    return Path(os.path.realpath(under))


def _instructions_above(root: Path) -> str | None:
    """The first directory above ``root`` that holds one of
    :data:`NEVER_ABOVE`, as ``directory/name``, or None."""
    for directory in root.parents:
        try:
            with os.scandir(directory) as entries:
                names = sorted(entry.name for entry in entries)
        except OSError:
            continue
        for name in names:
            if name.casefold() in NEVER_ABOVE:
                return str(directory / name)
    return None


def make_copy(approval: Approval, *, under: Path, apart_from: Sequence[Path] = ()) -> Copy:
    """A fresh working directory holding a copy of every file of the
    approved checkout that the coder's ``repo_read`` may read.

    **Where.** ``under`` is a directory of this account's (the caller
    names one beside VANTHOR's data directory). It is made with mode 0700
    if it is missing and refused if it is anyone else's or open to anyone
    else. Each run gets a fresh directory in it, and the working directory
    is the one directory in that. So no other account can put a file
    above the CLI's working directory, which the machine's temporary
    directory can't promise, and a file the CLI writes beside its working
    directory is in a place where nothing else is (:func:`changed_outside`).
    Nothing is started when a directory above holds one of
    :data:`NEVER_ABOVE`.

    **What.** Read through :mod:`vanthor.forge.files` (no link followed,
    regular files with one name only) and asked of
    :func:`~vanthor.memory.forge.read_refusal` first. Left out, always:
    ``.git`` at any depth, the unreadable list, whatever is not a plain
    file or directory, a name a path may not be spelled with, a file over
    the size a tool reads, :data:`NEVER_COPIED` at any depth, and what
    :func:`runs_by_name`. Raises :class:`CopyRefused` when the copy would
    be larger than its bounds, or when the directory can't be made as
    said, outside ``apart_from``. Nothing of the run is left behind then.
    """
    checkout = Path(approval.checkout)
    apart = CopyRefused(
        "invalid",
        f"{under} is inside the checkout or VANTHOR's data directory, or holds one of "
        "them: no working directory is made there",
    )

    def not_apart(directory: Path) -> bool:
        inner = PurePath(os.path.realpath(directory))
        for other in (checkout, *apart_from):
            outer = PurePath(os.path.realpath(other))
            if is_within(inner, outer) or is_within(outer, inner):
                return True
        return False

    # Asked before anything is made, so that nothing is made in a checkout,
    # and again of the directory that was made.
    if not_apart(under):
        raise apart
    base = _private_directory(under)
    try:
        holder = Path(os.path.realpath(tempfile.mkdtemp(prefix="run-", dir=base)))
    except (OSError, ValueError):
        raise CopyRefused(
            "write_failed", "the working directory of the run could not be made"
        ) from None
    root = holder / COPY_NAME
    copy = Copy(root=root, holder=holder)
    try:
        try:
            os.mkdir(root, 0o700)
        except OSError:
            raise CopyRefused(
                "write_failed", "the working directory of the run could not be made"
            ) from None
        if not_apart(root):
            raise apart
        above = _instructions_above(root)
        if above is not None:
            raise CopyRefused(
                "invalid",
                f"{above} is above the working directory of the run, and Claude Code reads "
                "such a file as instructions wherever it is started below it: move it, or "
                "move VANTHOR's data directory",
            )

        def enter(path: str, kind: str) -> bool:
            name = path.rsplit("/", 1)[-1].casefold()
            if name == ".git" or name in NEVER_COPIED or kind == "other":
                return False
            if kind == "file" and runs_by_name(path):
                return False
            if why_not_path(path) is not None or read_refusal(approval, path) is not None:
                return False
            if kind == "dir":
                below = read_refusal(approval, f"{path}/x")
                return below is None or below[0] != "unreadable"
            return True

        for path, kind in _each(checkout, enter):
            target = root.joinpath(*path.split("/"))
            if kind == "dir":
                continue
            try:
                data = files.read_file(checkout, path)
            except FileRefused:
                continue
            if data is None:
                continue
            if len(copy.manifest) >= MAX_COPY_FILES:
                raise CopyRefused(
                    "bound",
                    f"the checkout has more than {MAX_COPY_FILES} files a coder may read: "
                    "the Claude Code coder is not started on it",
                )
            copy.total_bytes += len(data)
            if copy.total_bytes > MAX_COPY_BYTES:
                raise CopyRefused(
                    "bound",
                    f"the files of the checkout a coder may read are more than "
                    f"{MAX_COPY_BYTES} bytes: the Claude Code coder is not started on it",
                )
            try:
                target.parent.mkdir(parents=True, exist_ok=True)
                descriptor = os.open(
                    target,
                    os.O_WRONLY | os.O_CREAT | os.O_EXCL | getattr(os, "O_BINARY", 0),
                    0o644,
                )
                with os.fdopen(descriptor, "wb") as stream:
                    stream.write(data)
            except OSError:
                raise CopyRefused(
                    "write_failed", "the working directory of the run could not be written"
                ) from None
            copy.manifest[path] = _sha256(data)
    except BaseException:
        copy.remove()
        raise
    return copy


def compare(copy: Copy) -> Found:
    """What is in the copy now, against what :func:`make_copy` put there.

    A file that is new or holds other bytes is a candidate. Anything that
    is not a plain file or directory (a link the child made), a ``.git``
    part, one of :data:`NEVER_COPIED`, a file that :func:`runs_by_name`,
    a name a path is not spelled with
    and a file that can't be read as a tool reads one are each a refusal:
    the caller then takes nothing. Every file is read through
    :mod:`vanthor.forge.files`, so no link is followed on the way.
    """
    candidates: list[Candidate] = []
    refused: list[tuple[str, str]] = []
    seen: set[str] = set()

    def enter(path: str, kind: str) -> bool:
        name = path.rsplit("/", 1)[-1].casefold()
        if name == ".git":
            refused.append((path, "git"))
        elif kind == "other":
            refused.append((path, "link"))
        elif why_not_path(path) is not None:
            refused.append((path, "path"))
        elif name in NEVER_COPIED or (kind == "file" and runs_by_name(path)):
            # Never copied, so it is new: the CLI made it.
            refused.append((path, "protected"))
        else:
            return True
        return False

    try:
        for path, kind in _each(copy.root, enter):
            if kind == "dir":
                continue
            seen.add(path)
            try:
                data = files.read_file(copy.root, path, limit=MAX_FILE_BYTES)
            except FileRefused as exc:
                refused.append((path, exc.reason or "invalid"))
                continue
            if data is None:
                seen.discard(path)
                continue
            if copy.manifest.get(path) != _sha256(data):
                candidates.append(Candidate(path=path, data=data))
    except CopyRefused as exc:
        refused.append(("", exc.word))
    deleted = sum(1 for path in copy.manifest if path not in seen)
    # In the order of the paths, whatever order the tree was walked in.
    candidates.sort(key=lambda candidate: candidate.path)
    return Found(candidates=tuple(candidates), refused=tuple(refused), deleted=deleted)


# ================================================================ the tripwire
def _file_state(path: Path, budget: list[int]) -> str:
    """What a regular file is, as one text: the SHA-256 of its bytes while
    ``budget`` (bytes still hashed) lasts, its size and time of change
    after that. No link is followed. A file that can't be read is the
    same text both times it is asked about."""
    try:
        status = os.lstat(path)
        if status.st_size > budget[0]:
            return f"file~{status.st_size}:{status.st_mtime_ns}"
        descriptor = os.open(
            path,
            os.O_RDONLY
            | getattr(os, "O_NOFOLLOW", 0)
            | getattr(os, "O_NONBLOCK", 0)
            | getattr(os, "O_BINARY", 0),
        )
        try:
            if not stat.S_ISREG(os.fstat(descriptor).st_mode):
                return "other"
            digest = hashlib.sha256()
            while True:
                chunk = os.read(descriptor, _READ_CHUNK_BYTES)
                if not chunk:
                    break
                budget[0] -= len(chunk)
                digest.update(chunk)
        finally:
            os.close(descriptor)
        return f"file:{digest.hexdigest()}"
    except (OSError, ValueError):
        return "file?"


def _link_state(path: Path) -> str:
    try:
        return f"other:{os.readlink(path)}"
    except (OSError, ValueError):
        return "other"


def watch(checkout: Path) -> Watched:
    """What the real checkout holds now, name by name, so that a second
    look can tell whether anything changed there (ADR-0026, "Review
    fixes", M1).

    **The working tree**: every name outside ``.git``, also the ones no
    coder may read and the ones git ignores, each as what it is (a
    directory, a link with where it points, a file with the hash of its
    bytes). **Of ``.git``**: :data:`WATCHED_GIT`, with everything below
    ``hooks`` and ``info`` (or the file itself, where ``.git`` is a file
    that points elsewhere). No link is followed. Raises
    :class:`CopyRefused` for a tree of more than
    :data:`MAX_WATCH_ENTRIES` names.
    """
    states: dict[str, str] = {}
    budget = [MAX_WATCH_HASH_BYTES]
    seen = [0]

    def look(root: Path, prefix: str, enter: Callable[[str, str], bool]) -> None:
        for path, kind in _each(root, enter, limit=MAX_WATCH_ENTRIES):
            seen[0] += 1
            if seen[0] > MAX_WATCH_ENTRIES:
                raise CopyRefused(
                    "bound", f"the tree has more than {MAX_WATCH_ENTRIES} names: it is not walked"
                )
            target = root.joinpath(*path.split("/"))
            if kind == "dir":
                states[prefix + path] = "dir"
            elif kind == "file":
                states[prefix + path] = _file_state(target, budget)
            else:
                states[prefix + path] = _link_state(target)

    def outside_git(path: str, _kind: str) -> bool:
        return path.casefold() != ".git"

    def of_git(path: str, _kind: str) -> bool:
        return path.split("/", 1)[0].casefold() in WATCHED_GIT

    try:
        look(checkout, "", outside_git)
        git = checkout / ".git"
        status = os.lstat(git)
        if stat.S_ISDIR(status.st_mode):
            look(git, ".git/", of_git)
        elif stat.S_ISREG(status.st_mode):
            states[".git"] = _file_state(git, budget)
        else:
            states[".git"] = _link_state(git)
    except FileNotFoundError:
        states[".git"] = "absent"
    except OSError:
        states[".git"] = "file?"
    return Watched(states=states)


def changed_outside(copy: Copy, checkout: Path, before: Watched) -> Outside:
    """What changed, since ``before`` was taken, where the CLI must not
    write: in the real checkout, in the watched parts of its ``.git``, and
    beside the working directory (a ``../name`` from there). Asked after
    the process has ended and **before VANTHOR writes anything itself**.
    Anything at all, and the caller takes nothing of the run.

    What it can't see: a file that was only read, and a write anywhere
    else on the machine. A tripwire where a break-out would do the most
    lasting harm, not a confinement."""
    try:
        after = watch(checkout).states
    except CopyRefused:
        # The tree grew past what is walked while the CLI ran.
        return Outside(tree=1)
    differing = [
        name
        for name in before.states.keys() | after.keys()
        if before.states.get(name) != after.get(name)
    ]
    git = sum(1 for name in differing if name.casefold().split("/", 1)[0] == ".git")
    try:
        with os.scandir(copy.holder) as entries:
            beside = sum(1 for entry in entries if entry.name != COPY_NAME)
    except OSError:
        beside = 1
    return Outside(tree=len(differing) - git, git=git, beside=beside)


# ================================================================ the job object
class _JobLimits(ctypes.Structure):
    """``JOBOBJECT_EXTENDED_LIMIT_INFORMATION``, as the Win32 headers lay it
    out. Only ``LimitFlags`` is set."""

    _fields_ = (
        ("PerProcessUserTimeLimit", ctypes.c_int64),
        ("PerJobUserTimeLimit", ctypes.c_int64),
        ("LimitFlags", ctypes.c_uint32),
        ("MinimumWorkingSetSize", ctypes.c_size_t),
        ("MaximumWorkingSetSize", ctypes.c_size_t),
        ("ActiveProcessLimit", ctypes.c_uint32),
        ("Affinity", ctypes.c_size_t),
        ("PriorityClass", ctypes.c_uint32),
        ("SchedulingClass", ctypes.c_uint32),
        ("IoInfo", ctypes.c_uint64 * 6),
        ("ProcessMemoryLimit", ctypes.c_size_t),
        ("JobMemoryLimit", ctypes.c_size_t),
        ("PeakProcessMemoryUsed", ctypes.c_size_t),
        ("PeakJobMemoryUsed", ctypes.c_size_t),
    )


_JOB_KILL_ON_CLOSE = 0x00002000
# The exit code a member of the job gets when the run is ended.
_JOB_ENDED_CODE = 1
_JOB_EXTENDED_LIMITS = 9


def _needs_job() -> bool:
    """Whether a process is started only inside a job object: on Windows,
    where there is no process group to end."""
    return sys.platform == "win32"


def _kernel32() -> Any:  # pragma: no cover - Windows only
    if sys.platform != "win32":
        raise OSError("there is no kernel32 here")
    kernel32 = ctypes.WinDLL("kernel32", use_last_error=True)
    kernel32.CreateJobObjectW.restype = ctypes.c_void_p
    kernel32.CreateJobObjectW.argtypes = (ctypes.c_void_p, ctypes.c_wchar_p)
    kernel32.SetInformationJobObject.argtypes = (
        ctypes.c_void_p,
        ctypes.c_int,
        ctypes.c_void_p,
        ctypes.c_uint32,
    )
    kernel32.AssignProcessToJobObject.argtypes = (ctypes.c_void_p, ctypes.c_void_p)
    kernel32.TerminateJobObject.argtypes = (ctypes.c_void_p, ctypes.c_uint32)
    kernel32.CloseHandle.argtypes = (ctypes.c_void_p,)
    return kernel32


def _create_job() -> Any | None:  # pragma: no cover - Windows only
    """A job object that ends its members when it is closed, with nobody
    in it yet, or None when Windows refused one (ADR-0026, decision 12).
    Made **before** the process: without a job nothing is started
    ("Review fixes", M3)."""
    if sys.platform != "win32":
        return None
    try:
        kernel32 = _kernel32()
        job = kernel32.CreateJobObjectW(None, None)
        if not job:
            return None
        limits = _JobLimits()
        limits.LimitFlags = _JOB_KILL_ON_CLOSE
        if not kernel32.SetInformationJobObject(
            job, _JOB_EXTENDED_LIMITS, ctypes.byref(limits), ctypes.sizeof(limits)
        ):
            kernel32.CloseHandle(job)
            return None
        return job
    except (OSError, AttributeError, ValueError):
        return None


def _assign_job(job: Any, handle: int) -> bool:  # pragma: no cover - Windows only
    """Put the process behind ``handle`` into ``job``, and say whether
    Windows did. Whatever the process starts from then on is a member
    too. A child it started in the instant before it was assigned is not:
    the CLI has no tool that starts one."""
    if sys.platform != "win32":
        return False
    try:
        return bool(_kernel32().AssignProcessToJobObject(job, handle))
    except (OSError, AttributeError, ValueError):
        return False


def _close_job(job: Any) -> None:  # pragma: no cover - Windows only
    """End every process in the job, then close it.

    ``TerminateJobObject`` ends the members at once with exit code 1, so an
    ended run never looks like a clean exit (Windows CI, 2026-12-11: closing
    alone ended them with code 0). Closing the handle is the second line:
    the job was made to end its members when closed.
    """
    if sys.platform != "win32":
        return
    with contextlib.suppress(OSError, AttributeError, ValueError):
        kernel32 = _kernel32()
        try:
            kernel32.TerminateJobObject(job, _JOB_ENDED_CODE)
        finally:
            kernel32.CloseHandle(job)


# ================================================================ one process
@dataclass(eq=False)
class _Reading:
    """What the two reader threads found, and the first reason to end the
    process. Written by the threads, read by :func:`run` after they ended
    or under ``lock``."""

    # The working directory the process was started in.
    root: str = ""
    lock: threading.Lock = field(default_factory=threading.Lock)
    stop: threading.Event = field(default_factory=threading.Event)
    ended: Ended = ""
    detail: str = ""
    initialised: bool = False
    version: str = ""
    model: str = ""
    result: dict[str, Any] | None = None
    stdout_bytes: int = 0

    def end(self, word: Ended, detail: str) -> None:
        with self.lock:
            if not self.ended:
                self.ended, self.detail = word, detail
        self.stop.set()


def _same_directory(said: object, root: str) -> bool:
    if not isinstance(said, str) or not said or "\x00" in said:
        return False
    try:
        return os.path.normcase(os.path.realpath(said)) == os.path.normcase(root)
    except (OSError, ValueError):
        return False


def _init_problem(event: dict[str, Any], root: str) -> tuple[Ended, str] | None:
    """Why a process whose ``system/init`` event is ``event`` is ended at
    once, or None: it has exactly the five tools, no MCP server, the
    permission mode that was asked for and no API key, it works in
    ``root`` and in no other directory, it loaded no skill, no command and
    no plugin that is not built into the CLI, its telemetry is off, and it
    is a version the check was repeated against.

    The fields are the ones Claude Code 2.1.345 printed on 2026-12-11 for
    the bridge's command line (ADR-0026, "Review fixes", L1): ``cwd``,
    ``original_cwd``, ``additional_directories``, ``skills``,
    ``slash_commands``, ``plugins`` (each with ``name``, ``path`` and
    ``source``) and ``analytics_disabled``."""
    tools = event.get("tools")
    if (
        not isinstance(tools, list)
        or not all(isinstance(tool, str) for tool in tools)
        or sorted(tools) != sorted(TOOLS)
    ):
        return "unexpected", "the CLI's process does not have exactly the five file tools"
    if event.get("mcp_servers") != []:
        return "unexpected", "the CLI's process has an MCP server"
    if event.get("permissionMode") != PERMISSION_MODE:
        return "unexpected", "the CLI's process is not in the permission mode that was asked for"
    if event.get("apiKeySource") != "none":
        return (
            "unexpected",
            "the CLI's process would use an API key, which is billed per token: only its "
            "own saved login is used",
        )
    if not _same_directory(event.get("cwd"), root) or (
        "original_cwd" in event and not _same_directory(event["original_cwd"], root)
    ):
        return "unexpected", "the CLI's process does not work in the copy it was started in"
    if event.get("additional_directories") not in (None, []):
        return "unexpected", "the CLI's process may work in a second directory"
    if event.get("skills") != [] or event.get("slash_commands") != []:
        return "unexpected", "the CLI's process loaded a skill or a command"
    plugins = event.get("plugins")
    if not isinstance(plugins, list) or not all(
        isinstance(plugin, dict)
        and plugin.get("path") == "builtin"
        and ("source" not in plugin or str(plugin["source"]).endswith("@builtin"))
        for plugin in plugins
    ):
        return "unexpected", "the CLI's process loaded a plugin that is not built into it"
    if event.get("analytics_disabled", True) is not True:
        return "unexpected", "the CLI's process has its telemetry on"
    version = event.get("claude_code_version")
    problem = version_problem(version if isinstance(version, str) else "")
    if problem is not None:
        return "version", problem
    return None


def _take(reading: _Reading, line: bytes) -> None:
    """One line of the child's stdout: one JSON object, or the run ends."""
    if not line.strip():
        return
    try:
        event = json.loads(line.decode("utf-8"))
    except (UnicodeDecodeError, ValueError, RecursionError):
        reading.end("unexpected", "the CLI printed a line that is not a JSON event")
        return
    if not isinstance(event, dict) or not isinstance(event.get("type"), str):
        reading.end("unexpected", "the CLI printed a line that is not a JSON event")
        return
    kind, subtype = event["type"], event.get("subtype")
    if kind == "system" and subtype == "init":
        if reading.initialised:
            reading.end("unexpected", "the CLI started a second session")
            return
        problem = _init_problem(event, reading.root)
        if problem is not None:
            reading.end(*problem)
            return
        version, model = event.get("claude_code_version"), event.get("model")
        with reading.lock:
            reading.initialised = True
            reading.version = version if isinstance(version, str) else ""
            reading.model = model if isinstance(model, str) else ""
        return
    if kind == "system":
        # Housekeeping of the CLI (it prints one before the init event).
        return
    if not reading.initialised:
        # Nothing of a model is trusted, or waited for, before the process
        # has said what it is.
        reading.end("unexpected", "the CLI printed an event before it said what it has")
        return
    if kind == "result":
        with reading.lock:
            reading.result = event


def _pump_stdout(stream: IO[bytes], reading: _Reading) -> None:
    pending = b""
    try:
        while True:
            chunk = stream.read1(_READ_CHUNK_BYTES)  # type: ignore[attr-defined]
            if not chunk:
                break
            reading.stdout_bytes += len(chunk)
            if reading.stdout_bytes > MAX_STDOUT_BYTES:
                reading.end(
                    "too_much_output",
                    f"the CLI printed more than {MAX_STDOUT_BYTES} bytes: it was ended",
                )
                pending = b""
                continue
            if reading.ended:
                continue
            pending += chunk
            *lines, pending = pending.split(b"\n")
            for line in lines:
                _take(reading, line)
            if len(pending) > MAX_LINE_BYTES:
                reading.end(
                    "too_much_output",
                    f"the CLI printed one line of more than {MAX_LINE_BYTES} bytes: it was ended",
                )
                pending = b""
    except (OSError, ValueError):
        pass
    if pending and not reading.ended:
        _take(reading, pending)


def _pump_stderr(stream: IO[bytes]) -> None:
    """Drained and dropped: a noisy child can't block itself, and nothing
    it wrote there is kept, shown or stored."""
    kept = 0
    try:
        while True:
            chunk = stream.read1(_READ_CHUNK_BYTES)  # type: ignore[attr-defined]
            if not chunk:
                break
            kept = min(MAX_STDERR_BYTES, kept + len(chunk))
    except (OSError, ValueError):
        pass


def _feed(stream: IO[bytes], prompt: bytes) -> None:
    with contextlib.suppress(OSError, ValueError):
        stream.write(prompt)
    with contextlib.suppress(OSError, ValueError):
        stream.close()


def _exited(proc: subprocess.Popen[bytes]) -> bool:
    """Whether the child has ended, asked without collecting it where the
    platform can (see ``plugins/host_process.py``: a collected child's ID,
    which is its group's, may be given to a stranger)."""
    if proc.returncode is not None:
        return True
    if hasattr(os, "waitid"):
        try:
            state = os.waitid(os.P_PID, proc.pid, os.WEXITED | os.WNOHANG | os.WNOWAIT)
        except ChildProcessError:  # pragma: no cover - collected behind this module's back
            return True
        return state is not None
    return proc.poll() is not None  # pragma: no cover - no waitid on this platform


def _end_tree(proc: subprocess.Popen[bytes], job: Any | None, *, polite: bool) -> None:
    """End the child and everything it started, and collect it.

    POSIX: the child leads its own process group, which is told to
    terminate (``polite``), given a moment, and killed, before the child is
    collected. Windows: closing the job object ends every member, and
    there is always one there (:func:`run` starts nothing without it).
    """
    if hasattr(os, "killpg") and job is None:
        if polite and not _exited(proc):
            with contextlib.suppress(ProcessLookupError, PermissionError):
                os.killpg(proc.pid, signal.SIGTERM)
            deadline = time.monotonic() + TERMINATE_GRACE_SECONDS
            while time.monotonic() < deadline and not _exited(proc):
                time.sleep(_POLL_SECONDS)
        with contextlib.suppress(ProcessLookupError, PermissionError):
            os.killpg(proc.pid, signal.SIGKILL)
    else:
        if job is not None:
            _close_job(job)
        with contextlib.suppress(OSError):
            proc.kill()
    with contextlib.suppress(subprocess.TimeoutExpired, OSError):
        proc.wait(timeout=_REAP_SECONDS)


def _close_pipes(proc: subprocess.Popen[bytes], threads: Sequence[threading.Thread]) -> None:
    """After the tree was ended: a reader is done once its pipe has ended.
    If something outside the ended group still holds the other end, the
    thread is left to it (it is a daemon) instead of closing a pipe under
    it."""
    for thread, stream in zip(threads, (proc.stdin, proc.stdout, proc.stderr), strict=True):
        thread.join(timeout=2.0)
        if stream is not None and not thread.is_alive():
            with contextlib.suppress(OSError, ValueError):
                stream.close()


def _count(value: object) -> int:
    """A count the CLI printed, as a number from 0 to :data:`MAX_COUNT`."""
    if not isinstance(value, int) or isinstance(value, bool) or value < 0:
        return 0
    return min(value, MAX_COUNT)


def _no_job(detail: str) -> Result:
    return Result(ended="no_job", detail=detail)


def confinement_problem() -> str | None:
    """ADR-0030. No supported platform has a verified confinement backend.

    A job object, filtered environment and separate copy cannot restrict
    access to the account's other files. There is no operator override.
    """
    return "Claude Code is disabled pending verified OS confinement"


def run(
    program: str,
    model: str,
    prompt: str,
    copy: Copy,
    environ: Mapping[str, str],
    *,
    found: Program | None = None,
    should_stop: Callable[[], str | None] = lambda: None,
    deadline_seconds: float | None = None,
) -> Result:
    """Run the CLI once, headless, in ``copy``, and say how it ended.

    ``program`` is the path that is started, as it is. ``found`` is what
    :func:`resolve_program` said of it when the stage was prepared: with
    it, nothing is started when the file is no longer that file. On
    Windows nothing is started without a job object, and a process that
    can't be put into it is ended at once (``no_job``).

    ``prompt`` is written to the child's stdin. ``should_stop`` is asked
    about once a second while the child runs: any answer ends the process
    (the stop file, a cancel, a withdrawn mark of the repository, a lost lease).
    Nothing is raised for a run that failed: the :class:`Result` says so,
    and only ``completed`` means exit code 0 after a result event that is
    no error. The child, and whatever it started, has ended when this
    returns.
    """
    if model_problem(model) is not None:
        return Result(ended="not_started", detail="the model's name is not a plain name")
    problem = confinement_problem()
    if problem is not None:
        return Result(ended="not_started", detail=problem)
    if found is not None and (found.path != program or program_changed(found)):
        return Result(
            ended="program_changed",
            detail="the Claude Code CLI's program is not the file it was when the stage was "
            "prepared: it was not started",
        )
    job = _create_job() if _needs_job() else None
    if _needs_job() and job is None:
        return _no_job(
            "Windows gave no job object, and without one what the CLI starts could not be "
            "ended: it was not started"
        )
    try:
        proc = subprocess.Popen(  # noqa: S603 - argv of constants and a checked name, no shell (ADR-0026)
            [program, *FLAGS, "--model", model],
            stdin=subprocess.PIPE,
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
            cwd=copy.root,
            env=child_environment(environ),
            close_fds=True,
            # Its own session and process group (POSIX), so that the whole
            # group can be ended and a Ctrl-C at the terminal is VANTHOR's.
            start_new_session=sys.platform != "win32",
            creationflags=_CREATE_NEW_PROCESS_GROUP if sys.platform == "win32" else 0,
        )
    except (OSError, ValueError) as exc:
        if job is not None:
            _close_job(job)
        return Result(
            ended="not_started",
            detail=f"the Claude Code CLI could not be started ({type(exc).__name__})",
        )
    if job is not None and not _assign_job(job, int(getattr(proc, "_handle", 0))):
        # Fail closed: a process outside the job could leave something
        # running. It has read nothing yet (its stdin was not written).
        _end_tree(proc, job, polite=False)
        for stream in (proc.stdin, proc.stdout, proc.stderr):
            if stream is not None:
                with contextlib.suppress(OSError, ValueError):
                    stream.close()
        return _no_job(
            "the CLI's process could not be put into its job object: it was ended at once, "
            "before it was given anything"
        )
    reading = _Reading(root=str(copy.root))
    limit = DEADLINE_SECONDS if deadline_seconds is None else deadline_seconds
    threads: list[threading.Thread] = []
    for target, arguments in (
        (_feed, (proc.stdin, prompt.encode("utf-8"))),
        (_pump_stdout, (proc.stdout, reading)),
        (_pump_stderr, (proc.stderr,)),
    ):
        thread = threading.Thread(target=target, args=arguments, daemon=True)
        thread.start()
        threads.append(thread)
    started = time.monotonic()
    asked = started
    try:
        while not _exited(proc):
            if reading.stop.wait(_POLL_SECONDS):
                break
            now = time.monotonic()
            if now - started > limit:
                reading.end("timeout", f"the CLI ran longer than {limit:g} seconds: it was ended")
                break
            if now - asked >= STOP_CHECK_SECONDS:
                asked = now
                why = should_stop()
                if why is not None:
                    reading.end("stopped", why)
                    break
    except BaseException:
        reading.end("stopped", "the worker was interrupted")
        _end_tree(proc, job, polite=False)
        _close_pipes(proc, threads)
        raise
    # Always: the group is ended also after a clean exit, so that nothing
    # the CLI started outlives the run.
    _end_tree(proc, job, polite=bool(reading.ended))
    _close_pipes(proc, threads)
    with reading.lock:
        ended, detail, result = reading.ended, reading.detail, reading.result
        version, model_said = reading.version, reading.model
    usage = result.get("usage") if isinstance(result, dict) else None
    usage = usage if isinstance(usage, dict) else {}
    answer = result.get("result") if isinstance(result, dict) else None
    known = Result(
        ended="",
        version=version,
        model=model_said,
        turns=_count(result.get("num_turns")) if isinstance(result, dict) else 0,
        input_tokens=_count(
            _count(usage.get("input_tokens"))
            + _count(usage.get("cache_creation_input_tokens"))
            + _count(usage.get("cache_read_input_tokens"))
        ),
        output_tokens=_count(usage.get("output_tokens")),
    )
    if ended:
        return replace(known, ended=ended, detail=detail)
    if not reading.initialised:
        return replace(known, ended="unexpected", detail="the CLI ended before it said what it has")
    if result is None:
        return replace(known, ended="no_result", detail="the CLI ended without a result")
    if result.get("api_error") == "no_credential":
        return replace(
            known,
            ended="not_signed_in",
            detail="the Claude Code CLI is not signed in for this account: run `claude` once "
            "in your own terminal and sign in",
        )
    if result.get("is_error") is not False or result.get("subtype") != "success":
        return replace(known, ended="error_result", detail="the CLI's result is an error")
    if proc.returncode != 0:
        return replace(known, ended="exit", detail="the CLI ended with an error code")
    return replace(known, ended=COMPLETED, answer=answer if isinstance(answer, str) else "")
