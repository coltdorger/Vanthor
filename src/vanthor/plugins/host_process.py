"""The plugin host: an approved plugin runs in a child process (ADR-0019).

**This is the one module in ``src/`` that may start a process.** AGENTS.md
forbids ``subprocess`` everywhere else, the founder approved exactly this
exception on 2026-11-26, and ``tests/security/test_security_invariants.py``
holds both halves: this file may, nothing else does. The rules this file
follows are in the test too, so that the exception can't grow quietly:

* **One call site, an argv list, never a shell.** The program is this
  interpreter (:func:`interpreter`) and the arguments are constants: no
  plugin name, no configured value and nothing a model wrote is on the
  command line.
* **An isolated interpreter.** ``-I`` (no ``PYTHON*`` variable, no user
  site, no script directory on the path), ``-S`` (no site-packages, no
  ``.pth`` file), ``-B`` (writes no bytecode). The child's import path is
  sent to it, as data, by this process.
* **A minimal, explicit environment**, built from an allowlist of names. No
  API key and no ``VANTHOR_*`` variable can be on it: they are not on the
  list, and a name that looks like one is refused even if it were.
* **A private working directory**, created for the child and removed after.
* **Three pipes.** stdin and stdout carry length-prefixed JSON
  (:mod:`vanthor.plugins.host_child`), and every frame read from the child
  is size-limited and validated here. stderr is kept up to a cap and
  otherwise drained and dropped, so a noisy child can't fill memory or
  block itself.
* **The child can always be ended.** It leads its own process group. A call
  that times out, a run that is cancelled or stopped and a clean shutdown
  all end the group: terminate, a short grace, then kill, then reap.

What a :class:`PluginHost` gives the rest of VANTHOR is ordinary
:class:`~vanthor.tools.base.Tool` objects. Their name, risk and approval
flag come from the approved manifest, never from the child. Their handler
sends the call to the child and returns its answer. So the registry, the
policy, the approval question, the audit log, limits and redaction all work
exactly as for a built-in: the host is only *where the handler executes*.

**The approved bytes are the bytes that run.** The parent reads the package
once (the loader's snapshot), compares its digest with the approval, and
sends that same snapshot down the pipe. The child computes the digest again
from what it received and compiles only that. A restart after a kill sends
the same in-memory snapshot. The disk is never asked for code a second time.

**It is a process boundary, not a sandbox.** The child runs under the same
operating-system account. It can open the files that account can open and
reach the network. See the ADR and SECURITY.md for the list.
"""

from __future__ import annotations

import asyncio
import atexit
import base64
import contextlib
import json
import math
import os
import queue
import re
import shutil
import signal
import subprocess  # the one recorded exception to the no-subprocess rule (ADR-0019)
import sys
import tempfile
import threading
from collections.abc import Iterable, Mapping
from dataclasses import dataclass, field
from pathlib import Path
from typing import IO, Any

from pydantic import BaseModel, ConfigDict

from vanthor.core.errors import PluginError, ToolExecutionError
from vanthor.plugins.host_child import (
    MAX_CALL_FRAME,
    MAX_ERROR_CHARS,
    MAX_FRAME_FROM_CHILD,
    MAX_LOAD_FRAME,
    PROTOCOL_VERSION,
    Message,
    ProtocolError,
    encode_frame,
    read_frame,
    strict_loads,
)
from vanthor.plugins.loader import (
    FAILURE_SENTENCES,
    MAX_TOOL_DESCRIPTION_CHARS,
    MAX_TOOL_SCHEMA_CHARS,
    MAX_TOOL_TIMEOUT_SECONDS,
    PluginCandidate,
    Snapshot,
    approved_snapshot,
)
from vanthor.plugins.manifest import MANIFEST_FILE_NAME, ConfigValue, PluginManifest, parse_manifest
from vanthor.tools.base import TOOL_NAME_PATTERN, Tool, ToolContext

CHILD_SCRIPT = Path(__file__).with_name("host_child.py")
# Isolated, no site, no bytecode written, UTF-8 for the child's own text
# streams whatever the locale says.
INTERPRETER_FLAGS = ("-I", "-S", "-B", "-X", "utf8")
# Starting Python and importing pydantic takes a fraction of a second on a
# laptop and several seconds on a loaded CI machine.
STARTUP_TIMEOUT_SECONDS = 60.0
# How long a group is given after "terminate" before "kill".
TERMINATE_GRACE_SECONDS = 1.0
# How long a child that was asked to exit gets to do so.
EXIT_GRACE_SECONDS = 2.0
# Beyond a tool's own timeout, how long a *reply* is waited for before this
# module ends the child by itself. The registry's timeout comes first: this
# is for a caller that has none.
#
# This clock starts after the call was written, so it does not cover the
# write. A child that stops reading its pipe can block the write of a call.
# What ends that is the caller's timeout: the registry cancels the call,
# ``PluginHost.call`` kills the child, and the blocked write then fails. A
# caller with no timeout of its own is not protected from a blocked write
# of a call. The writes at startup have no such caller, so they are bounded
# here, by STARTUP_TIMEOUT_SECONDS (``PluginHost._start``).
REPLY_SLACK_SECONDS = 5.0
MAX_STDERR_BYTES = 64 * 1024
_REAP_SECONDS = 10.0
_READ_CHUNK_BYTES = 64 * 1024
_MAX_TAGS = 32
# The Win32 process creation flag of that name. On Windows the child gets
# its own console process group, so a Ctrl-C at the terminal is VANTHOR's.
_CREATE_NEW_PROCESS_GROUP = 0x00000200

