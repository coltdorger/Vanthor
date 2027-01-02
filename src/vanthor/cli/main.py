"""The ``vanthor`` command-line interface (VAN-026).

Examples::

    vanthor run "Calculate 25 multiplied by 17"
    vanthor run "Calculate 25 multiplied by 17" --deny-tool calculator
    vanthor run "anything" --scenario unknown-tool
    vanthor run "anything" --scenario runaway --max-iterations 3
    vanthor run "What is 6 times 7?" --provider ollama --model llama3.2
    vanthor run "Calculate 25 multiplied by 17" --stream
    vanthor run "Calculate 25 multiplied by 17" --save
    vanthor run "Now multiply that by 2" --resume
    vanthor sessions list
    vanthor knowledge add notes/deploy.md
    vanthor run "Which port does the staging server use?"
    vanthor tools
    vanthor plugins list
    vanthor plugins enable example-notes
    vanthor policy show
    vanthor audit list
    vanthor budget set day 2.50
    vanthor usage --by model
    vanthor secrets map weather api_token WEATHER_TOKEN
    vanthor stop
    vanthor status
    vanthor inbox
    vanthor agents create reporter --tool calculator
    vanthor agents enqueue reporter "Calculate 25 multiplied by 17"
    vanthor agents run-due
    vanthor forge repo add sandbox --path ../forge-checkout --writable 'src/**'
    vanthor forge assign create sandbox --title "Add add()" --requirement-file req.md
    vanthor forge assign approve ID
    vanthor forge plan show ID
    vanthor forge plan approve ID
    vanthor forge show ID
    vanthor forge export ID --to change.patch --sha256 HASH
    vanthor forge repo github sandbox --repo OWNER/REPO --token-env VANTHOR_SANDBOX_TOKEN
    vanthor forge push ID
    vanthor chat
    vanthor memory list
    vanthor chat eval --cost-cap 0.25
    vanthor policy providers local-only
    vanthor members add colt --role owner
    vanthor audit export --to audit.jsonl
    vanthor audit verify audit.jsonl
    vanthor report TASK --to report.md

Progress lines go to stderr and the final answer goes to stdout, so
``vanthor run ... > answer.txt`` captures only the answer. The exit code is 0
only when the execution completed.

``--stream`` asks the provider for a streamed response and shows the text as
it arrives. That text is progress, so it goes to stderr with the other
progress lines, and stdout is the same with and without the flag (ADR-0013).

Nothing is stored unless it is asked for. ``--save`` keeps the conversation
as a new session, ``--session ID`` and ``--resume`` continue a stored one, and
``VANTHOR_PERSIST_SESSIONS=true`` saves every run. A run that saves says where
the database is before it starts (ADR-0016).

Project knowledge is stored only by ``vanthor knowledge add``. Once something
is stored, ``run`` looks up the chunks relevant to its objective and shows
them to the model as untrusted reference data. ``--no-knowledge`` (or
``VANTHOR_KNOWLEDGE=false``) turns the lookup off (ADR-0017).

Which tools exist and what the model may do with them is the workspace's
policy (``VANTHOR_USER_ID`` and ``VANTHOR_WORKSPACE_ID``). Until a person
changes it, it is the built-in tools named in ``VANTHOR_ALLOWED_TOOLS`` and no
plugin. ``vanthor plugins enable`` and ``vanthor policy`` change it, and from
then on every policy decision of a run in that workspace is written to the
audit log. A tool that needs approval asks on the terminal. Without one it is
declined, unless ``--approve TOOL`` named it for this run (ADR-0018).

A workspace with a budget (``vanthor budget set``) admits a run only while
the budget has room, and holds the run to what it reserved. Ctrl-C ends a run
as cancelled, cleanly, and a second Ctrl-C exits at once. A stop file
(``vanthor stop``) halts every run that uses the same data directory. A
plugin's secrets come from the environment variables a person mapped with
``vanthor secrets map`` and from nowhere else (ADR-0018, slice 2).

An agent (``vanthor agents create``) is a stored identity with its own tools
and limits, and a queue of tasks. ``vanthor agents run-due`` runs the tasks
that are due and exits: it is what cron or Task Scheduler starts. Nobody is
asked anything there, so a tool that needs approval runs only if it was
approved for that agent beforehand. The workspace's policy, budget, audit
log and stop file all apply (ADR-0020).

An engineering assignment (``vanthor forge``) is a requirement for one
registered checkout, approved by a person. By default the approval is
stored and nothing runs from it (ADR-0022, slice 1). Where Forge's runs are
switched on (``VANTHOR_FORGE_RUNS``, slice 3, off by default) the approval
queues a task for the planner, ``forge plan approve`` one for the coder,
and the worker gives those two tasks the file tools of that one checkout.
``forge show`` and ``forge export`` print and write the diff of what was
written for an assignment: VANTHOR never commits, pushes or applies it.
"""

from __future__ import annotations

import argparse
import contextlib
import io
import json
import os
import sys
from collections.abc import Callable, Sequence
from functools import partial
from pathlib import Path
from typing import TextIO

