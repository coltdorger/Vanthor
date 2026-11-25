"""A small command-line runner for trying VANTHOR through the CLI bridge.

    VANTHOR_EXPERIMENTAL_CLI_BRIDGE=1 \\
        python experimental/run_cli_bridge.py run "Calculate 25 multiplied by 17" --backend claude

It builds the same thing ``vanthor run`` builds (an ``AgentRuntime`` with the
built-in calculator and a default-deny allowlist that grants only it), with the
bridge as the provider. It is separate from the ``vanthor`` command on purpose:
the main CLI and ``gateway/factory.py`` know nothing about the bridge.
"""

from __future__ import annotations

import argparse
import os
import sys
from collections.abc import Mapping, Sequence
from typing import TextIO

from vanthor.core.errors import ConfigurationError
from vanthor.observability.events import ConsoleSink, EventBus
from vanthor.runtime.agent import AgentRuntime
from vanthor.runtime.execution import ExecutionLimits
from vanthor.security.policy import AllowlistPolicy
from vanthor.tools.builtin import builtin_registry
from vanthor_cli_bridge.backends import BACKENDS
from vanthor_cli_bridge.provider import (
    CLI_DEFAULT_MODEL,
    DEFAULT_TIMEOUT_SECONDS,
    CliBridgeProvider,
)

OPT_IN_ENV = "VANTHOR_EXPERIMENTAL_CLI_BRIDGE"
GRANTED_TOOLS = ("calculator",)
EXIT_OK, EXIT_EXECUTION_FAILED, EXIT_USAGE = 0, 1, 2

_NOTICE = (
    "[EXPERIMENTAL] CLI bridge (ADR-0015): the model is reached through the local "
    "{backend} CLI. Using a subscription CLI as a programmatic backend may be restricted "
    "by the provider's terms. Check them before relying on this."
)


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        prog="vanthor_cli_bridge",
        description="EXPERIMENTAL: run a VANTHOR objective with a coding-agent CLI as the model.",
    )
    sub = parser.add_subparsers(dest="command", required=True)
    run = sub.add_parser("run", help="run one objective through the agent runtime")
    run.add_argument("objective", help="what the agent should accomplish")
    run.add_argument("--backend", required=True, choices=sorted(BACKENDS), help="which CLI to use")
    run.add_argument("--model", help="model name to pass to the CLI (default: the CLI's own)")
    run.add_argument(
        "--executable",
        help="path to the CLI program, instead of looking the backend's name up on PATH",
    )
    run.add_argument(
        "--accept-unverified-tool-isolation",
        action="store_true",
        help="use a backend (codex) even though it is not verified that all of the CLI's own "
        "tools are switched off. Read the README first",
    )
    run.add_argument(
        "--cli-timeout",
        type=float,
        default=DEFAULT_TIMEOUT_SECONDS,
        help="seconds one CLI call may take before it is stopped (default: %(default)g)",
    )
    run.add_argument(
        "--timeout",
        type=float,
        default=300.0,
        help="seconds the whole run may take (default: %(default)g)",
    )
    run.add_argument("--max-iterations", type=int, default=8, help="model calls allowed")
    run.add_argument("--quiet", action="store_true", help="print only the final answer")
    return parser


def main(
    argv: Sequence[str] | None = None,
    *,
    stdout: TextIO | None = None,
    stderr: TextIO | None = None,
    environ: Mapping[str, str] | None = None,
    command: Sequence[str] | None = None,
) -> int:
    """Run the bridge runner. ``command`` is a seam for tests (a fake CLI)."""
    out, err = stdout or sys.stdout, stderr or sys.stderr
    env = os.environ if environ is None else environ
    args = build_parser().parse_args(argv)

    if env.get(OPT_IN_ENV) != "1":
        print(
            f"error: the CLI bridge is experimental and off by default. Set {OPT_IN_ENV}=1 "
            "to use it, after reading experimental/vanthor_cli_bridge/README.md",
            file=err,
        )
        return EXIT_USAGE

    if command is None and args.executable:
        command = (args.executable,)
    try:
        provider = CliBridgeProvider(
            args.backend,
            command=command,
            accept_unverified_tool_isolation=args.accept_unverified_tool_isolation,
            timeout_seconds=args.cli_timeout,
            environ=environ,
        )
        limits = ExecutionLimits(timeout_seconds=args.timeout, max_iterations=args.max_iterations)
    except (ConfigurationError, ValueError) as exc:
        print(f"error: {getattr(exc, 'message', exc)}", file=err)
        return EXIT_USAGE

    events = EventBus()
    if not args.quiet:
        events.add(ConsoleSink(err))
        print(_NOTICE.format(backend=args.backend), file=err)
        print(
            f"[VANTHOR] Runtime initialized (provider={provider.name}, "
            f"granted tools={list(GRANTED_TOOLS)})",
            file=err,
        )
    runtime = AgentRuntime(
        provider=provider,
        registry=builtin_registry(),
        policy=AllowlistPolicy(GRANTED_TOOLS),
        model=args.model or CLI_DEFAULT_MODEL,
        limits=limits,
        events=events,
    )
    execution = runtime.run_sync(args.objective)

    if not args.quiet:
        print(file=out)
    if execution.succeeded:
        print(f"VANTHOR: {execution.result}", file=out)
        return EXIT_OK
    print(
        f"VANTHOR: execution {execution.state.value} "
        f"({execution.error_code}: {execution.error_message})",
        file=out,
    )
    return EXIT_EXECUTION_FAILED