# What a child may be told about the machine. Names only: a value is copied
# when the name is set, and nothing that is not named here is passed on.
_COMMON_ENV = ("PATH", "TZ")
_POSIX_ENV = ("LANG", "LC_ALL", "LC_CTYPE")
_WINDOWS_ENV = (
    "SYSTEMROOT",
    "SYSTEMDRIVE",
    "WINDIR",
    "COMSPEC",
    "PATHEXT",
    "NUMBER_OF_PROCESSORS",
    "PROCESSOR_ARCHITECTURE",
)
# Only for a plugin the workspace granted the ``network`` capability: how
# this machine reaches the network.
_NETWORK_ENV = (
    "HTTPS_PROXY",
    "HTTP_PROXY",
    "NO_PROXY",
    "https_proxy",
    "http_proxy",
    "no_proxy",
    "SSL_CERT_FILE",
    "SSL_CERT_DIR",
)
_TEMP_ENV = ("TMPDIR", "TEMP", "TMP")
# Never passed, whatever a list above says: the harness's own configuration
# and anything that is named like a credential.
_NEVER_PASSED = re.compile(r"^(VANTHOR_.*|PYTHON.*|.*(API_?KEY|TOKEN|SECRET|PASSWORD).*)$", re.I)
_ERROR_CODE = re.compile(r"^[a-z][a-z0-9_]{0,63}$")
# The codes a child may give for a failed call: the ones host_child.py
# writes. A code is recorded in events and shown to the model, and the
# harness has codes of its own that mean something there (``tool_timeout``,
# ``approval_declined``, ``policy_denied``...). A child that has run plugin
# code does not get to say those. Something that is not shaped like a code
# at all is a broken reply, and ends the child. A well-formed code that is
# not on this list (a plugin's own subclass of ToolExecutionError has one)
# is recorded as an ordinary ``tool_execution_error``, with its message.
CHILD_ERROR_CODES = frozenset(
    {
        "tool_execution_error",
        "invalid_arguments",
        "unknown_tool",
        "result_too_large",
        "tool_crashed",
    }
)


class _Gone:
    """Put where a frame would be when the child will send no more."""

    def __init__(self, reason: str) -> None:
        self.reason = reason


class HostedToolError(ToolExecutionError):
    """A call to a hosted tool failed in a way the model is told about.

    The code is one an in-process tool could have produced
    (``invalid_arguments``, ``tool_execution_error``, ``tool_crashed``...),
    or ``result_too_large``. From a child it is one of
    :data:`CHILD_ERROR_CODES`. The message is whole, not cut: the runtime
    removes the run's secrets from it and then cuts it.
    """

    def __init__(self, code: str, message: str) -> None:
        super().__init__(message)
        self.code = code


class _HostedArguments(BaseModel):
    """What the parent holds as a hosted tool's arguments: the JSON as it came.

    The plugin's real argument model is code, and the code is in the child.
    The parent offers the model the schema the child reported and passes the
    arguments on unchanged. The child checks them with the real model before
    the handler sees them, and answers ``invalid_arguments`` if they don't
    fit. So no plugin code runs on a model's arguments until the policy, and
    a person where one is asked, have allowed the call.
    """

    model_config = ConfigDict(extra="allow")


def _arguments_model(schema: dict[str, Any]) -> type[BaseModel]:
    text = json.dumps(schema)

    class Arguments(_HostedArguments):
        @classmethod
        def model_json_schema(cls, *args: Any, **kwargs: Any) -> dict[str, Any]:
            copied: dict[str, Any] = json.loads(text)
            return copied

    return Arguments