from vanthor import __version__
from vanthor.application import Keep, ObjectiveContext, Turn, TurnParts, run_turn_sync
from vanthor.cli import agents as agents_cli
from vanthor.cli import audit as audit_cli
from vanthor.cli import budget as budget_cli
from vanthor.cli import chat as chat_cli
from vanthor.cli import endpoints as endpoints_cli
from vanthor.cli import forge as forge_cli
from vanthor.cli import knowledge as knowledge_cli
from vanthor.cli import locality, security, turns
from vanthor.cli import members as members_cli
from vanthor.cli import memory as memory_cli
from vanthor.cli import plugins as plugins_cli
from vanthor.cli import policy as policy_cli
from vanthor.cli import proposals as proposals_cli
from vanthor.cli import report as report_cli
from vanthor.cli import runlog as runlog_cli
from vanthor.cli import secrets as secrets_cli
from vanthor.cli import sessions as sessions_cli
from vanthor.cli import status as status_cli
from vanthor.cli import stop as stop_cli
from vanthor.cli.approval import ConsoleApprover, is_interactive
from vanthor.cli.interrupt import EXIT_INTERRUPTED, InterruptHandler, handling_interrupts
from vanthor.cli.scenarios import SCENARIOS, build_scenario
from vanthor.cli.worker import RunParts, RunUnavailable
from vanthor.config.settings import Settings
from vanthor.context.builder import ContextBuilder
from vanthor.core.errors import ConfigurationError, PluginError, StorageError
from vanthor.gateway.accounting import PriceTable
from vanthor.gateway.factory import (
    DEFAULT_MOCK_MODEL,
    PROVIDER_NAMES_SHOWN,
    NoModel,
    build_provider,
    provider_name,
)
from vanthor.gateway.provider import ModelProvider
from vanthor.gateway.streaming import StreamingModelProvider
from vanthor.memory import AuditLog, Retriever, SessionStore, count_stored_documents
from vanthor.memory.sqlite_usage import read_budgets
from vanthor.memory.usage import SpendingLedger
from vanthor.observability.events import (
    ConsoleSink,
    EventBus,
    JsonlSink,
    terminal_safe,
)
from vanthor.runtime.agent import AgentRuntime
from vanthor.runtime.execution import CancellationToken, Execution
from vanthor.runtime.state import ExecutionState
from vanthor.security.execution import ExecutionPolicy
from vanthor.security.secrets import EnvironmentSecretBroker
from vanthor.security.workspace import WorkspacePermissionPolicy
from vanthor.tools.registry import ToolRegistry

EXIT_OK, EXIT_EXECUTION_FAILED, EXIT_USAGE = 0, 1, 2


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(prog="vanthor", description="VANTHOR agent harness")
    parser.add_argument("--version", action="version", version=f"vanthor {__version__}")
    sub = parser.add_subparsers(dest="command", required=True)

    run = sub.add_parser("run", help="run one objective through the agent runtime")
    run.add_argument("objective", help="what the agent should accomplish")
    run.add_argument(
        "--scenario",
        choices=sorted(SCENARIOS),
        help="replace the configured provider with a scripted failure scenario",
    )
    run.add_argument(
        "--provider",
        type=provider_name,
        metavar="PROVIDER",
        help=f"override VANTHOR_PROVIDER: {PROVIDER_NAMES_SHOWN}",
    )
    run.add_argument("--model", help="override VANTHOR_MODEL")
    run.add_argument(
        "--deny-tool",
        action="append",
        default=[],
        metavar="NAME",
        help="take a tool away for this run: the model is not shown it and can't call it "
        "(repeatable)",
    )
    run.add_argument(
        "--approve",
        action="append",
        default=[],
        metavar="NAME",
        help="pre-approve EVERY call of this tool in this run, whatever its arguments, "
        "without a question (repeatable). The name must be a tool of this workspace. "
        "Without it a tool that needs approval asks on the terminal, and is declined "
        "when there is none",
    )
    run.add_argument("--max-iterations", type=int, help="override VANTHOR_MAX_ITERATIONS")
    run.add_argument("--timeout", type=float, help="override VANTHOR_TIMEOUT_SECONDS")
    run.add_argument("--events-file", type=Path, help="also write JSONL events to this file")
    run.add_argument(
        "--stream",
        action="store_true",
        help="stream the model's response and show its text live on stderr "
        "(stdout, --quiet and --json output are unchanged)",
    )
    saving = run.add_mutually_exclusive_group()
    saving.add_argument(
        "--save",
        action="store_true",
        help="store this conversation as a new session (nothing is stored by default)",
    )
    saving.add_argument(
        "--no-save",
        action="store_true",
        help="don't store this run, even when VANTHOR_PERSIST_SESSIONS is on",
    )
    saving.add_argument(
        "--session", metavar="ID", help="continue the stored session ID, and store the new turn"
    )
    saving.add_argument(
        "--resume",
        action="store_true",
        help="continue the most recently used stored session, and store the new turn",
    )
    run.add_argument(
        "--knowledge",
        action=argparse.BooleanOptionalAction,
        default=None,
        help="look up stored project knowledge for the objective and show it to the model as "
        "untrusted reference data (default: on when anything is stored, see VANTHOR_KNOWLEDGE)",
    )
    run.add_argument("--quiet", action="store_true", help="print only the final answer")
    run.add_argument("--json", action="store_true", help="print a JSON execution summary")

    sub.add_parser(
        "tools", help="list the tools of this workspace and what its policy says about them"
    )
    sessions_cli.add_parser(sub)
    proposals_cli.add_parser(knowledge_cli.add_parser(sub))
    plugins_cli.add_parser(sub)
    policy_cli.add_parser(sub)
    audit_cli.add_parser(sub)
    budget_cli.add_parsers(sub)
    secrets_cli.add_parser(sub)
    stop_cli.add_parser(sub)
    agents_cli.add_parser(sub)
    forge_cli.add_parser(sub)
    status_cli.add_parsers(sub)
    chat_cli.add_parser(sub)
    memory_cli.add_parser(sub)
    members_cli.add_parser(sub)
    report_cli.add_parser(sub)
    return parser


