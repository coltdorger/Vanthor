"""Run one CLI invocation as a child process, with every bound in one place.

This is the only module in the repository's shipped code paths that starts a
process, and ``tests/security/test_experimental_containment.py`` checks that
it stays that way. The rules it follows (ADR-0015):

* ``asyncio.create_subprocess_exec`` with an argv **list**. No shell is ever
  involved, and the prompt is written to the child's stdin, never to argv.
* The child gets a **minimal environment** built from an allowlist. No
  ``VANTHOR_*`` variable and no API key is passed down.
* The child runs in a **new, empty temporary directory**, removed afterwards.
* A **timeout** kills the whole process tree, not just the direct child.
* stdout is **capped**. Going over the cap kills the tree.
"""

from __future__ import annotations

import asyncio
import contextlib
import os
import re
import signal
import sys
import tempfile
from collections.abc import Awaitable, Callable, Mapping, Sequence
from dataclasses import dataclass

# How long to wait, after killing the tree, for the pipes to close.
_KILL_GRACE_SECONDS = 5.0
_READ_CHUNK_BYTES = 64 * 1024
# stderr is only ever used for a clipped error detail.
MAX_STDERR_BYTES = 64 * 1024

# What a CLI needs to start, find its own configuration and reach the network.
_COMMON_ENV = (
    "PATH",
    # Outbound network settings the CLI itself honors.
    "HTTPS_PROXY",
    "HTTP_PROXY",
    "NO_PROXY",
    "https_proxy",
    "http_proxy",
    "no_proxy",
    "SSL_CERT_FILE",
    "SSL_CERT_DIR",
    "NODE_EXTRA_CA_CERTS",
)
_POSIX_ENV = (
    "HOME",
    "USER",
    "LOGNAME",
    "LANG",
    "LC_ALL",
    "LC_CTYPE",
    "TMPDIR",
    "XDG_CONFIG_HOME",
    "XDG_DATA_HOME",
    "XDG_STATE_HOME",
    "XDG_CACHE_HOME",
)
_WINDOWS_ENV = (
    "USERPROFILE",
    "HOMEDRIVE",
    "HOMEPATH",
    "USERNAME",
    "APPDATA",
    "LOCALAPPDATA",
    "PROGRAMDATA",
    "PROGRAMFILES",
    "PROGRAMFILES(X86)",
    "SYSTEMROOT",
    "SYSTEMDRIVE",
    "WINDIR",
    "COMSPEC",
    "PATHEXT",
    "TEMP",
    "TMP",
)
_FORBIDDEN_ENV_PREFIX = "VANTHOR_"
# The Win32 process creation flag of that name, written out so that this
# package never needs to import the blocking ``subprocess`` module.
_CREATE_NEW_PROCESS_GROUP = 0x00000200

# Every argument the bridge adds must match this. It leaves out everything a
# shell or cmd.exe treats specially (quotes, &, |, <, >, ^, %, !, $, `, ;), so
# an npm-style ``.cmd`` shim on Windows, which is run through cmd.exe by the
# operating system, cannot be made to do anything but start the CLI.
_SAFE_ARGUMENT = re.compile(r"[A-Za-z0-9 _.,:=*/+@-]*")


class CliSpawnError(Exception):
    """The process could not be started at all."""


class CliTimeout(Exception):
    """The process ran past its timeout and was killed."""


@dataclass(frozen=True)
class ProcessResult:
    returncode: int
    stdout: bytes
    stderr: bytes
    # stdout went over the cap: the tree was killed and ``stdout`` is partial.
    stdout_truncated: bool = False


def build_environment(
    backend_variables: Sequence[str] = (), *, environ: Mapping[str, str] | None = None
) -> dict[str, str]:
    """The child's whole environment: allowlisted names only.

    ``backend_variables`` are the names one CLI needs to find its own
    configuration and saved login (``CLAUDE_CONFIG_DIR``, ``CODEX_HOME``).
    """
    source = os.environ if environ is None else environ
    names = (
        *_COMMON_ENV,
        *(_WINDOWS_ENV if sys.platform == "win32" else _POSIX_ENV),
        *backend_variables,
    )
    forbidden = [n for n in names if n.upper().startswith(_FORBIDDEN_ENV_PREFIX)]
    if forbidden:
        raise ValueError(f"VANTHOR_* variables are never passed to a CLI: {forbidden}")
    return {name: source[name] for name in names if source.get(name)}


def check_arguments(arguments: Sequence[str]) -> None:
    """Refuse an argument that is not made of plainly safe characters."""
    for argument in arguments:
        if not _SAFE_ARGUMENT.fullmatch(argument):
            raise ValueError("refusing to pass an argument with shell-significant characters")