def child_environment(
    environ: Mapping[str, str], *, capabilities: Iterable[str], workdir: str
) -> dict[str, str]:
    """The whole environment of a plugin's host process.

    ``environ`` is the environment to copy the allowlisted names from. The
    command line hands it in: this module does not read ``os.environ``.
    """
    windows = sys.platform == "win32"
    names = [*_COMMON_ENV, *(_WINDOWS_ENV if windows else _POSIX_ENV)]
    if "network" in set(capabilities):
        names += _NETWORK_ENV
    # On Windows a variable's name is case-insensitive: SYSTEMROOT is usually
    # spelled SystemRoot, and HTTPS_PROXY and https_proxy are one variable,
    # not two. So there a name is looked up without regard to case and is
    # passed once, in upper case. Passing both spellings would hand
    # CreateProcess the same variable twice, and which value the child then
    # sees is not defined. On POSIX the two spellings are two variables, and
    # each is passed as it is set.
    lookup: Mapping[str, str] = (
        {name.upper(): value for name, value in environ.items()} if windows else environ
    )
    passed: dict[str, str] = {}
    for name in names:
        key = name.upper() if windows else name
        if key in passed or _NEVER_PASSED.fullmatch(key):
            continue
        value = lookup.get(key)
        if value:
            passed[key] = value
    # Temporary files of the plugin land in its own directory and go with it.
    passed.update(dict.fromkeys(_TEMP_ENV, workdir))
    return passed


def interpreter() -> str:
    """The program a host process is: this Python, and really this Python.

    In a virtual environment on Windows ``sys.executable`` is not Python. It
    is a small launcher (``venvlauncher.exe``, copied to
    ``Scripts\\python.exe``) that starts the real interpreter as a second
    process and waits for it. Started that way, the process this module
    holds, times out and kills would be the launcher, and the plugin would
    run in a process this module has no handle on. So on Windows the child
    is the base interpreter itself (``sys._base_executable``), which is what
    CPython's own ``multiprocessing`` does for the same reason (bpo-35797).

    Nothing is lost by going around the environment: the child is started
    with ``-I -S`` and is sent its import path as data, so it never looked
    at the environment's ``pyvenv.cfg`` or site-packages anyway.

    On POSIX an environment's ``python`` is a symbolic link to (or a copy
    of) the interpreter, with no second process, and ``sys.executable`` is
    used as it is.
    """
    if sys.platform == "win32":
        base = getattr(sys, "_base_executable", None)
        if isinstance(base, str) and base and os.path.isfile(base):
            return base
    return sys.executable


def import_path() -> list[str]:
    """Where the child may import from: this process's own absolute entries.

    The plugin itself is never found through this path (it is served from
    the snapshot). VANTHOR, pydantic and whatever the plugin depends on are.
    The empty entry and relative ones are left out: they mean "the current
    directory", and the child's current directory is a different one.
    """
    return [entry for entry in sys.path if entry and os.path.isabs(entry)]