def main(
    argv: Sequence[str] | None = None,
    *,
    stdout: TextIO | None = None,
    stderr: TextIO | None = None,
    stdin: TextIO | None = None,
) -> int:
    _make_streams_safe(
        *(real for given, real in ((stdout, sys.stdout), (stderr, sys.stderr)) if given is None)
    )
    out, err = stdout or sys.stdout, stderr or sys.stderr
    # Where a person answers an approval question. Only asked when it and
    # ``err`` are both terminals (cli/approval.py).
    answers = stdin or sys.stdin
    args = build_parser().parse_args(argv)
    try:
        settings = Settings.from_env()
    except ConfigurationError as exc:
        print(f"error: {exc.message}", file=err)
        return EXIT_USAGE

    try:
        # The one role check (ADR-0024, section 9.2): before the command
        # opens anything that writes. A workspace with no members list is
        # not checked: it behaves as it did before lists existed.
        refused = members_cli.check(args, settings, err)
        if refused is not None:
            return refused
        return _dispatch(args, settings, out, err, answers)
    except KeyboardInterrupt:
        # Ctrl-C outside a run (a management command, or the moments before
        # and after the run itself): no traceback, the shell's exit code.
        print("\ninterrupted", file=err)
        return EXIT_INTERRUPTED
    finally:
        # However the command ended, no plugin's host process outlives it
        # (ADR-0019).
        security.close_plugin_hosts()
        # The role belongs to this command and to no later one (a test, or
        # anything else that calls main twice in one process).
        members_cli.forget()


def _dispatch(
    args: argparse.Namespace, settings: Settings, out: TextIO, err: TextIO, answers: TextIO
) -> int:
    if args.command == "tools":
        return _cmd_tools(settings, out, err, answers)
    if args.command in {"budget", "usage"}:
        return budget_cli.run(args, settings, out, err, answers)
    if args.command == "secrets":
        return secrets_cli.run(args, settings, out, err, answers)
    if args.command == "stop":
        return stop_cli.run(args, settings, out, err)
    if args.command in {"status", "inbox"}:
        # The operator view only looks (ADR-0024, section 7). It is handed
        # what waits at Forge's gates and among the proposals by the two
        # commands that own those stores, and opens neither itself.
        return status_cli.run(
            args,
            settings,
            out,
            err,
            sources=(forge_cli.waiting, proposals_cli.waiting),
            stopped=stop_cli.stop_check(settings.stop_file_path()),
            noting=(members_cli.note, audit_cli.retention_note),
            may_look=members_cli.may_look(settings),
        )
    if args.command == "chat":
        # The assistant (ADR-0024, section 14). It is handed how a run's
        # parts are opened, as the worker is, so that a turn meets the
        # policy, the budget and the plugins through the same wiring.
        return chat_cli.run(
            args,
            settings,
            out,
            err,
            answers,
            open_parts=partial(
                _open_chat_run, plugin_input=answers if args.action is None else None
            ),
            stop_reason=stop_cli.stop_check(settings.stop_file_path()),
            sources=(forge_cli.waiting, proposals_cli.waiting),
        )
    if args.command == "memory":
        return memory_cli.run(args, settings, out, err, answers)
    if args.command == "plugins":
        return plugins_cli.run(args, settings, out, err, answers)
    if args.command == "policy":
        return policy_cli.run(args, settings, out, err, answers)
    if args.command == "report":
        # Forge's store stays Forge's: the report is handed an assignment's
        # facts and the checkouts it must not write into (decision 120).
        return report_cli.run(
            args,
            settings,
            out,
            err,
            assignment=forge_cli.report_facts,
            checkouts=forge_cli.checkouts,
        )
    if args.command == "members":
        return members_cli.run(args, settings, out, err, answers)
    if args.command == "audit":
        return audit_cli.run(args, settings, out, err, answers, checkouts=forge_cli.checkouts)
    if args.command == "sessions":
        return sessions_cli.run(args, settings, out, err)
    if args.command == "knowledge":
        if args.action == "proposals":
            return proposals_cli.run(args, settings, out, err, answers)
        return knowledge_cli.run(args, settings, out, err)
    if args.command == "forge":
        return forge_cli.run(args, settings, out, err, answers)
    if args.command == "agents":
        return agents_cli.run(
            args,
            settings,
            out,
            err,
            answers,
            open_run=_open_background_run,
            stop_reason=stop_cli.stop_check(settings.stop_file_path()),
        )
    return _cmd_run(args, settings, out, err, answers)


