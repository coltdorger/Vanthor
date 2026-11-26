"""Fixtures for the evaluation suite: hostile plugins in real host processes."""

from __future__ import annotations

import asyncio
import contextlib
import importlib
import json
import os
import signal
import sys
import time
from collections.abc import Iterable, Mapping
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

import pytest

from tests.plugin_helpers import PluginFactory, manifest_for
from vanthor.plugins import inspect_module
from vanthor.plugins.host_process import PluginHost, live_hosts, load_hosted
from vanthor.tools.base import SecretValue, Tool, ToolContext
from vanthor.tools.registry import ExecutionOutcome, ToolRegistry

POSIX_ONLY = pytest.mark.skipif(
    sys.platform == "win32",
    reason="needs POSIX process groups and signals. On Windows the host process itself is "
    "ended, and what it started is not (ADR-0019 says so)",
)

# What every hostile plugin starts with. ``tool`` keeps the bodies short.
HEADER = """
import json, os, signal, sys, time
from pydantic import BaseModel, field_validator
from vanthor.tools import RiskLevel, Tool


class Args(BaseModel):
    text: str = ""


def tool(name, handler, **options):
    return Tool(name=name, description="A probe.", args_model=Args, handler=handler, **options)


def sized(body):
    return len(body).to_bytes(4, "big") + body


def frame(message):
    return sized(json.dumps(message).encode())

"""
# The file descriptor the child keeps the protocol's outgoing pipe on, after
# it moved the protocol off descriptor 1 (host_child._private_channels:
# the first two dup() calls of a new process get 3 and 4). A plugin that goes
# looking would find it by trying, and the tests just know.
PROTOCOL_FD = 4


def process_gone(pid: int) -> bool:
    """Whether ``pid`` is no longer a running process (POSIX).

    A process that has ended but that nobody has collected yet (a zombie
    whose parent is a container's init) counts as gone: it runs nothing.
    """
    try:
        os.kill(pid, 0)
    except ProcessLookupError:
        return True
    except PermissionError:
        return False
    stat = Path(f"/proc/{pid}/stat")
    if stat.exists():
        with contextlib.suppress(OSError, IndexError):
            return stat.read_text().rsplit(")", 1)[1].split()[0] == "Z"
    return False


def wait_gone(pids: Iterable[int], seconds: float = 10.0) -> list[int]:
    """The ones of ``pids`` still running after at most ``seconds``."""
    deadline = time.monotonic() + seconds
    left = list(pids)
    while left and time.monotonic() < deadline:
        left = [pid for pid in left if not process_gone(pid)]
        if left:
            time.sleep(0.05)
    return left


def end_process(pid: int) -> None:
    with contextlib.suppress(OSError):
        os.kill(pid, signal.SIGKILL)


@dataclass
class Hosted:
    """One hostile plugin in its host process, called the way the runtime calls it."""

    host: PluginHost
    tools: tuple[Tool, ...]
    registry: ToolRegistry = field(init=False)

    def __post_init__(self) -> None:
        self.registry = ToolRegistry(self.tools)

    def call(
        self,
        name: str,
        arguments: dict[str, Any] | None = None,
        *,
        secrets: Mapping[str, str] | None = None,
        capabilities: Iterable[str] = (),
        timeout: float | None = None,
    ) -> ExecutionOutcome:
        checked = self.registry.validate(name, arguments or {}, frozenset(self.registry.names()))
        assert checked.ok and checked.tool is not None and checked.arguments is not None
        context = ToolContext(
            execution_id="exec-1",
            tool_call_id="call-1",
            user_id="local",
            workspace_id="personal",
            capabilities=frozenset(capabilities),
            secrets={key: SecretValue(value) for key, value in (secrets or {}).items()},
        )
        return asyncio.run(
            self.registry.execute(checked.tool, checked.arguments, context, timeout_seconds=timeout)
        )

    def result(self, name: str, arguments: dict[str, Any] | None = None, **options: Any) -> Any:
        outcome = self.call(name, arguments, **options)
        assert outcome.ok, outcome.content
        return json.loads(outcome.content)

    def error(self, name: str, arguments: dict[str, Any] | None = None, **options: Any) -> dict:
        outcome = self.call(name, arguments, **options)
        assert not outcome.ok, outcome.content
        return json.loads(outcome.content)["error"]

    @property
    def pid(self) -> int:
        return self.host.pids[-1]


class Hostile:
    """Writes a hostile plugin package and starts its host process."""

    def __init__(self, factory: PluginFactory) -> None:
        self.factory = factory

    def package(
        self,
        body: str,
        tools: Mapping[str, Mapping[str, Any]] | Iterable[str] = ("probe_a",),
        *,
        name: str = "probe",
        capabilities: Iterable[str] = (),
        **manifest: Any,
    ) -> str:
        """Make the package and return its module name. Starts nothing."""
        declared = tools if isinstance(tools, Mapping) else {tool: {} for tool in tools}
        described = manifest_for(
            name,
            tools=[
                {"name": tool, "risk": "read_only", **extra} for tool, extra in declared.items()
            ],
            capabilities=list(capabilities),
            **manifest,
        )
        module = self.factory.make(name, body=HEADER + body, manifest=described)
        importlib.invalidate_caches()
        return module

    def start(
        self,
        body: str,
        tools: Mapping[str, Mapping[str, Any]] | Iterable[str] = ("probe_a",),
        *,
        capabilities: Iterable[str] = (),
        environ: Mapping[str, str] | None = None,
        config: Mapping[str, Any] | None = None,
        **manifest: Any,
    ) -> Hosted:
        module = self.package(body, tools, capabilities=capabilities, **manifest)
        candidate = inspect_module(module)
        before = set(live_hosts())
        loaded = load_hosted(
            candidate,
            dict(config or {}),
            approved_code_digest=candidate.code_digest(),
            capabilities=capabilities,
            environ=os.environ if environ is None else environ,
        )
        (host,) = set(live_hosts()) - before
        return Hosted(host=host, tools=loaded)


@pytest.fixture
def hostile(plugin_factory: PluginFactory) -> Hostile:
    return Hostile(plugin_factory)