# ================================================================ one process
@dataclass(eq=False)
class _Process:
    """One started child, with its pipes, its reader threads and its directory."""

    proc: subprocess.Popen[bytes]
    workdir: str
    frames: queue.Queue[Message | _Gone] = field(default_factory=lambda: queue.Queue(maxsize=8))
    stderr: bytearray = field(default_factory=bytearray)
    # Set when the child's stdout reached its end: the child has exited, or
    # at least closed the protocol for good.
    ended: threading.Event = field(default_factory=threading.Event)
    stopping: threading.Event = field(default_factory=threading.Event)
    _write: threading.Lock = field(default_factory=threading.Lock)
    _stop: threading.Lock = field(default_factory=threading.Lock)
    _threads: list[threading.Thread] = field(default_factory=list)
    stopped: bool = False

    def start_readers(self) -> None:
        for target, name in ((self._pump_frames, "output"), (self._pump_stderr, "stderr")):
            thread = threading.Thread(
                target=target, name=f"vanthor-plugin-host-{name}", daemon=True
            )
            thread.start()
            self._threads.append(thread)

    # ------------------------------------------------------------- reading
    def _pump_frames(self) -> None:
        stream = self.proc.stdout
        if stream is None:  # pragma: no cover - started with three pipes
            return
        reason = "the plugin's host process ended"
        try:
            while True:
                message = read_frame(stream, limit=MAX_FRAME_FROM_CHILD)
                if message is None:
                    break
                if not self._deliver(message):
                    break
        except ProtocolError as exc:
            reason = f"the plugin's host process broke the protocol: {exc}"
        except (OSError, ValueError):
            pass
        self._deliver(_Gone(reason), force=True)
        # Whatever else the child writes is read and dropped, so that it is
        # never blocked on a full pipe and its end is still noticed.
        with contextlib.suppress(OSError, ValueError):
            while stream.read(_READ_CHUNK_BYTES):
                pass
        self.ended.set()

    def _deliver(self, item: Message | _Gone, *, force: bool = False) -> bool:
        """Hand ``item`` to whoever waits. A child that sends frames nobody
        asked for fills the small queue and then waits itself."""
        while True:
            try:
                self.frames.put(item, timeout=0.1)
                return True
            except queue.Full:
                if force:
                    with contextlib.suppress(queue.Empty):
                        self.frames.get_nowait()
                elif self.stopping.is_set():
                    return False

    def _pump_stderr(self) -> None:
        stream = self.proc.stderr
        if stream is None:  # pragma: no cover - started with three pipes
            return
        with contextlib.suppress(OSError, ValueError):
            while chunk := stream.read(_READ_CHUNK_BYTES):
                room = MAX_STDERR_BYTES - len(self.stderr)
                if room > 0:
                    self.stderr += chunk[:room]

    def stderr_text(self) -> str:
        return bytes(self.stderr).decode("utf-8", errors="replace")

    # ------------------------------------------------------------- writing
    def send(self, frame: bytes) -> None:
        stream = self.proc.stdin
        if stream is None:  # pragma: no cover - started with three pipes
            raise OSError("no pipe to the plugin's host process")
        with self._write:
            stream.write(frame)
            stream.flush()

    def receive(self, timeout: float) -> Message | _Gone | None:
        """The child's next frame, or None if none came in ``timeout`` seconds."""
        try:
            return self.frames.get(timeout=max(timeout, 0.0))
        except queue.Empty:
            return None

    # ------------------------------------------------------------- ending
    def exited(self) -> bool:
        """Whether the child has ended, asked without collecting it.

        ``Popen.poll`` collects ("reaps") a child that has ended, and from
        that moment the operating system may give its process ID to a new
        process. The ID is also the ID of the child's process group, which
        :meth:`stop` signals. So this asks with ``waitid(..., WNOWAIT)``,
        which answers and leaves the child where it is, and the only place
        that collects the child is :meth:`stop`, after the group was killed.

        Where there is no ``waitid`` (Windows, and macOS before Python
        3.13) this is ``poll``. On Windows that is right: there is no group
        to signal, and a process handle does not go stale.
        """
        proc = self.proc
        if proc.returncode is not None:
            return True
        # The platform is asked by name, so that a type checker checks each
        # branch for the platform it runs on (B07). ``hasattr`` stays for
        # the one POSIX that may lack the function (macOS before 3.13).
        if sys.platform != "win32" and hasattr(os, "waitid"):
            try:
                state = os.waitid(os.P_PID, proc.pid, os.WEXITED | os.WNOHANG | os.WNOWAIT)
            except ChildProcessError:  # pragma: no cover - collected behind this class's back
                return True
            return state is not None
        return proc.poll() is not None

    def stop(self, *, polite: bool = False) -> None:
        """End the child and everything in its process group, and clean up.

        Safe to call from any thread, any number of times.

        ``polite`` asks first (an ``exit`` frame) and waits a moment, for the
        end of a command, so that a plugin's own cleanup can run. Otherwise
        the group is told to terminate. Either way the group is then killed,
        whether or not it complied: a tool that ignores the request, and
        anything the plugin started and left behind, ends here.

        The group is killed *before* the child is collected. A child that
        has ended but has not been collected still owns its process ID,
        which is also the group's ID, so the signal can't reach a stranger.
        That holds because nothing in this module collects the child before
        this point: whether it is still running is asked with
        :meth:`exited`, which does not collect. The exception is a platform
        with process groups and no ``waitid`` (macOS before Python 3.13):
        there ``exited`` has to collect a child that ended by itself, and
        for the moment between that and the kill below the ID could in
        principle have been given to a new process that made itself a group
        leader. The kill is still sent there, because not sending it would
        leave whatever a crashed plugin started running.
        """
        with self._stop:
            if self.stopped:
                return
            self.stopping.set()
            proc = self.proc
            if not self.exited():
                if polite:
                    with contextlib.suppress(ProtocolError, OSError, ValueError):
                        self._send_if_free(encode_frame({"type": "exit"}, limit=MAX_CALL_FRAME))
                    self.ended.wait(EXIT_GRACE_SECONDS)
                elif sys.platform != "win32":
                    self._signal_group(signal.SIGTERM)
                    self.ended.wait(TERMINATE_GRACE_SECONDS)
            if sys.platform != "win32":
                self._signal_group(signal.SIGKILL)
            else:
                # Windows: this ends the host process itself. What it
                # started is not in a job object and is not ended (ADR-0019).
                with contextlib.suppress(OSError):
                    proc.kill()
            with contextlib.suppress(subprocess.TimeoutExpired, OSError):
                proc.wait(timeout=_REAP_SECONDS)
            self.stopped = True
            # Wake whoever is still waiting for a reply.
            self._deliver(_Gone("the plugin's host process was stopped"), force=True)
            self._close_pipes()
            shutil.rmtree(self.workdir, ignore_errors=True)

    def _signal_group(self, signum: int) -> None:
        # The child was started as the leader of a new session, so its
        # process group ID is its process ID. Windows has no process group
        # to signal: :meth:`stop` ends the host process itself there.
        if sys.platform != "win32":
            with contextlib.suppress(ProcessLookupError, PermissionError):
                os.killpg(self.proc.pid, signum)

    def _send_if_free(self, frame: bytes) -> None:
        stream = self.proc.stdin
        if stream is not None and self._write.acquire(timeout=0.5):
            try:
                stream.write(frame)
                stream.flush()
            finally:
                self._write.release()

    def _close_pipes(self) -> None:
        proc = self.proc
        # A writer still blocked in a write holds the lock: leave its pipe
        # to it rather than wait for something that may never come.
        if proc.stdin is not None and self._write.acquire(timeout=1.0):
            try:
                with contextlib.suppress(OSError, ValueError):
                    proc.stdin.close()
            finally:
                self._write.release()
        # A reader thread is done once its pipe has ended. If something
        # outside the killed group still holds the other end, the thread is
        # left to it (it is a daemon) instead of closing a pipe under it.
        streams: tuple[IO[bytes] | None, ...] = (proc.stdout, proc.stderr)
        for thread, stream in zip(self._threads, streams, strict=False):
            thread.join(timeout=1.0)
            if stream is not None and not thread.is_alive():
                with contextlib.suppress(OSError, ValueError):
                    stream.close()