def _make_streams_safe(*streams: object) -> None:
    """Make sure printing can't fail on a character the output encoding lacks.

    A terminal usually speaks UTF-8. Output redirected to a file or a pipe on
    Windows usually gets the ANSI code page (cp1252), which has no "→" and no
    emoji, and Python's default for stdout is to raise ``UnicodeEncodeError``
    for them: a stored note or a model's answer with one such character
    would end the command with a traceback after the work was done.

    ``backslashreplace`` writes such a character as ``\\u2192`` instead. It
    was chosen over ``replace`` (which writes ``?``) because it loses
    nothing: the redirected answer still says which character was there, and
    it is what Python already does for stderr. The encoding itself is left
    alone, since whoever reads the file or the pipe expects it.

    Only real text streams are touched. A test's ``StringIO``, or anything
    else a caller passes to :func:`main`, is none of this function's business.
    """
    for stream in streams:
        if isinstance(stream, io.TextIOWrapper) and stream.errors == "strict":
            stream.reconfigure(errors="backslashreplace")


def _cmd_tools(settings: Settings, out: TextIO, err: TextIO, stdin: TextIO) -> int:
    """The tools of this workspace: built-ins and its enabled plugins' tools.

    This loads the enabled plugins, like a run does, because a plugin's tool
    descriptions come from its code.
    """
    try:
        document = security.load_policy(settings).document
        registry, _plugins = security.build_registry(
            settings, document, interactive=is_interactive(stdin, err), environ=os.environ
        )
    except (StorageError, PluginError) as exc:
        print(terminal_safe(f"error: {security.error_text(exc)}", keep="\n"), file=err)
        return EXIT_EXECUTION_FAILED
    policy = security.workspace_policy(settings, document)
    for name in registry.names():
        tool = registry.get(name)
        if tool is None:  # pragma: no cover - names() and get() share one dict
            continue
        status = security.tool_status(policy, tool)
        origin = tool.plugin or "built-in"
        line = f"{name:<32} {tool.risk.value:<12} {status:<8} {origin:<16} {tool.description}"
        print(terminal_safe(line), file=out)
    return EXIT_OK


