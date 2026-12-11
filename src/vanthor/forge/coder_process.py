"""The Claude Code coder bridge: one process of the Claude Code CLI as the
coder of one stage of Forge (ADR-0026).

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
* **A working directory of its own** (:func:`make_copy`): a fresh temporary
  directory holding a copy of what the coder's ``repo_read`` could read,
  without ``.git`` and without the files Claude Code treats as
  instructions. Never the checkout.
* **Bounded.** One deadline for the whole process, a cap on what is read
  from stdout and on what is kept of stderr, and the child and whatever it
  started can always be ended (a process group on POSIX, a job object on
  Windows).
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
promise and not VANTHOR's. See ADR-0026, "What could go wrong", and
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
MAX_STDOUT_BYTES = 4 * 1024 * 1024
MAX_STDERR_BYTES = 64 * 1024
# How much of the checkout is copied, or the stage is refused before
# anything starts.
MAX_COPY_FILES = 2_000
MAX_COPY_BYTES = 20_000_000
# How many names of a tree are looked at, in the checkout or in the copy.
MAX_WALK_ENTRIES = 50_000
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
    """The working directory of one run: where it is, and what was put
    there (each path with the SHA-256 of its bytes)."""

    root: Path
    manifest: dict[str, str] = field(default_factory=dict)
    total_bytes: int = 0

    def remove(self) -> None:
        """Remove the directory this module made, and only that one."""
        shutil.rmtree(self.root, ignore_errors=True)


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
def _each(root: Path, enter: Callable[[str, str], bool]) -> Iterator[tuple[str, str]]:
    """Every name below ``root`` that ``enter`` takes, as (path with ``/``,
    kind), never following a link. ``kind`` is ``file``, ``dir`` or
    ``other`` (a link, a junction, a FIFO, a device). ``enter`` is asked
    about every name that is met, and a directory it does not take is not
    gone into. Raises :class:`CopyRefused` past :data:`MAX_WALK_ENTRIES`."""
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
            if seen > MAX_WALK_ENTRIES:
                raise CopyRefused(
                    "bound", f"the tree has more than {MAX_WALK_ENTRIES} names: it is not walked"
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
def make_copy(approval: Approval, *, apart_from: Sequence[Path] = ()) -> Copy:
    """A fresh working directory holding a copy of every file of the
    approved checkout that the coder's ``repo_read`` may read.

    Read through :mod:`vanthor.forge.files` (no link followed, regular
    files with one name only) and asked of
    :func:`~vanthor.memory.forge.read_refusal` first. Left out, always:
    ``.git`` at any depth, the unreadable list, whatever is not a plain
    file or directory, a name a path may not be spelled with, a file over
    the size a tool reads, and :data:`NEVER_COPIED` at any depth. Raises
    :class:`CopyRefused` when the copy would be larger than its bounds, or
    when the directory can't be made outside ``apart_from``. Nothing is
    left behind then.
    """
    checkout = Path(approval.checkout)
    root = Path(os.path.realpath(tempfile.mkdtemp(prefix="vanthor-coder-")))
    copy = Copy(root=root)
    try:
        for directory in (checkout, *apart_from):
            outer = PurePath(os.path.realpath(directory))
            if is_within(PurePath(root), outer) or is_within(outer, PurePath(root)):
                raise CopyRefused(
                    "invalid",
                    "the temporary directory of this machine is inside the checkout or "
                    "VANTHOR's data directory: no working directory is made there",
                )

        def enter(path: str, kind: str) -> bool:
            name = path.rsplit("/", 1)[-1].casefold()
            if name == ".git" or name in NEVER_COPIED or kind == "other":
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
    part, one of :data:`NEVER_COPIED`, a name a path is not spelled with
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
        elif name in NEVER_COPIED:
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
_JOB_EXTENDED_LIMITS = 9


def _new_job(handle: int) -> Any | None:  # pragma: no cover - Windows only
    """A job object that ends its members when it is closed, with the
    process behind ``handle`` in it, or None when Windows refused one
    (ADR-0026, decision 12). Whatever the process starts from then on is a
    member too. A child it started in the instant before it was assigned
    is not: the CLI has no tool that starts one."""
    if sys.platform != "win32":
        return None
    try:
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
        kernel32.CloseHandle.argtypes = (ctypes.c_void_p,)
        job = kernel32.CreateJobObjectW(None, None)
        if not job:
            return None
        limits = _JobLimits()
        limits.LimitFlags = _JOB_KILL_ON_CLOSE
        if not kernel32.SetInformationJobObject(
            job, _JOB_EXTENDED_LIMITS, ctypes.byref(limits), ctypes.sizeof(limits)
        ) or not kernel32.AssignProcessToJobObject(job, handle):
            kernel32.CloseHandle(job)
            return None
        return job
    except (OSError, AttributeError, ValueError):
        return None


def _close_job(job: Any) -> None:  # pragma: no cover - Windows only
    """Close the job object: Windows then ends every process in it."""
    if sys.platform != "win32":
        return
    with contextlib.suppress(OSError, AttributeError, ValueError):
        kernel32 = ctypes.WinDLL("kernel32", use_last_error=True)
        kernel32.CloseHandle.argtypes = (ctypes.c_void_p,)
        kernel32.CloseHandle(job)


# ================================================================ one process
@dataclass(eq=False)
class _Reading:
    """What the two reader threads found, and the first reason to end the
    process. Written by the threads, read by :func:`run` after they ended
    or under ``lock``."""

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


def _init_problem(event: dict[str, Any]) -> tuple[Ended, str] | None:
    """Why a process whose ``system/init`` event is ``event`` is ended at
    once, or None: it has exactly the five tools, no MCP server, the
    permission mode that was asked for and no API key, and it is a version
    the check was repeated against."""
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
        problem = _init_problem(event)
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
    collected. Windows: closing the job object ends every member. Without
    a job object (Windows refused one) only the CLI's own process is ended.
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
    return value if isinstance(value, int) and not isinstance(value, bool) and value >= 0 else 0


def run(
    program: str,
    model: str,
    prompt: str,
    copy: Copy,
    environ: Mapping[str, str],
    *,
    should_stop: Callable[[], str | None] = lambda: None,
    deadline_seconds: float | None = None,
) -> Result:
    """Run the CLI once, headless, in ``copy``, and say how it ended.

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
        return Result(
            ended="not_started",
            detail=f"the Claude Code CLI could not be started ({type(exc).__name__})",
        )
    job = _new_job(int(getattr(proc, "_handle", 0))) if sys.platform == "win32" else None
    reading = _Reading()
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
        input_tokens=_count(usage.get("input_tokens"))
        + _count(usage.get("cache_creation_input_tokens"))
        + _count(usage.get("cache_read_input_tokens")),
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