# ================================================================ the host
class PluginHost:
    """One approved plugin of one workspace, running in its own process."""

    def __init__(
        self,
        *,
        module: str,
        manifest: PluginManifest,
        config: Mapping[str, ConfigValue],
        snapshot: Snapshot,
        approved_code_digest: str,
        capabilities: Iterable[str] = (),
        environ: Mapping[str, str] | None = None,
    ) -> None:
        self.plugin = manifest.name
        self._module = module
        self._manifest = manifest
        self._capabilities = frozenset(capabilities)
        self._environ: Mapping[str, str] = dict(environ or {})
        # Built once, from the snapshot that was compared with the approval.
        # Every start of the child, the first and any restart after a kill,
        # sends these same bytes.
        self._load_frame = encode_frame(
            {
                "type": "load",
                "plugin": manifest.name,
                "module": module,
                "directory": os.fspath(snapshot.directory),
                "manifest_digest": manifest.digest(),
                "config": dict(config),
                "approved_code_digest": approved_code_digest,
                "files": [list(pair) for pair in snapshot.hashes],
                "sources": {
                    relative: base64.b64encode(content).decode("ascii")
                    for relative, content in snapshot.sources.items()
                },
            },
            limit=MAX_LOAD_FRAME,
        )
        self._process: _Process | None = None
        self._busy = threading.Lock()
        self._described: str | None = None
        self._calls = 0
        self._closed = False
        self.tools: tuple[Tool, ...] = ()
        # Every process this host has started, for a caller that wants to
        # check that none of them is left.
        self.pids: list[int] = []

    # ------------------------------------------------------------- lifecycle
    def start(self) -> None:
        """Start the child and learn the plugin's tools. Raises :class:`PluginError`."""
        with self._busy:
            self._start()

    def _start(self) -> _Process:
        name = self.plugin
        if self._closed:
            raise PluginError(f"plugin {name}: its host was closed")
        process = self._spawn()
        # One clock for the whole of startup, the two writes included. A
        # pipe holds a few tens of kilobytes and the load frame can be many
        # megabytes, so a child that does not read would block the write
        # for ever, and nobody above this call has a timeout. When the
        # clock runs out the child is ended, which fails a blocked write
        # and wakes a blocked wait.
        late = threading.Event()

        def out_of_time() -> None:
            late.set()
            process.stop()

        clock = threading.Timer(STARTUP_TIMEOUT_SECONDS, out_of_time)
        clock.daemon = True
        clock.start()
        try:
            process.send(
                encode_frame(
                    {"type": "hello", "protocol": PROTOCOL_VERSION, "path": import_path()},
                    limit=MAX_CALL_FRAME,
                )
            )
            process.send(self._load_frame)
            reply = process.receive(STARTUP_TIMEOUT_SECONDS + _REAP_SECONDS)
        except (OSError, ValueError, ProtocolError):
            reply = _Gone("the plugin's host process ended before it was ready")
        finally:
            clock.cancel()
        if late.is_set():
            reply = None
        try:
            if reply is None:
                raise PluginError(
                    f"plugin {name}: its host process was not ready within "
                    f"{STARTUP_TIMEOUT_SECONDS:g} seconds"
                )
            if isinstance(reply, _Gone):
                process.stop()
                raise PluginError(
                    f"plugin {name}: its host process ended while loading the plugin",
                    detail=process.stderr_text()[-MAX_ERROR_CHARS:],
                )
            if reply.get("type") == "failed":
                # The child's sentence is text from a process that has run
                # plugin code. A person is shown it. It is not this error's
                # message, which the audit log records.
                raise _reported_failure(name, reply)
            if reply.get("type") != "ready":
                raise PluginError(f"plugin {name}: its host process did not say it was ready")
            tools = self._proxies(reply.get("tools"))
            described = json.dumps(reply.get("tools"), sort_keys=True)
            if self._described is None:
                self._described, self.tools = described, tools
            elif described != self._described:
                raise PluginError(
                    f"plugin {name}: after a restart its host process described different tools"
                )
        except PluginError:
            process.stop()
            raise
        return process

    def _spawn(self) -> _Process:
        if not interpreter():
            raise PluginError(
                f"plugin {self.plugin}: this Python has no interpreter path to start a host with"
            )
        workdir = tempfile.mkdtemp(prefix="vanthor-plugin-")
        try:
            proc = subprocess.Popen(  # noqa: S603 - argv of constants, no shell (ADR-0019)
                [interpreter(), *INTERPRETER_FLAGS, os.fspath(CHILD_SCRIPT)],
                stdin=subprocess.PIPE,
                stdout=subprocess.PIPE,
                stderr=subprocess.PIPE,
                cwd=workdir,
                env=child_environment(
                    self._environ, capabilities=self._capabilities, workdir=workdir
                ),
                close_fds=True,
                # Its own session and process group (POSIX), so that the
                # whole group can be ended and a Ctrl-C at the terminal goes
                # to VANTHOR and not straight to the tool.
                start_new_session=sys.platform != "win32",
                creationflags=_CREATE_NEW_PROCESS_GROUP if sys.platform == "win32" else 0,
            )
        except (OSError, ValueError) as exc:
            shutil.rmtree(workdir, ignore_errors=True)
            raise PluginError(
                f"plugin {self.plugin}: its host process could not be started "
                f"({type(exc).__name__})"
            ) from exc
        process = _Process(proc=proc, workdir=workdir)
        # Known to kill() from this moment, before the first frame is sent.
        self._process = process
        self.pids.append(proc.pid)
        _LIVE.add(self)
        process.start_readers()
        return process

    @property
    def running(self) -> bool:
        process = self._process
        return process is not None and not process.stopped and not process.exited()

    def kill(self) -> None:
        """End the child now. The next call starts a new one from the same bytes."""
        process = self._process
        if process is not None:
            process.stop()

    def close(self) -> None:
        """End the child for good, asking first. Idempotent."""
        self._closed = True
        process = self._process
        if process is not None:
            process.stop(polite=True)
        _LIVE.discard(self)

    # ------------------------------------------------------------- tools
    def _proxies(self, described: object) -> tuple[Tool, ...]:
        """The parent's tools, from the approved manifest and the child's description.

        The child has run plugin code, so what it says is checked like
        anything else from outside. What decides a call's fate (the name,
        the risk, whether a person is asked) is taken from the manifest a
        person approved. The child supplies only what the manifest does not
        have: the description, the argument schema, the timeout and tags.
        """
        name = self.plugin
        declared = {tool.name: tool for tool in self._manifest.tools}
        if not isinstance(described, list) or len(described) != len(declared):
            raise PluginError(f"plugin {name}: its host process described the wrong tools")
        seen: dict[str, Tool] = {}
        for item in described:
            if not isinstance(item, dict):
                raise PluginError(f"plugin {name}: its host process described the wrong tools")
            tool_name = item.get("name")
            expected = declared.get(tool_name) if isinstance(tool_name, str) else None
            if expected is None or not isinstance(tool_name, str) or tool_name in seen:
                raise PluginError(
                    f"plugin {name}: its host process described a tool the manifest "
                    "does not declare, or one twice"
                )
            if not TOOL_NAME_PATTERN.fullmatch(tool_name):  # pragma: no cover - manifest rule
                raise PluginError(f"plugin {name}: invalid tool name")
            if (
                item.get("risk") != expected.risk.value
                or item.get("requires_approval") is not expected.requires_approval
            ):
                raise PluginError(
                    f"plugin {name}: tool {tool_name!r} is not registered with the risk and "
                    "approval flag its manifest declares"
                )
            problem = _description_problem(item)
            if problem is not None:
                raise PluginError(f"plugin {name}: tool {tool_name!r} {problem}")
            seen[tool_name] = Tool(
                name=tool_name,
                description=item["description"],
                args_model=_arguments_model(item["input_schema"]),
                handler=_handler(self, tool_name, float(item["timeout_seconds"])),
                risk=expected.risk,
                requires_approval=expected.requires_approval,
                timeout_seconds=float(item["timeout_seconds"]),
                tags=frozenset(item["tags"]),
                plugin=name,
            )
        return tuple(seen[tool.name] for tool in self._manifest.tools)

    # ------------------------------------------------------------- calls
    async def call(
        self, tool: str, arguments: BaseModel, context: ToolContext, *, timeout_seconds: float
    ) -> dict[str, Any]:
        """Run one call in the child and return its result.

        If this coroutine is cancelled (the registry's timeout, Ctrl-C, the
        stop file, the end of the run) the child is ended before the
        cancellation is passed on: a tool that is no longer waited for is
        not left running.
        """
        message: Message = {
            "type": "call",
            "id": 0,
            "tool": tool,
            "arguments": dict(arguments.model_extra or {}),
            "context": {
                "execution_id": context.execution_id,
                "tool_call_id": context.tool_call_id,
                "user_id": context.user_id,
                "workspace_id": context.workspace_id,
                "capabilities": sorted(context.capabilities),
            },
            # Only what the broker resolved for this one call of this one
            # tool. It is written to the child's pipe and kept nowhere here.
            "secrets": {name: value.reveal() for name, value in context.secrets.items()},
        }
        try:
            # Checked here, before a thread or the child is involved: the
            # arguments came from a model.
            encode_frame(message, limit=MAX_CALL_FRAME - 32)
        except ProtocolError:
            raise HostedToolError(
                "invalid_arguments",
                f"the arguments are not plain JSON of at most {MAX_CALL_FRAME} bytes",
            ) from None
        abandoned = threading.Event()
        try:
            return await asyncio.to_thread(self._exchange, message, timeout_seconds, abandoned)
        except asyncio.CancelledError:
            abandoned.set()
            self.kill()
            raise

    def _exchange(
        self, message: Message, timeout_seconds: float, abandoned: threading.Event
    ) -> dict[str, Any]:
        """Blocking: send one call and wait for its result."""
        # One call at a time. A call that was just abandoned may still be
        # unwinding on its thread for a moment.
        if not self._busy.acquire(timeout=REPLY_SLACK_SECONDS):
            raise HostedToolError("tool_crashed", "the plugin's host is busy with another call")
        try:
            if abandoned.is_set():
                raise HostedToolError("tool_crashed", "the call was abandoned")
            process = self._process
            if process is None or process.stopped or process.exited():
                if process is not None:
                    process.stop()
                try:
                    process = self._start()
                except PluginError as exc:
                    raise HostedToolError(
                        "tool_crashed", "the plugin's host process could not be restarted"
                    ) from exc
            if abandoned.is_set():
                # Cancelled while the child was starting: kill() may have
                # looked before there was a process to end.
                process.stop()
                raise HostedToolError("tool_crashed", "the call was abandoned")
            self._calls += 1
            call_id = self._calls
            try:
                process.send(encode_frame({**message, "id": call_id}, limit=MAX_CALL_FRAME))
            except (OSError, ValueError, ProtocolError):
                process.stop()
                raise HostedToolError(
                    "tool_crashed", "the plugin's host process ended before the call"
                ) from None
            reply = process.receive(timeout_seconds + REPLY_SLACK_SECONDS)
            if reply is None:
                process.stop()
                raise HostedToolError("tool_timeout", f"tool timed out after {timeout_seconds:g}s")
            if isinstance(reply, _Gone):
                process.stop()
                raise HostedToolError("tool_crashed", reply.reason)
            try:
                return _result(reply, call_id)
            except ProtocolError as exc:
                # A child that answers with something else is not trusted
                # with the next call either.
                process.stop()
                raise HostedToolError(
                    "tool_crashed", f"the plugin's host process sent an invalid reply: {exc}"
                ) from None
        finally:
            self._busy.release()