def _cmd_run(
    args: argparse.Namespace, settings: Settings, out: TextIO, err: TextIO, stdin: TextIO
) -> int:
    overrides: dict[str, object] = {}
    if args.provider is not None:
        overrides["provider"] = args.provider
    if args.model is not None:
        overrides["model"] = args.model
    if args.max_iterations is not None:
        overrides["max_iterations"] = args.max_iterations
    if args.timeout is not None:
        overrides["timeout_seconds"] = args.timeout
    try:
        if overrides:
            settings = Settings.model_validate({**settings.model_dump(), **overrides})
    except ValueError as exc:
        print(f"error: invalid option: {exc}", file=err)
        return EXIT_USAGE

    if args.events_file is not None:
        # Asked before anything is opened or built (Phase 1, B08): a record
        # that can't be written is a usage error, not a run without one.
        unwritable = runlog_cli.events_file_refusal(args.events_file)
        if unwritable:
            print(terminal_safe(f"error: {unwritable}: nothing was started"), file=err)
            return EXIT_USAGE
    try:
        # A workspace marked local-only starts nothing with a model that is
        # not on this machine (ADR-0024, section 9.4). Asked before a
        # provider is built, and before a session, knowledge or a plugin is
        # opened.
        kept_local = locality.provider_refusal(settings, scripted=bool(args.scenario))
    except StorageError as exc:
        print(terminal_safe(f"error: {exc.message}"), file=err)
        return EXIT_EXECUTION_FAILED
    if kept_local:
        print(terminal_safe(f"error: not started: {kept_local}"), file=err)
        return EXIT_EXECUTION_FAILED
    provider: ModelProvider
    endpoint_keys: frozenset[str] = frozenset()
    try:
        if args.scenario:
            # A scenario is a scripted mock, whatever provider is configured.
            provider = build_scenario(args.scenario)
            model = settings.model or DEFAULT_MOCK_MODEL
        else:
            # A person typed this command: an endpoint's key may come from
            # the one line of .env in this directory (ADR-0024, section 4.4).
            provider_config = endpoints_cli.provider_config(settings, dot_env=True)
            provider, model = build_provider(provider_config), provider_config.resolved_model()
            endpoint_keys = endpoints_cli.key_values(provider_config)
        prices = settings.prices()
    except ConfigurationError as exc:
        print(f"error: {exc.message}", file=err)
        return EXIT_USAGE

    verbose = not args.quiet and not args.json
    stop_file = settings.stop_file_path()
    stopped = stop_cli.stop_reason(stop_file)
    if stopped is not None:
        # Before anything is opened, loaded or imported.
        print(terminal_safe(f"error: not started: {stopped}"), file=err)
        return EXIT_EXECUTION_FAILED
    try:
        clean = secrets_cli.workspace_cleaner(settings, endpoint_keys)
        if clean(args.objective) != args.objective:
            raise _SessionUnavailable("prompt contains a known credential. Remove it and retry")
        store, session_id = _open_session(args, settings, err, announce=verbose, clean=clean)
        retriever = _open_knowledge(args, settings, err, announce=verbose)
        registry, policy, audit, audit_key, broker, _withheld = _open_security(
            args, settings, err, announce=verbose, plugin_input=stdin
        )
        spending = _open_spending(
            args, settings, prices, provider.name, model, err, announce=verbose
        )
    except (StorageError, _SessionUnavailable) as exc:
        print(terminal_safe(f"error: {exc}", keep="\n"), file=err)
        return EXIT_USAGE

    events = EventBus()
    if verbose:
        events.add(ConsoleSink(err, live_text=args.stream), name=runlog_cli.CONSOLE)
    if args.events_file:
        # The file outlives the run, so it is cleaned as a background run's
        # is: of every secret of the workspace and of the harness's own
        # credentials. (The console is not: a person is watching it, and the
        # answer they asked for is printed as the model wrote it.)
        events.add(
            runlog_cli.CleanedSink(
                JsonlSink(args.events_file),
                secrets_cli.stored_text_secrets(settings, broker, endpoint_keys),
            ),
            name=runlog_cli.EVENTS_FILE,
        )

    granted = [
        name
        for name in registry.names()
        if (tool := registry.get(name)) is not None
        and name not in args.deny_tool
        and security.tool_status(policy, tool) != "denied"
    ]
    if verbose:
        print(
            f"[VANTHOR] Runtime initialized (provider={provider.name}, "
            f"granted tools={granted or 'none'})",
            file=err,
        )
        if args.stream and not isinstance(provider, StreamingModelProvider):
            print(
                f"[VANTHOR] Provider {provider.name} can't stream: responses will arrive whole",
                file=err,
            )
    approver = ConsoleApprover(stdin=stdin, err=err, preapproved=args.approve)
    token = CancellationToken()
    with handling_interrupts(InterruptHandler(token, err, announce=not args.json)):
        if turns.TURN_SERVICE:
            execution = run_turn_sync(
                Turn(
                    scope=settings.scope(),
                    text=args.objective,
                    agent_id="default",
                    session_id=session_id,
                    session_revision=None,
                    keep=Keep.NOTHING if store is None else Keep.STORED,
                    tools=True,
                    denied_tools=frozenset(args.deny_tool),
                    agent_tools=None,
                    unknown_outcomes={},
                    memory=retriever is not None,
                    stream=args.stream,
                    limits=settings.limits(),
                    context=ObjectiveContext(
                        budget=settings.context_budget(),
                        max_output_tokens=settings.max_output_tokens,
                    ),
                    cancel=token,
                ),
                TurnParts(
                    provider=provider,
                    model=model,
                    prices=prices,
                    registry=registry,
                    own_tools=(),
                    policy=policy,
                    # Someone typed the command. The approver knows whether
                    # they are at a terminal, and declines if they aren't.
                    person=True,
                    approver=approver,
                    audit=audit,
                    audit_key=audit_key,
                    sessions=store,
                    in_memory_sessions=None,
                    knowledge=retriever,
                    spending=spending,
                    stop_check=stop_cli.stop_check(stop_file),
                    secrets=broker,
                    clean=clean,
                    effects=None,
                    events=events,
                ),
            ).execution
        else:
            narrowed = ExecutionPolicy(
                workspace=policy,
                user_id=settings.user_id,
                workspace_id=settings.workspace_id,
                agent_tools=None,
                tools=True,
                denied_tools=frozenset(args.deny_tool),
                own_tools=frozenset(),
                person=True,
            )
            runtime = AgentRuntime(
                provider=provider,
                registry=narrowed.offered(registry),
                policy=narrowed,
                approver=approver,
                audit=audit,
                audit_key=audit_key,
                model=model,
                limits=settings.limits(),
                events=events,
                prices=prices,
                stream=args.stream,
                context=ContextBuilder(
                    budget=settings.context_budget(), max_output_tokens=settings.max_output_tokens
                ),
                sessions=store,
                knowledge=retriever,
                spending=spending,
                stop_check=stop_cli.stop_check(stop_file),
                secrets=broker,
                clean_context=clean,
            )
            execution = runtime.run_sync(
                args.objective,
                session_id=session_id,
                user_id=settings.user_id,
                workspace_id=settings.workspace_id,
                cancel=token,
            )

    # Events a sink did not get (B08). Said on standard error whatever the
    # output is, and in the JSON summary. It changes nothing else: the run's
    # result and exit code are the run's. An exit code that made a wrapper
    # try again would run the tools a second time for a missing log line.
    lost = events.undelivered()
    for line in runlog_cli.loss_lines(lost, "this run", args.events_file):
        with contextlib.suppress(OSError, ValueError):
            print(
                terminal_safe(
                    f"warning: {line}. The run itself was not affected: its result stands, "
                    "and nothing was run again"
                ),
                file=err,
            )
    if args.json:
        usage = execution.usage_summary()
        del usage["model_calls"]  # reported next to iterations and tool_calls
        summary = {
            "execution_id": execution.id,
            "session_id": execution.session_id,
            "session_saved": execution.session_saved,
            "resumed_messages": execution.history_length,
            "knowledge_chunks": [chunk.ref for chunk in execution.knowledge],
            "state": execution.state.value,
            "result": execution.result,
            "error_code": execution.error_code,
            "error_message": execution.error_message,
            "cancelled_by": execution.cancel_source,
            "provider": execution.provider,
            "model": execution.model,
            "iterations": execution.iterations,
            "tool_calls": execution.tool_calls,
            "model_calls": execution.model_calls,
            "usage": usage,
            "cost": execution.cost_summary(),
            # Empty unless a sink (the console, --events-file) did not get
            # every event of the run. Each entry: sink, events, error.
            "events_undelivered": [entry.model_dump() for entry in lost],
        }
        print(json.dumps(summary, indent=2), file=out)
    else:
        if verbose:
            print(file=out)  # visually separate the event log from the answer
        _print_outcome(execution, out)
    if execution.succeeded:
        return EXIT_OK
    interrupted = execution.state is ExecutionState.CANCELLED and token.source == "interrupt"
    return EXIT_INTERRUPTED if interrupted else EXIT_EXECUTION_FAILED