async def run_cli(
    command: Sequence[str],
    arguments: Sequence[str],
    *,
    stdin: bytes,
    env: Mapping[str, str],
    timeout_seconds: float,
    max_stdout_bytes: int,
) -> ProcessResult:
    """Run ``command`` + ``arguments``, feed it ``stdin`` and collect its output.

    ``command`` is the program (already resolved to a path by the caller).
    ``arguments`` are the fixed flags, and they are checked against a
    conservative character set. Raises :class:`CliSpawnError` or
    :class:`CliTimeout`. Everything else is reported in the result.
    """
    check_arguments(arguments)
    with tempfile.TemporaryDirectory(
        prefix="vanthor-cli-bridge-", ignore_cleanup_errors=True
    ) as workdir:
        try:
            process = await asyncio.create_subprocess_exec(
                *command,
                *arguments,
                stdin=asyncio.subprocess.PIPE,
                stdout=asyncio.subprocess.PIPE,
                stderr=asyncio.subprocess.PIPE,
                cwd=workdir,
                env=dict(env),
                # Its own process group (POSIX: its own session), so the whole
                # tree can be killed and a Ctrl+C in the terminal is delivered
                # to VANTHOR rather than directly to the CLI.
                start_new_session=sys.platform != "win32",
                creationflags=_CREATE_NEW_PROCESS_GROUP if sys.platform == "win32" else 0,
            )
        except (OSError, ValueError) as exc:
            raise CliSpawnError(type(exc).__name__) from exc

        exchange = asyncio.ensure_future(_exchange(process, stdin, max_stdout_bytes))
        try:
            finished, _ = await asyncio.wait({exchange}, timeout=timeout_seconds)
        except BaseException:
            # Cancelled from outside (the runtime's own timeout, Ctrl+C).
            await _stop(process, exchange)
            raise
        if not finished:
            await _stop(process, exchange)
            raise CliTimeout
        try:
            return exchange.result()
        except BaseException:
            await _kill_tree(process)  # never leave the CLI running behind an error
            raise


async def _exchange(
    process: asyncio.subprocess.Process, stdin: bytes, max_stdout_bytes: int
) -> ProcessResult:
    to_child, from_child, errors = process.stdin, process.stdout, process.stderr
    if to_child is None or from_child is None or errors is None:  # pragma: no cover
        raise RuntimeError("the CLI was started without its three pipes")

    async def feed() -> None:
        # The child may exit, or be killed, before it has read everything.
        with contextlib.suppress(BrokenPipeError, ConnectionResetError):
            to_child.write(stdin)
            await to_child.drain()
        with contextlib.suppress(BrokenPipeError, ConnectionResetError, OSError):
            to_child.close()
            await to_child.wait_closed()

    async def on_overflow() -> None:
        await _kill_tree(process)

    (stdout, truncated), (stderr, _), _ = await asyncio.gather(
        _read_capped(from_child, max_stdout_bytes, on_overflow),
        _read_capped(errors, MAX_STDERR_BYTES, None),
        feed(),
    )
    returncode = await process.wait()
    return ProcessResult(returncode, stdout, stderr, stdout_truncated=truncated)


async def _read_capped(
    stream: asyncio.StreamReader,
    limit: int,
    on_overflow: Callable[[], Awaitable[None]] | None,
) -> tuple[bytes, bool]:
    """Read to EOF, keeping at most ``limit`` bytes.

    The stream is always drained to EOF so the child never blocks on a full
    pipe. Past the limit the data is dropped, and ``on_overflow`` (if any) is
    awaited once.
    """
    kept = bytearray()
    overflowed = False
    while chunk := await stream.read(_READ_CHUNK_BYTES):
        if overflowed:
            continue
        room = limit - len(kept)
        kept += chunk[:room]
        if len(chunk) > room:
            overflowed = True
            if on_overflow is not None:
                await on_overflow()
    return bytes(kept), overflowed


async def _stop(
    process: asyncio.subprocess.Process, exchange: asyncio.Future[ProcessResult]
) -> None:
    """Kill the tree, then let the pipes close so nothing is left open."""
    await _kill_tree(process)
    # A shield, so a second cancellation still leaves the cleanup running.
    with contextlib.suppress(asyncio.CancelledError):
        await asyncio.shield(asyncio.wait({exchange}, timeout=_KILL_GRACE_SECONDS))
    if not exchange.done():
        # Something outside the killed tree still holds the pipes open.
        exchange.cancel()
    with contextlib.suppress(asyncio.CancelledError, Exception):
        await exchange


async def _kill_tree(process: asyncio.subprocess.Process) -> None:
    if process.returncode is not None:
        return
    if sys.platform == "win32":
        await _taskkill(process.pid)
        with contextlib.suppress(ProcessLookupError, OSError):
            process.kill()
        return
    # start_new_session made the child a group leader, so its process group ID
    # is its PID and the group holds everything it started.
    with contextlib.suppress(ProcessLookupError, PermissionError):
        os.killpg(process.pid, signal.SIGKILL)


async def _taskkill(pid: int) -> None:
    """Windows has no process-group kill. ``taskkill /T`` ends a PID's tree."""
    system_root = os.environ.get("SYSTEMROOT", r"C:\Windows")
    taskkill = os.path.join(system_root, "System32", "taskkill.exe")
    with contextlib.suppress(OSError, TimeoutError):
        killer = await asyncio.create_subprocess_exec(
            taskkill,
            "/PID",
            str(pid),
            "/T",
            "/F",
            stdin=asyncio.subprocess.DEVNULL,
            stdout=asyncio.subprocess.DEVNULL,
            stderr=asyncio.subprocess.DEVNULL,
        )
        await asyncio.wait_for(killer.wait(), timeout=_KILL_GRACE_SECONDS)