def _handler(host: PluginHost, tool: str, timeout_seconds: float) -> Any:
    """The handler of a hosted tool: a coroutine function, so that the
    registry awaits it and its timeout cancels it (which ends the child)."""

    async def call_in_host(arguments: BaseModel, context: ToolContext) -> dict[str, Any]:
        return await host.call(tool, arguments, context, timeout_seconds=timeout_seconds)

    return call_in_host


_EXCEPTION_NAME = r"[A-Za-z_][A-Za-z0-9_]{0,79}"


def _reported_failure(name: str, reply: Message) -> PluginError:
    """The error for a child that said it could not load the plugin.

    The child's sentence is text from a process that has run plugin code,
    and an error's message is recorded in the audit log. So the sentence
    becomes the message only if it is, word for word, one the loader writes
    for this plugin, with nothing free in it but the name of an exception
    type. Anything else is shown to the person as detail and recorded as a
    fixed sentence.
    """
    said = str(reply.get("message", ""))[:MAX_ERROR_CHARS]
    detail = str(reply.get("detail", ""))[:MAX_ERROR_CHARS]
    for template in FAILURE_SENTENCES.values():
        pattern = re.escape(template.format(name=name, error="\0")).replace(
            re.escape("\0"), _EXCEPTION_NAME
        )
        if re.fullmatch(pattern, said):
            return PluginError(said, detail=detail)
    return PluginError(
        f"plugin {name} could not be loaded in its host process",
        detail=f"{said} {detail}".strip(),
    )