class _SessionUnavailable(Exception):
    """The session this run was asked to use can't be used. A usage error."""


def _open_session(
    args: argparse.Namespace,
    settings: Settings,
    err: TextIO,
    *,
    announce: bool,
    clean: Callable[[str], str],
) -> tuple[SessionStore | None, str | None]:
    """The store and session this run uses, or ``(None, None)`` when it isn't saved.

    Saving is opt-in: a flag on this run, or VANTHOR_PERSIST_SESSIONS. The
    database is only opened, and so only created, when the run will save.
    """
    continuing = args.session is not None or args.resume
    if args.no_save or not (args.save or continuing or settings.persist_sessions):
        return None, None
    path, scope = settings.database_path(), settings.scope()
    missing = f"for {scope} in {path}"
    try:
        if continuing and not path.exists():
            # Don't create a database just to report that it is empty.
            raise _SessionUnavailable(
                f"no session {args.session} {missing}"
                if args.session is not None
                else f"no stored session to resume {missing}"
            )
        store = sessions_cli.open_store(path, clean=clean)
        session_id: str | None = None
        if args.session is not None:
            # A typo must not quietly start a new conversation. Another
            # scope's session is reported the same way as a missing one.
            if store.get_session(scope, args.session) is None:
                raise _SessionUnavailable(f"no session {args.session} {missing}")
            session_id = args.session
        elif args.resume:
            latest = store.list_sessions(scope, limit=1)
            if not latest:
                raise _SessionUnavailable(f"no stored session to resume {missing}")
            session_id = latest[0].id
    except StorageError as exc:
        raise _SessionUnavailable(exc.message) from exc
    if announce:
        # Said before the run, so nobody finds out afterwards that their
        # prompt was written to disk.
        print(terminal_safe(f"[SESSION] Saving this conversation to {path} ({scope})"), file=err)
    return store, session_id


def _open_background_run(
    settings: Settings, err: TextIO, *, announce: bool, agent_budget: bool = False
) -> RunParts:
    """What one background run is made of: the provider, and the workspace's
    controls, opened the way ``run`` opens them (ADR-0020).

    The same functions as an interactive run, so a background run can't be
    given a looser policy, a missing budget or no stop check by a second
    copy of the wiring drifting away from the first. Background runs have
    no foreground plugin input or command-line approval. The audit log is
    always on.
    """
    nothing = argparse.Namespace(approve=[], scenario=None, knowledge=None)
    try:
        # The local-only mark holds for work nobody watches too, with the
        # provider this run would really use (an agent's own, if it names
        # one): asked before a provider is built (ADR-0024, section 9.4).
        kept_local = locality.provider_refusal(settings)
    except StorageError as exc:
        raise RunUnavailable(exc.message) from exc
    if kept_local:
        raise RunUnavailable(kept_local)
    try:
        # Unattended work reads an endpoint's key from the environment only,
        # never from .env (ADR-0022, decision 123; ADR-0024, section 4.4).
        provider_config = endpoints_cli.provider_config(settings, dot_env=False)
        provider: ModelProvider
        if settings.provider == NoModel.name:
            # Keep stored Claude Code agents and assignments readable. There
            # is no fallback model, and nothing starts the CLI: the worker
            # refuses every task of such an agent before anything is called
            # (ADR-0030).
            provider, model = NoModel(), settings.model or ""
        else:
            provider, model = build_provider(provider_config), provider_config.resolved_model()
        prices = settings.prices()
        retriever = _open_knowledge(nothing, settings, err, announce=announce)
        registry, policy, audit, audit_key, broker, withheld = _open_security(
            nothing, settings, err, announce=announce, always_audit=True
        )
        spending = _open_spending(
            nothing,
            settings,
            prices,
            provider.name,
            model,
            err,
            announce=announce,
            agent_budget=agent_budget,
        )
    except ConfigurationError as exc:
        raise RunUnavailable(exc.message) from exc
    except _SessionUnavailable as exc:
        raise RunUnavailable(str(exc)) from exc
    if audit is None:  # pragma: no cover - always_audit opens it or raises
        raise RunUnavailable("the audit log could not be opened")
    return RunParts(
        provider=provider,
        model=model,
        prices=prices,
        registry=registry,
        policy=policy,
        audit=audit,
        audit_key=audit_key,
        broker=broker,
        spending=spending,
        knowledge=retriever,
        stored_text_secrets=secrets_cli.stored_text_secrets(
            settings, broker, endpoints_cli.key_values(provider_config)
        ),
        withheld_tools=withheld,
    )