def _description_problem(item: dict[str, Any]) -> str | None:
    """Why a child's description of a tool is refused, or None. The limits
    are the loader's: the same for a hosted plugin as for one in-process."""
    timeout = item.get("timeout_seconds")
    if (
        isinstance(timeout, bool)
        or not isinstance(timeout, int | float)
        or not math.isfinite(timeout)
        or not 0 < timeout <= MAX_TOOL_TIMEOUT_SECONDS
    ):
        return f"must have a timeout between 0 and {MAX_TOOL_TIMEOUT_SECONDS:g} seconds"
    description = item.get("description")
    if (
        not isinstance(description, str)
        or not description.strip()
        or len(description) > MAX_TOOL_DESCRIPTION_CHARS
    ):
        return f"needs a description of at most {MAX_TOOL_DESCRIPTION_CHARS} characters"
    schema = item.get("input_schema")
    if not isinstance(schema, dict):
        return "has an argument schema that is not a JSON object"
    if len(json.dumps(schema, sort_keys=True)) > MAX_TOOL_SCHEMA_CHARS:
        return f"has an argument schema of more than {MAX_TOOL_SCHEMA_CHARS} characters"
    tags = item.get("tags")
    if (
        not isinstance(tags, list)
        or len(tags) > _MAX_TAGS
        or not all(isinstance(tag, str) and len(tag) <= 64 for tag in tags)
    ):
        return "has tags that are not a short list of strings"
    return None


def _result(reply: Message, call_id: int) -> dict[str, Any]:
    """The tool's output from a ``result`` frame, or the error it reports."""
    # The ID is compared as an integer and nothing else: in Python ``True ==
    # 1`` and ``1.0 == 1``, and a reply is taken literally or not at all.
    answered = reply.get("id")
    if reply.get("type") != "result" or type(answered) is not int or answered != call_id:
        raise ProtocolError("not the result of this call")
    ok = reply.get("ok")
    if ok is True:
        content = reply.get("content")
        if not isinstance(content, str):
            raise ProtocolError("a result without content")
        output = strict_loads(content)
        if not isinstance(output, dict):
            raise ProtocolError("a result that is not a JSON object")
        return output
    if ok is not False:
        raise ProtocolError("a result that says neither ok nor not")
    code, message = reply.get("code"), reply.get("message")
    if not isinstance(code, str) or not _ERROR_CODE.fullmatch(code) or not isinstance(message, str):
        raise ProtocolError("an error without a code and a message")
    if code not in CHILD_ERROR_CODES:
        code = "tool_execution_error"
    if code == "tool_crashed":
        # The harness's sentence, as for a tool that crashed in-process.
        message = "the tool failed unexpectedly"
    # The whole message: it is not cut here. The runtime removes the run's
    # secrets from the complete text and then cuts it (the same order as for
    # a result). The frame's size limit is what bounds it until then.
    raise HostedToolError(code, message)


# ================================================================ the module
# Every host that has a child. The command line closes them when a command
# ends, and the interpreter does when it exits, whatever path led there.
_LIVE: set[PluginHost] = set()


def live_hosts() -> tuple[PluginHost, ...]:
    return tuple(_LIVE)


def close_all() -> None:
    """End every plugin host this process started."""
    for host in list(_LIVE):
        host.close()


atexit.register(close_all)


def load_hosted(
    candidate: PluginCandidate,
    config: Mapping[str, ConfigValue],
    *,
    approved_code_digest: str,
    capabilities: Iterable[str] = (),
    environ: Mapping[str, str] | None = None,
) -> tuple[Tool, ...]:
    """Start a host process for an approved plugin and return its tools.

    The counterpart of :func:`vanthor.plugins.loader.load`: the same checks
    and the same result, and the plugin's code never enters this process.
    """
    manifest = candidate.manifest
    complete = manifest.complete_config(config)
    snapshot = approved_snapshot(candidate, approved_code_digest=approved_code_digest)
    # The manifest in the snapshot is the one the tools are built from.
    try:
        in_snapshot = parse_manifest(
            snapshot.sources[MANIFEST_FILE_NAME].decode("utf-8"), where=MANIFEST_FILE_NAME
        )
    except (KeyError, UnicodeDecodeError) as exc:
        raise PluginError(f"plugin {manifest.name}: its manifest can't be read") from exc
    if in_snapshot.digest() != manifest.digest():
        raise PluginError(
            f"plugin {manifest.name}: its manifest changed while the plugin was being loaded"
        )
    try:
        host = PluginHost(
            module=candidate.module,
            manifest=manifest,
            config=complete,
            snapshot=snapshot,
            approved_code_digest=approved_code_digest,
            capabilities=capabilities,
            environ=environ,
        )
    except ProtocolError as exc:
        raise PluginError(
            f"plugin {manifest.name}: its files can't be sent to a host process ({exc})"
        ) from exc
    try:
        host.start()
    except PluginError:
        host.close()
        raise
    return host.tools