def _open_chat_run(
    settings: Settings,
    err: TextIO,
    *,
    provider: ModelProvider | None = None,
    plugin_input: TextIO | None = None,
    announce: bool = True,
    memory: bool = True,
    tools: bool = True,
) -> RunParts:
    """What a turn of ``vanthor chat`` is made of (ADR-0024, section 14):
    the chat provider and the workspace's controls, opened by the functions
    ``run`` opens them with.

    A person typed the command, so an endpoint's key may come from ``.env``
    as for ``vanthor run``. The audit log is always on: the assistant has
    two tools that store and queue after a yes, and the log is where a yes
    is recorded. ``provider`` replaces the configured model (tests, and a
    caller that built one already): its key values are then not known here.
    """
    nothing = argparse.Namespace(approve=[], scenario=None, knowledge=None)
    try:
        kept_local = "" if provider is not None else locality.provider_refusal(settings)
        if kept_local:
            raise RunUnavailable(kept_local)
        endpoint_keys: frozenset[str] = frozenset()
        if provider is None:
            provider_config = endpoints_cli.provider_config(settings, dot_env=True)
            provider, model = build_provider(provider_config), provider_config.resolved_model()
            endpoint_keys = endpoints_cli.key_values(provider_config)
        else:
            model = settings.model or DEFAULT_MOCK_MODEL
        prices = settings.prices()
        retriever = _open_knowledge(nothing, settings, err, announce=announce) if memory else None
        registry, policy, audit, audit_key, broker, _withheld = _open_security(
            nothing,
            settings,
            err,
            announce=announce,
            always_audit=True,
            tools=tools,
            plugin_input=plugin_input,
        )
        spending = _open_spending(
            nothing, settings, prices, provider.name, model, err, announce=announce
        )
    except (ConfigurationError, StorageError) as exc:
        raise RunUnavailable(exc.message) from exc
    except _SessionUnavailable as exc:
        raise RunUnavailable(str(exc)) from exc
    if audit is None:  # pragma: no cover - always_audit opens it or raises
        raise RunUnavailable("the audit log could not be opened")
    return RunParts(
        provider=provider,
        model=model,
        prices=prices,
        registry=registry,
        policy=policy,
        audit=audit,
        audit_key=audit_key,
        broker=broker,
        spending=spending,
        knowledge=retriever,
        stored_text_secrets=secrets_cli.stored_text_secrets(settings, broker, endpoint_keys),
    )


def _open_security(
    args: argparse.Namespace,
    settings: Settings,
    err: TextIO,
    *,
    announce: bool,
    plugin_input: TextIO | None = None,
    always_audit: bool = False,
    tools: bool = True,
) -> tuple[
    ToolRegistry,
    WorkspacePermissionPolicy,
    AuditLog | None,
    bytes | None,
    EnvironmentSecretBroker | None,
    frozenset[str],
]:
    """The tools, the policy and the audit log of this run's workspace (ADR-0018).

    The last value names the tools of enabled plugins this run was not
    given (:func:`vanthor.cli.security.withheld_tools`): a worker fails a
    task whose agent names one, instead of running it without (ADR-0030,
    amendment).

    All three are decided here, before the model is called, from what a
    person configured. With no stored policy and no plugin this is the
    built-in registry and an allowlist, as before, and no database is opened.

    The audit log is used when the workspace has a stored policy, or when
    ``VANTHOR_AUDIT`` asks for it everywhere. It is opened here so that a log
    that can't be opened stops the run before it starts, instead of failing
    every tool call one by one. A background run is always audited
    (``always_audit``): nobody watched it, so the log is the only witness.
    """
    path, scope = settings.database_path(), settings.scope()
    try:
        loaded = security.load_policy(settings)
        if tools:
            # Workers never supply a foreground stream, even when started
            # from a terminal. Loading a plugin already executes its code.
            interactive = plugin_input is not None and is_interactive(plugin_input, err)
            registry, plugins = security.build_registry(
                settings, loaded.document, interactive=interactive, environ=os.environ
            )
            if announce and loaded.document.plugins and not interactive:
                print("[PLUGIN] Disabled outside interactive foreground commands", file=err)
        else:
            # Keep policy, audit and secret masking active without loading plugin code.
            registry, plugins = ToolRegistry(), ()
        audited = always_audit or loaded.stored is not None or settings.audit
        audit = security.open_store(path) if audited else None
        audit_key = security.open_argument_key(path) if audited else None
    except (StorageError, PluginError) as exc:
        raise _SessionUnavailable(security.error_text(exc)) from exc
    unknown = sorted(set(args.approve) - set(registry.names()))
    if unknown:
        # A pre-approval for a tool that doesn't exist here is a typo, or a
        # script written for another workspace. Saying nothing would leave
        # the person believing something was approved.
        raise _SessionUnavailable(
            f"--approve names {', '.join(unknown)}, which is not a tool in {scope} "
            "(see `vanthor tools`)"
        )
    if announce:
        for plugin in plugins:
            print(
                terminal_safe(
                    f"[PLUGIN] Loaded {plugin.name} {plugin.version} "
                    f"({len(plugin.tools)} tool(s)) for {scope}"
                ),
                file=err,
            )
        if plugins and settings.plugin_isolation == "in_process":
            print(
                "[PLUGIN] VANTHOR_PLUGIN_ISOLATION=in_process: plugin code runs inside "
                "VANTHOR's own process, with its API keys and no way to end a stuck tool",
                file=err,
            )
        if audit is not None:
            print(
                terminal_safe(f"[AUDIT] Recording security decisions in {path} ({scope})"),
                file=err,
            )
    policy = security.workspace_policy(settings, loaded.document)
    broker = secrets_cli.broker(settings, loaded.document)
    if announce and broker is not None:
        for row in secrets_cli.rows(loaded.document, os.environ):
            if not row["set"]:
                # Names only. Said before the run, so that a tool failing for
                # want of a secret is not a puzzle afterwards.
                why = (
                    "is not mapped"
                    if row["variable"] is None
                    else "has no value: its variable is not set"
                )
                print(
                    terminal_safe(f"[SECRETS] {row['plugin']}: secret {row['name']} {why}"),
                    file=err,
                )
    withheld = security.withheld_tools(loaded.document, registry) if tools else frozenset()
    return registry, policy, audit, audit_key, broker, withheld


def _open_spending(
    args: argparse.Namespace,
    settings: Settings,
    prices: PriceTable,
    provider_name: str,
    model: str,
    err: TextIO,
    *,
    announce: bool,
    agent_budget: bool = False,
) -> SpendingLedger | None:
    """The spending ledger this run is admitted by, or None (ADR-0018, slice 2).

    A workspace with a budget always uses it. Without a budget the ledger is
    only written with ``VANTHOR_RECORD_USAGE``, so a plain run still creates
    no file. A budget that can't be enforced for this run (no price for the
    model it would use) stops the run here, before it costs anything.

    ``agent_budget``: the run is a registered agent's, and that agent has a
    budget of its own (ADR-0020, slice 4). It is enforced by the same
    ledger, so the ledger is opened for it and the same rule about prices
    holds, whether or not the workspace has a budget.
    """
    path, scope = settings.database_path(), settings.scope()
    try:
        budgets = read_budgets(path, scope)
        if not budgets and not settings.record_usage and not agent_budget:
            return None
        models = budget_cli.priced_models(
            settings, scenario=bool(args.scenario), provider_name=provider_name, model=model
        )
        problem = budget_cli.budget_problem(budgets, prices, models, scope)
        if problem is None and agent_budget:
            missing = budget_cli.unpriced(prices, models)
            if missing:
                problem = (
                    f"the agent has a spending budget, and there is no price for "
                    f"{', '.join(missing)} in VANTHOR_PRICE_TABLE: a run whose cost can't be "
                    "computed is not started. Add a price (0 for a model that costs nothing)"
                )
        if problem is not None:
            raise _SessionUnavailable(problem)
        ledger = budget_cli.open_store(path)
    except (StorageError, ConfigurationError) as exc:
        raise _SessionUnavailable(exc.message) from exc
    if announce:
        what = (
            "Enforcing this workspace's budget"
            if budgets
            else "Enforcing the agent's budget"
            if agent_budget
            else "Recording usage"
        )
        print(terminal_safe(f"[BUDGET] {what} in {path} ({scope})"), file=err)
    return ledger


def _open_knowledge(
    args: argparse.Namespace, settings: Settings, err: TextIO, *, announce: bool
) -> Retriever | None:
    """The retriever this run uses, or None when it retrieves nothing.

    Retrieval is on by default and costs nothing until something is stored:
    with no database, or none of this scope's documents in it, there is no
    retriever, the database is not opened for writing, and the run is exactly
    what it was before knowledge existed. Storing a document with
    ``vanthor knowledge add`` is what opts a scope in.
    """
    enabled = settings.knowledge if args.knowledge is None else args.knowledge
    if not enabled:
        return None
    path, scope = settings.database_path(), settings.scope()
    try:
        if count_stored_documents(path, scope) == 0:
            if args.knowledge and announce:
                print(
                    terminal_safe(f"[KNOWLEDGE] Nothing is stored for {scope} in {path}"),
                    file=err,
                )
            return None
        retriever = knowledge_cli.build_retriever(settings, knowledge_cli.open_store(path))
    except (StorageError, ConfigurationError) as exc:
        raise _SessionUnavailable(exc.message) from exc
    if announce:
        # Said before the run: stored text is about to be shown to the model.
        semantic = (
            f", semantic search with {settings.embedding_model}" if settings.embedding_model else ""
        )
        print(
            terminal_safe(f"[KNOWLEDGE] Using stored knowledge in {path} ({scope}){semantic}"),
            file=err,
        )
    return retriever


def _print_outcome(execution: Execution, out: TextIO) -> None:
    # The answer is model output and the error message can quote a provider,
    # so both are untrusted text on their way to a terminal. An answer may
    # span lines and use tabs, and everything else that isn't printable is
    # replaced. ``--json`` is the way to get the text exactly as it was: JSON
    # escapes control characters instead of sending them.
    if execution.succeeded:
        print(f"VANTHOR: {terminal_safe(execution.result or '', keep='\n\t')}", file=out)
    else:
        print(
            terminal_safe(
                f"VANTHOR: execution {execution.state.value} "
                f"({execution.error_code}: {execution.error_message})"
            ),
            file=out,
        )


def entrypoint() -> None:  # pragma: no cover - thin console-script shim
    sys.exit(main())
