"""``vanthor agents``: registered agents and their task queue (ADR-0020).

An agent is a stored identity that work can be addressed to: a name, the
tools it may be shown, what was approved for it beforehand, the model that
answers it and the limits of each of its runs. A task is an objective in
that agent's queue. ``vanthor agents run-due`` (:mod:`vanthor.cli.worker`)
runs the tasks that are due, with nobody at the terminal.

Who can change any of this: a person, with these commands. No tool reads or
changes an agent or the queue, and model output is never an argument here.

* **Registering an agent authorizes work nobody will watch**, so it is
  confirmed: typed on a terminal, or ``--yes`` without one. So is changing an
  agent and enabling a disabled one. Disabling is not asked about.
* **Every change is written to the audit log** in the same transaction:
  the agent, its tools, what was approved beforehand, and the hash of its
  whole configuration.
* **An agent is never removed.** Its ID is its identity, and its tasks and
  runs name it. ``disable`` keeps anything of it from being claimed.
* **Nothing here creates a database except** ``create``.

An answer shown by ``task`` is model output and is printed as untrusted
text: control characters are removed, and a line break in it (or in the
objective) continues behind an indent, so stored text can't draw a line that
looks like one of this command's own. ``--json`` is the way to get it exactly
as it was stored.
"""

from __future__ import annotations

import argparse
import json
import re
from collections.abc import Collection
from datetime import UTC, datetime
from decimal import Decimal, InvalidOperation
from typing import TextIO

from pydantic import ValidationError

from vanthor.cli import budget as budget_cli
from vanthor.cli import effects as effects_cli
from vanthor.cli import prune, runlog, schedules, security, triggers, worker
from vanthor.cli import secrets as secrets_cli
from vanthor.cli.approval import confirm, confirm_in_person
from vanthor.cli.policy import SWITCHED_OFF_NOTE, known_tools, switched_off_tools, tool_origins
from vanthor.cli.worker import OpenRun, indented, open_store, read_schedule_store, read_store
from vanthor.config.settings import Settings
from vanthor.core.errors import ConfigurationError, PluginError, StorageError
from vanthor.gateway.accounting import format_money
from vanthor.gateway.factory import PROVIDER_NAMES_SHOWN, model_provider_name
from vanthor.memory.agents import (
    BUILTIN_ORIGIN,
    DEDUPE_KEY_PATTERN,
    DEFAULT_TREND_PERIODS,
    MAX_AMOUNT,
    MAX_AMOUNT_DECIMAL_PLACES,
    MAX_ATTEMPTS,
    MAX_CHAIN_DEPTH,
    MAX_DELEGATES,
    MAX_HAND_BACKS,
    MAX_TREND_PERIODS,
    MAX_WAIT_SECONDS,
    MIN_WAIT_SECONDS,
    TASK_STATUSES,
    TREND_PERIODS,
    AgentConfig,
    AgentMetrics,
    AgentRecord,
    AgentTrend,
    DedupeKeyPruned,
    RunRecord,
    TaskRecord,
    TaskStatus,
)
from vanthor.memory.conflicts import CONFLICT_WORDS
from vanthor.memory.delegated import Verification
from vanthor.memory.delegation import (
    DELEGATE_TOOL,
    MAX_DELEGATION_DEPTH,
    MAX_DELEGATIONS_PER_RUN,
    MAX_DELEGATIONS_PER_TASK,
    MAX_TREE_TASKS,
    TreeNode,
    authority_of,
    narrowed,
)
from vanthor.memory.proposals import MAX_PENDING_PROPOSALS, MAX_PROPOSAL_CHARS
from vanthor.memory.runlog import InvalidEvent, StoredEvent
from vanthor.memory.sqlite_agents import SQLiteAgentStore, has_agent_tables
from vanthor.memory.sqlite_runlog import has_run_log_table
from vanthor.memory.sqlite_schedules import has_schedule_table
from vanthor.memory.sqlite_usage import read_agent_periods
from vanthor.memory.usage import AgentAllowance, PeriodStatus
from vanthor.memory.verification import VERDICTS, checking_ceiling, for_checking
from vanthor.observability.events import terminal_safe

EXIT_OK, EXIT_FAILED, EXIT_USAGE = 0, 1, 2
NOT_REQUIRED = "not_required"
MAX_OBJECTIVE_SHOWN = 60
# Where a multi-line value continues: under its first line, right of every
# label and of the lines of the run list.
_CONTINUATION = " " * 14


class _UsageError(Exception):
    """What was typed can't be used. Nothing was changed."""


def add_parser(sub: argparse._SubParsersAction[argparse.ArgumentParser]) -> None:
    agents = sub.add_parser(
        "agents",
        help="registered agents, their task queue, and the worker that runs due tasks",
    )
    actions = agents.add_subparsers(dest="action", required=True)

    listing = actions.add_parser("list", help="the agents of this workspace")
    listing.add_argument("--json", action="store_true", help="print JSON")

    create = actions.add_parser(
        "create",
        help="register an agent (asks first). It gets only the tools named with --tool",
    )
    update = actions.add_parser("update", help="change an agent's configuration (asks first)")
    for parser in (create, update):
        parser.add_argument("agent", metavar="ID", help="the agent's name: its identity")
        _add_config_options(parser)
    update.add_argument("--no-tools", action="store_true", help="give the agent no tools")
    update.add_argument(
        "--no-delegates",
        action="store_true",
        help="let the agent delegate to nobody any more",
    )
    update.add_argument(
        "--no-wait-limit",
        action="store_true",
        help="let the agent's tasks wait for what they delegate until it is over, however "
        "long. Tasks that are already delegated keep the deadline they were given",
    )
    update.add_argument(
        "--no-verify",
        action="store_true",
        help="have nothing check what the agent's tasks delegate any more. A check that is "
        "already queued is cancelled in the same write, and the task that waits for it goes "
        "on with the answer shown as not checked",
    )
    update.add_argument(
        "--no-propose-knowledge",
        action="store_true",
        help="no longer store what the agent's tasks delegate as proposals for project "
        "knowledge. Proposals that already wait for a person stay until they are decided",
    )
    update.add_argument(
        "--no-approve", action="store_true", help="withdraw every approval given beforehand"
    )
    update.add_argument(
        "--no-budget",
        action="store_true",
        help="remove the agent's own day and month budgets. The workspace's still apply",
    )
    update.add_argument(
        "--several-at-a-time",
        action="store_true",
        help="let tasks of this agent run at once again (the opposite of --one-at-a-time)",
    )

    show = actions.add_parser("show", help="one agent: configuration, queue and metrics")
    show.add_argument("agent", metavar="ID")
    show.add_argument("--json", action="store_true", help="print JSON")

    enable = actions.add_parser("enable", help="let a disabled agent's tasks run again (asks)")
    disable = actions.add_parser(
        "disable", help="keep an agent's tasks from being claimed. They stay queued"
    )
    for parser in (enable, disable):
        parser.add_argument("agent", metavar="ID")
    for parser in (create, update, enable):
        parser.add_argument(
            "--yes",
            action="store_true",
            help="confirm without being asked (needed when there is no terminal)",
        )

    enqueue = actions.add_parser("enqueue", help="put a task in an agent's queue")
    enqueue.add_argument("agent", metavar="ID")
    enqueue.add_argument("objective", help="what the agent should accomplish")
    enqueue.add_argument(
        "--max-attempts",
        type=int,
        metavar="N",
        help="how many attempts this task may have (default: the agent's). More than 1 says "
        "that running it again after a failure or a crash is safe",
    )
    enqueue.add_argument(
        "--not-before",
        metavar="WHEN",
        help="don't run it before this moment: ISO 8601 with a time zone, "
        "for example 2026-11-27T06:00:00Z",
    )
    enqueue.add_argument(
        "--dedupe-key",
        metavar="KEY",
        help="queue it only if this agent never had a task with this key (letters, digits "
        "and . _ : -). For a command that may be run twice: the second time queues nothing "
        "and shows the task that is there",
    )
    enqueue.add_argument("--json", action="store_true", help="print JSON")

    tasks = actions.add_parser("tasks", help="the tasks in the queue, newest first")
    tasks.add_argument("--agent", metavar="ID", help="only this agent's")
    tasks.add_argument("--status", choices=TASK_STATUSES, help="only tasks in this status")
    tasks.add_argument("--limit", type=int, default=50, help="how many (default 50)")
    tasks.add_argument("--json", action="store_true", help="print JSON")

    task = actions.add_parser("task", help="one task: its state, its answer and its runs")
    task.add_argument("task", metavar="TASK_ID")
    task.add_argument("--json", action="store_true", help="print JSON")

    log = actions.add_parser(
        "log",
        help="what a task's runs did, from their stored events. A log to read, not the "
        "audit record: secrets were removed and long values cut before it was stored",
    )
    log.add_argument("task", metavar="TASK_ID")
    log.add_argument("--run", type=int, metavar="N", help="only this run of the task")
    log.add_argument("--json", action="store_true", help="print JSON")

    cancel = actions.add_parser("cancel", help="take a queued task out of the queue")
    cancel.add_argument("task", metavar="TASK_ID")
    cancel.add_argument(
        "--tree",
        action="store_true",
        help="also cancel every queued task below it in its delegation tree, in one write. "
        "TASK_ID may be over already. A task below that is running is not stopped: it is "
        "marked, and is cancelled instead of queued again if its run does not finish it, "
        "with what is queued below it",
    )
    retry = actions.add_parser(
        "retry",
        help="put a failed or cancelled task back in the queue, with one more attempt",
    )
    retry.add_argument("task", metavar="TASK_ID")
    retry.add_argument(
        "--effects-reviewed",
        action="store_true",
        help="for a task with a tool call whose outcome is not known (`agents task` shows "
        "them): say that you have looked at what the call may have changed. Asked again at "
        "a terminal, and recorded with your name",
    )

    history = actions.add_parser("history", help="the runs that were attempted, newest first")
    history.add_argument("--agent", metavar="ID", help="only this agent's")
    history.add_argument("--limit", type=int, default=50, help="how many (default 50)")
    history.add_argument("--json", action="store_true", help="print JSON")

    metrics = actions.add_parser(
        "metrics",
        help="what each agent's runs add up to, in all or period by period (--by)",
    )
    metrics.add_argument("--agent", metavar="ID", help="only this agent")
    metrics.add_argument(
        "--by",
        choices=TREND_PERIODS,
        help="show a trend: one line per UTC day, or per UTC week from Monday, with the "
        "runs that started in it",
    )
    metrics.add_argument(
        "--periods",
        type=int,
        metavar="N",
        help=f"with --by: how many days or weeks back, 1 to {MAX_TREND_PERIODS} "
        f"(default {DEFAULT_TREND_PERIODS})",
    )
    metrics.add_argument("--json", action="store_true", help="print JSON")

    tree = actions.add_parser(
        "tree",
        help="the delegation tree a task is part of: which task handed work to which agent",
    )
    tree.add_argument("task", metavar="TASK_ID")
    tree.add_argument("--json", action="store_true", help="print JSON")

    prune.add_parser(actions)
    schedules.add_parser(actions)
    triggers.add_parser(actions)
    worker.add_parser(actions)


def _add_config_options(parser: argparse.ArgumentParser) -> None:
    parser.add_argument("--description", help="one line about what the agent is for")
    parser.add_argument(
        "--instructions", help="standing instructions, added to the system prompt of every run"
    )
    parser.add_argument(
        "--provider",
        type=model_provider_name,
        metavar="PROVIDER",
        help=f"the provider that answers this agent: {PROVIDER_NAMES_SHOWN}",
    )
    parser.add_argument("--model", help="the model that answers this agent")
    parser.add_argument(
        "--tool",
        action="append",
        default=[],
        metavar="NAME",
        help="a tool the agent's runs are shown (repeatable). The workspace policy still "
        "decides every call",
    )
    parser.add_argument(
        "--approve",
        action="append",
        default=[],
        metavar="NAME",
        help="approve EVERY call of this tool by this agent beforehand, whatever its "
        "arguments (repeatable). In a background run nobody can be asked: a tool that needs "
        "approval and is not named here is declined",
    )
    parser.add_argument(
        "--delegate-to",
        action="append",
        default=[],
        metavar="AGENT",
        help="an agent this one's runs may hand a piece of work to (repeatable, at most "
        f"{MAX_DELEGATES}). The agent also needs the tool `{DELEGATE_TOOL}` (--tool), and "
        "the workspace policy decides every call. Delegated work never gets more than this "
        "agent has: the tools and approvals both have, the smaller of every limit, and "
        "this agent's budget",
    )
    parser.add_argument(
        "--wait-at-most",
        metavar="TIME",
        help="how long a task of this agent waits for a task it delegated, counted from the "
        "moment it was delegated: 30m, 2h or 1d (1 minute to 7 days). After that the task "
        "is run again and is shown that task as not finished, unless that task is still "
        "queued and could be started: then it is started first (a deadline is for work "
        "that is stuck or still running, not for work that only stands behind its parent "
        "in the queue). A task that completes past the deadline cancels the queued tasks "
        "it stopped waiting for. Without it, a task waits until everything it delegated "
        "is over",
    )
    parser.add_argument(
        "--verify-with",
        metavar="AGENT",
        help="an agent that checks what this one's tasks delegate. When a delegated task "
        "completes, the harness (no model) queues a task for AGENT: it is shown the request "
        "and the answer as data, has no tools, and gives a verdict (accepted, rejected or "
        "unsure). The delegating task waits for the check as it waits for the work, and its "
        "next run is shown the verdict beside the answer. A verdict changes nothing by "
        "itself. AGENT must be another agent than this one and than the one that did the "
        "work. The check is counted against this agent's budget and the tree's bounds",
    )
    parser.add_argument(
        "--propose-knowledge",
        action="store_true",
        default=None,
        help="when a task this agent delegated completes, the harness (no model) stores its "
        "answer as a PROPOSAL for this workspace's project knowledge. A proposal is "
        "retrieved by nobody: a person reads each one and accepts or rejects it "
        "(`vanthor knowledge proposals`). Only an accepted one is stored as knowledge, and "
        f"every later run of every agent here may then be shown it. At most "
        f"{MAX_PENDING_PROPOSALS} proposals wait at a time",
    )
    parser.add_argument("--max-iterations", type=int, help="model calls per run")
    parser.add_argument("--max-tool-calls", type=int, help="tool calls per run")
    parser.add_argument("--timeout", type=float, help="seconds per run")
    parser.add_argument("--max-total-tokens", type=int, help="tokens per run")
    parser.add_argument(
        "--max-cost", help="cost per run, in the price table's currency (needs prices)"
    )
    parser.add_argument(
        "--budget-day",
        metavar="AMOUNT",
        help="what all runs of this agent may cost together in one UTC day, in the price "
        "table's currency (needs prices). It only narrows the workspace's budget. An agent "
        "with nothing left is passed over, and its tasks wait",
    )
    parser.add_argument(
        "--budget-month",
        metavar="AMOUNT",
        help="the same, for one UTC month",
    )
    parser.add_argument(
        "--max-attempts",
        type=int,
        help=f"attempts per task, 1 to {MAX_ATTEMPTS} (default 1: a task whose run did not "
        "complete is not run again without a person)",
    )
    parser.add_argument(
        "--one-at-a-time",
        action="store_true",
        default=None,
        help="never run two tasks of this agent at once, however many workers there are",
    )


def run(
    args: argparse.Namespace,
    settings: Settings,
    out: TextIO,
    err: TextIO,
    stdin: TextIO,
    *,
    open_run: OpenRun,
    stop_reason: worker.StopReason,
) -> int:
    try:
        if args.action == "run-due":
            return worker.run_due(
                args, settings, out, err, open_run=open_run, stop_reason=stop_reason
            )
        if args.action == "work":
            return worker.work(args, settings, out, err, open_run=open_run, stop_reason=stop_reason)
        if args.action == "schedule":
            return schedules.run(args, settings, out, err, stdin)
        if args.action == "trigger":
            return triggers.run(args, settings, out, err, stdin)
        if args.action == "prune":
            return prune.run(args, settings, out, err, stdin)
        if args.action == "log":
            return _log(args, settings, out)
        if args.action == "tree":
            return _tree(args, settings, out)
        if args.action in {"create", "update"}:
            return _create_or_update(args, settings, out, err, stdin)
        if args.action in {"enable", "disable"}:
            return _set_status(args, settings, out, err, stdin)
        if args.action == "enqueue":
            return _enqueue(args, settings, out)
        if args.action in {"cancel", "retry"}:
            return _cancel_or_retry(args, settings, out, err, stdin)
        return _view(args, settings, out, err)
    except _UsageError as exc:
        print(terminal_safe(f"error: {exc}"), file=err)
        return EXIT_USAGE
    except (StorageError, PluginError, ConfigurationError) as exc:
        print(terminal_safe(f"error: {exc.message}"), file=err)
        return EXIT_FAILED


# ---------------------------------------------------------------- reading
def _store(settings: Settings) -> SQLiteAgentStore | None:
    """The store to look with, or None when there is nothing to read.

    Looking creates no database and migrates none: this store is opened for
    reading only, and reads an older database at the schema version it has
    (ADR-0020, section 11.7). It can't write. A command that changes
    something looks with this one, says what is wrong with what was typed,
    asks its question, and only then opens the store that writes
    (:func:`_writer`), which is what brings an older database up to date.
    """
    path = settings.database_path()
    return read_store(path) if has_agent_tables(path) else None


def _writer(settings: Settings) -> SQLiteAgentStore:
    """The store a change is written with. Opening it creates the database
    if there is none and brings an older one up to date, so it is opened
    after everything that can end the command without a change."""
    return open_store(settings.database_path())


def _agent(settings: Settings, agent_id: str) -> tuple[SQLiteAgentStore, AgentRecord]:
    store = _store(settings)
    agent = None if store is None else store.get_agent(settings.scope(), agent_id)
    if store is None or agent is None:
        raise StorageError(f"there is no agent {agent_id} for {settings.scope()}")
    return store, agent


def _view(args: argparse.Namespace, settings: Settings, out: TextIO, err: TextIO) -> int:
    store, scope = _store(settings), settings.scope()
    if args.action == "list":
        agents = () if store is None else store.list_agents(scope)
        counts = {m.agent_id: m for m in (() if store is None else store.metrics(scope))}
        if args.json:
            print(
                json.dumps({"agents": [_agent_json(agent) for agent in agents]}, indent=2), file=out
            )
            return EXIT_OK
        print(terminal_safe(f"Agents for {scope}:"), file=out)
        if not agents:
            print("  (none: `vanthor agents create ID --tool NAME` registers one)", file=out)
        for agent in agents:
            queued = dict(counts[agent.id].tasks).get("queued", 0) if agent.id in counts else 0
            line = (
                f"  {agent.id:<24} {agent.status:<9} {queued:>4} queued  "
                f"tools: {', '.join(agent.config.tools) or 'none'}  {agent.config.description}"
            )
            print(terminal_safe(line.rstrip()), file=out)
        return EXIT_OK
    if args.action == "show":
        found, agent = _agent(settings, args.agent)
        (metrics,) = found.metrics(scope, agent_id=agent.id)
        budget = _budget_state(settings, agent)
        if args.json:
            shown = {
                **_agent_json(agent),
                "budget": [_period_json(period) for period in budget],
                "metrics": _metrics_json(metrics),
            }
            print(json.dumps(shown, indent=2), file=out)
            return EXIT_OK
        for line in _agent_lines(agent.id, agent.config, agent.status):
            print(terminal_safe(line), file=out)
        for period in budget:
            print(terminal_safe(_period_line(period)), file=out)
        for line in _metrics_lines(metrics):
            print(terminal_safe(line), file=out)
        return EXIT_OK
    if args.action == "task":
        task = None if store is None else store.get_task(scope, args.task)
        if store is None or task is None:
            raise StorageError(f"there is no task {args.task} for {scope}")
        runs = store.list_runs(scope, task_id=task.id, limit=100)
        # The tool calls of its runs whose outcome is not known (ADR-0031).
        effects = effects_cli.read_effects(settings.database_path(), scope, task.id)
        calls = effects_cli.lines(effects)
        delegations = worker.read_delegations(settings.database_path())
        # A look shows what is there. A delegation row that can't be read
        # is said to be that, with the task it belongs to still shown: the
        # row a person is looking for is likely that one.
        unreadable = ""
        try:
            origin = delegations.delegation_of(scope, task.id)
        except StorageError as exc:
            origin, unreadable = None, exc.message
        children = delegations.results_for(scope, task.id)
        # The same for the row of the task that checks this one's answer:
        # the task is shown, and its check is said to be unreadable.
        bad_check = ""
        checked = own_verdict = None
        try:
            checked = delegations.verification_of(scope, task.id)
            if origin is not None and origin.verifies:
                own_verdict = delegations.verification_of(scope, origin.verifies)
        except StorageError as exc:
            bad_check = exc.message
        if args.json:
            shown = {
                **_task_json(task, full=True),
                "runs": [_run_json(run) for run in runs],
                "delegated_by": (
                    ({"unreadable": True, "message": unreadable} if unreadable else None)
                    if origin is None
                    else {
                        "task": origin.parent_task_id,
                        "agent": origin.parent_agent_id,
                        "run": origin.parent_run,
                        "depth": origin.depth,
                        "root_task": origin.root_task_id,
                        "payer": origin.payer_agent_id,
                        "wait_until": _iso(origin.wait_until),
                        # Only for a task that checks another's answer
                        # (section 17): delegated work is shown as before.
                        **({"verifies": origin.verifies} if origin.verifies else {}),
                    }
                ),
                "delegated": [
                    {
                        "task": child.task_id,
                        "agent": child.agent_id,
                        "run": child.parent_run,
                        "status": child.status,
                        **(
                            {}
                            if child.verification is None
                            else {"verification": _verification_json(child.verification)}
                        ),
                        # Only for answers that were given to the same
                        # request and do not agree (section 18).
                        **(
                            {
                                "conflict": {
                                    "group": child.conflict,
                                    "kind": child.conflict_kind,
                                }
                            }
                            if child.conflict
                            else {}
                        ),
                    }
                    for child in children
                ],
                # The check of this task's own answer, and for a task that
                # is a check, the verdict it gave (section 17).
                "verification": _verification_json(checked),
                "verdict": _verification_json(own_verdict),
                # Tool calls of its runs that ended without an answer, or
                # never ended (ADR-0031). ``reviewed``: a person said they
                # had looked. Empty for a task that has none.
                "effects_unknown": [
                    {
                        "run": effect.run,
                        "tool": effect.tool,
                        "plugin": effect.plugin or None,
                        "started_at": _iso(effect.started_at),
                        "code": effect.code or None,
                        "repeat_safe": effect.repeat_safe,
                        "reviewed": effect.reviewed_at is not None,
                        "reviewed_by": effect.reviewed_by or None,
                    }
                    for effect in effects
                    if effect.unknown
                ],
                # Only when the row of a check can't be read.
                **({"check_unreadable": bad_check} if bad_check else {}),
            }
            print(json.dumps(shown, indent=2), file=out)
            return EXIT_OK
        _print_task(task, runs, out)
        for line in calls:
            print(terminal_safe(f"  tool call:  {line}"), file=out)
        if any(effect.unresolved for effect in effects):
            print(
                terminal_safe(
                    "              What such a call changed is not known, and the task is not "
                    "tried again by itself. After looking: `vanthor agents retry "
                    f"{task.id} --effects-reviewed`"
                ),
                file=out,
            )
        if origin is not None:
            print(
                terminal_safe(
                    (
                        f"  checks:     the answer of task {origin.verifies}, for task "
                        f"{origin.parent_task_id} (agent {origin.parent_agent_id}). Queued by "
                        "the harness, runs with no tools. Verdict: "
                        f"{_verdict_text(own_verdict)}. Counted against the budget of agent "
                        if origin.verifies
                        else f"  delegated by: run {origin.parent_run} of task "
                        f"{origin.parent_task_id} (agent {origin.parent_agent_id}), "
                        f"{origin.depth} of at most {MAX_DELEGATION_DEPTH} deep. Counted "
                        "against the budget of agent "
                    )
                    + f"{origin.payer_agent_id}"
                    + (
                        ""
                        if origin.payer_agent_id == task.agent_id
                        else f", and against agent {task.agent_id}'s own if it has one"
                    )
                    + (
                        ""
                        if origin.wait_until is None
                        else f". Waited for until {_stamp(origin.wait_until)} UTC"
                    )
                ),
                file=out,
            )
        for child in children:
            print(
                terminal_safe(
                    f"  delegated:  task {child.task_id} to agent {child.agent_id}, by run "
                    f"{child.parent_run}: {child.status}"
                    + (
                        ""
                        if child.verification is None
                        else f". Checked by agent {child.verification.agent_id} (task "
                        f"{child.verification.task_id}): {_verdict_text(child.verification)}"
                    )
                    + _conflict_text(child.conflict, child.conflict_kind)
                ),
                file=out,
            )
        if any(child.conflict for child in children):
            print(f"  {CONFLICT_LEGEND}", file=out)
        if checked is not None:
            print(
                terminal_safe(
                    f"  checked by: agent {checked.agent_id} (task {checked.task_id}): "
                    f"{_verdict_text(checked)}. A verdict is an opinion, and changed nothing"
                ),
                file=out,
            )
        if bad_check:
            print(
                terminal_safe(f"  checked by: not known: its check can't be read ({bad_check})"),
                file=out,
            )
        if unreadable:
            print(
                terminal_safe(
                    f"  delegated by: not known: {unreadable}. A worker fails this task "
                    f"({worker.INVALID_DELEGATION}) instead of running it"
                ),
                file=out,
            )
        if origin is not None or children or unreadable:
            print(terminal_safe(f"  `vanthor agents tree {task.id}` shows the tree"), file=out)
        return EXIT_OK
    if not 1 <= getattr(args, "limit", 1) <= 1000:
        raise _UsageError("--limit must be between 1 and 1000")
    if args.action == "tasks":
        status: TaskStatus | None = args.status
        tasks = (
            ()
            if store is None
            else store.list_tasks(scope, status=status, agent_id=args.agent, limit=args.limit)
        )
        if args.json:
            print(json.dumps({"tasks": [_task_json(task) for task in tasks]}, indent=2), file=out)
            return EXIT_OK
        if not tasks:
            print(terminal_safe(f"No tasks for {scope}."), file=out)
        for task in tasks:
            print(terminal_safe(_task_line(task)), file=out)
        return EXIT_OK
    if args.action == "history":
        runs = (
            () if store is None else store.list_runs(scope, agent_id=args.agent, limit=args.limit)
        )
        if args.json:
            print(json.dumps({"runs": [_run_json(run) for run in runs]}, indent=2), file=out)
            return EXIT_OK
        if not runs:
            print(terminal_safe(f"No runs for {scope}."), file=out)
        for run in runs:
            print(terminal_safe(_run_line(run)), file=out)
        return EXIT_OK
    if args.periods is not None and args.by is None:
        raise _UsageError("--periods goes with --by day or --by week")
    periods = DEFAULT_TREND_PERIODS if args.periods is None else args.periods
    if not 1 <= periods <= MAX_TREND_PERIODS:
        raise _UsageError(f"--periods must be between 1 and {MAX_TREND_PERIODS}")
    all_metrics = () if store is None else store.metrics(scope, agent_id=args.agent)
    if args.agent is not None and not all_metrics:
        raise StorageError(f"there is no agent {args.agent} for {scope}")
    if args.by is not None:
        trends = (
            ()
            if store is None
            else store.trends(scope, by=args.by, periods=periods, agent_id=args.agent)
        )
        if args.json:
            shown_trends = {"by": args.by, "agents": [_trend_json(trend) for trend in trends]}
            print(json.dumps(shown_trends, indent=2), file=out)
            return EXIT_OK
        if not trends:
            print(terminal_safe(f"No agents for {scope}."), file=out)
        for trend in trends:
            for line in _trend_lines(trend):
                print(terminal_safe(line), file=out)
        return EXIT_OK
    if args.json:
        shown_metrics = {"agents": [_metrics_json(metrics) for metrics in all_metrics]}
        print(json.dumps(shown_metrics, indent=2), file=out)
        return EXIT_OK
    if not all_metrics:
        print(terminal_safe(f"No agents for {scope}."), file=out)
    for metrics in all_metrics:
        print(terminal_safe(f"{metrics.agent_id}:"), file=out)
        for line in _metrics_lines(metrics):
            print(terminal_safe(line), file=out)
    return EXIT_OK


def _tree(args: argparse.Namespace, settings: Settings, out: TextIO) -> int:
    """``agents tree``: the delegation tree a task is part of (ADR-0021).

    Reads only. It shows which task handed work to which agent, by which of
    its runs, and how each stands. No objective and no answer: those are in
    ``agents task``, and what happened in a run is in ``agents log``. Like
    the log, this is a view of rows that can be changed and removed, and
    nothing may be concluded from it about what was *allowed*: the audit
    log has a ``task.enqueued`` record for every task shown here.
    """
    store, scope = _store(settings), settings.scope()
    nodes = (
        ()
        if store is None
        else worker.read_delegations(settings.database_path()).tree(scope, args.task)
    )
    if not nodes:
        raise StorageError(f"there is no task {args.task} for {scope}")
    if args.json:
        shown = {
            "root": nodes[0].task_id,
            "audit_record": False,
            "bounds": {
                "depth": MAX_DELEGATION_DEPTH,
                "per_run": MAX_DELEGATIONS_PER_RUN,
                "per_task": MAX_DELEGATIONS_PER_TASK,
                "tasks": MAX_TREE_TASKS,
            },
            # How many groups of answers do not agree. The harness marks
            # them and resolves none.
            "conflicts": len({node.conflict for node in nodes if node.conflict}),
            "tasks": [
                {
                    "task": node.task_id,
                    "agent": node.agent_id or None,
                    "status": node.status,
                    "waiting": node.waiting,
                    "run_count": node.runs,
                    "delegated_by_task": node.parent_task_id or None,
                    "delegated_by_run": node.parent_run or None,
                    "depth": node.depth,
                    "unreadable": node.unreadable,
                    "error_code": node.error_code or None,
                    "wait_until": _iso(node.wait_until),
                    # For a task that checks another's answer (section 17):
                    # the task it checks and the verdict the harness read.
                    "verifies": node.verifies or None,
                    "verdict": node.verdict or None,
                    "verdict_parsed": node.verdict_parsed if node.verdict else None,
                    # For answers of one task's children that were given to
                    # the same request and do not agree (section 18): the
                    # number those tasks share, and how they differ.
                    "conflict": (
                        {"group": node.conflict, "kind": node.conflict_kind}
                        if node.conflict
                        else None
                    ),
                    "created_at": _iso(node.created_at),
                    "finished_at": _iso(node.finished_at),
                }
                for node in nodes
            ],
        }
        print(json.dumps(shown, indent=2), file=out)
        return EXIT_OK
    print(
        terminal_safe(
            f"Delegation tree of task {nodes[0].task_id} for {scope}: {len(nodes)} task(s), "
            f"at most {MAX_TREE_TASKS}"
        ),
        file=out,
    )
    print(
        "  (a view to read, not the audit record: `vanthor audit list` has a record for "
        "every task here)",
        file=out,
    )
    children: dict[str, list[TreeNode]] = {}
    for node in nodes[1:]:
        children.setdefault(node.parent_task_id, []).append(node)

    def line(node: TreeNode) -> str:
        state: str = node.status
        if node.waiting:
            state += ", waits for what it delegated"
        elif node.error_code and node.status != "completed":
            state += f" ({node.error_code})"
        by = f"  <- run {node.parent_run} of {node.parent_task_id}" if node.parent_task_id else ""
        if node.verifies:
            # Queued by the harness, for the task that waits for the work.
            verdict = node.verdict or "no verdict"
            if node.verdict and not node.verdict_parsed:
                verdict += " (no verdict could be read)"
            by = f"  <- checks {node.verifies} for {node.parent_task_id}: {verdict}"
        if node.unreadable:
            by += "  (its stored delegation can't be read: where it hangs is a guess)"
        if node.wait_until is not None and node.status in {"queued", "running"}:
            by += f"  (waited for until {_stamp(node.wait_until)} UTC)"
        by += _conflict_text(node.conflict, node.conflict_kind, lead="  ! ")
        marker = "*" if node.task_id == args.task else " "
        return (
            f"{marker} {'  ' * node.depth}{node.task_id}  {node.agent_id or '?'}  {state}  "
            f"{node.runs} run(s){by}"
        )

    # Depth first, each task once: a stored row that points back up is
    # shown where it is first met and never followed twice.
    shown_ids: set[str] = set()
    pending = [nodes[0]]
    while pending:
        node = pending.pop()
        if node.task_id in shown_ids:
            continue
        shown_ids.add(node.task_id)
        print(terminal_safe(line(node)), file=out)
        pending.extend(reversed(children.get(node.task_id, [])))
    for node in nodes[1:]:
        if node.task_id not in shown_ids:
            # Its parent is not among this tree's rows. Shown all the same.
            print(terminal_safe(line(node)), file=out)
    if any(node.conflict for node in nodes):
        print(f"  ! {CONFLICT_LEGEND}", file=out)
    print(
        "  `vanthor agents task ID` shows one task with its answer, `vanthor agents log ID` "
        "what happened in its runs.",
        file=out,
    )
    return EXIT_OK


def _log(args: argparse.Namespace, settings: Settings, out: TextIO) -> int:
    """``agents log``: the stored events of a task's runs, oldest first.

    Every line of it is text a model, a tool or a provider had a hand in,
    stored and now on its way to a terminal: it goes through the same
    sanitizer and the same continuation mark as a stored answer. A row that
    can't be read is shown as that, and the rows around it are still shown.
    """
    store, scope, path = _store(settings), settings.scope(), settings.database_path()
    task = None if store is None else store.get_task(scope, args.task)
    if store is None or task is None:
        raise StorageError(f"there is no task {args.task} for {scope}")
    if args.run is not None and not 1 <= args.run <= max(task.runs, 1):
        raise _UsageError(f"task {task.id} has {task.runs} run(s): --run must be one of them")
    events = (
        runlog.read_log(path).list_events(scope, task.id, run=args.run)
        if has_run_log_table(path)
        else ()
    )
    runs = sorted({event.run for event in events})
    if args.json:
        shown = {
            "task": task.id,
            "agent": task.agent_id,
            "status": task.status,
            "audit_record": False,
            "runs": [
                {
                    "run": run,
                    "events": [_event_json(event) for event in events if event.run == run],
                }
                for run in runs
            ],
        }
        print(json.dumps(shown, indent=2), file=out)
        return EXIT_OK
    print(terminal_safe(f"Task {task.id} for agent {task.agent_id}: {task.status}"), file=out)
    print(
        "  The stored events of its runs. A log to read, not the audit record (`vanthor audit "
        "list` is that): secrets were removed and long values were cut before it was stored.",
        file=out,
    )
    if not events:
        print(
            "  (no stored events: none were stored, or `vanthor agents prune` removed them)",
            file=out,
        )
    for run in runs:
        print(f"  run {run}:", file=out)
        for event in (event for event in events if event.run == run):
            if isinstance(event, InvalidEvent):
                print(f"    #{event.seq:<4} (a stored row that can't be read)", file=out)
                continue
            line = f"{_stamp(event.at)}  {runlog.event_line(event)}"
            print(f"    {indented(line, _CONTINUATION)}", file=out)
    return EXIT_OK


def _event_json(event: StoredEvent | InvalidEvent) -> dict[str, object]:
    if isinstance(event, InvalidEvent):
        return {"seq": event.seq, "valid": False}
    return {
        "seq": event.seq,
        "valid": True,
        "at": _iso(event.at),
        "type": event.type,
        "cut": event.cut,
        "data": event.data,
    }


# ---------------------------------------------------------------- changes
def _config(args: argparse.Namespace, base: AgentConfig) -> AgentConfig:
    """``base`` with what was typed. An option that was not given keeps its value."""
    changes: dict[str, object] = {}
    for option in (
        "description",
        "instructions",
        "provider",
        "model",
        "max_iterations",
        "max_tool_calls",
        "max_total_tokens",
        "max_attempts",
    ):
        value = getattr(args, option)
        if value is not None:
            changes[option] = value
    if args.timeout is not None:
        changes["timeout_seconds"] = args.timeout
    if getattr(args, "several_at_a_time", False):
        if args.one_at_a_time:
            raise _UsageError("--one-at-a-time and --several-at-a-time can't both be given")
        changes["one_at_a_time"] = False
    elif args.one_at_a_time:
        changes["one_at_a_time"] = True
    if args.max_cost is not None:
        changes["max_cost"] = _amount(args.max_cost, "--max-cost", "0.25")
    removing = getattr(args, "no_budget", False)
    if removing:
        changes["budget_day"] = changes["budget_month"] = None
    for option, field in (("budget_day", "--budget-day"), ("budget_month", "--budget-month")):
        value = getattr(args, option)
        if value is None:
            continue
        if removing:
            raise _UsageError(f"--no-budget and {field} can't both be given")
        changes[option] = _amount(value, field, "0.50")
    if getattr(args, "no_delegates", False):
        if args.delegate_to:
            raise _UsageError("--no-delegates and --delegate-to can't both be given")
        changes["delegates"] = ()
    elif args.delegate_to:
        changes["delegates"] = tuple(dict.fromkeys(args.delegate_to))
    if getattr(args, "no_wait_limit", False):
        if args.wait_at_most is not None:
            raise _UsageError("--no-wait-limit and --wait-at-most can't both be given")
        changes["wait_at_most_seconds"] = None
    elif args.wait_at_most is not None:
        changes["wait_at_most_seconds"] = _wait_seconds(args.wait_at_most)
    if getattr(args, "no_verify", False):
        if args.verify_with is not None:
            raise _UsageError("--no-verify and --verify-with can't both be given")
        changes["verify_with"] = None
    elif args.verify_with is not None:
        changes["verify_with"] = args.verify_with
    if getattr(args, "no_propose_knowledge", False):
        if args.propose_knowledge:
            raise _UsageError("--no-propose-knowledge and --propose-knowledge can't both be given")
        changes["propose_knowledge"] = False
    elif args.propose_knowledge:
        changes["propose_knowledge"] = True
    if getattr(args, "no_tools", False):
        changes["tools"] = ()
    elif args.tool:
        changes["tools"] = tuple(dict.fromkeys(args.tool))
    # Approvals named now are approvals of the tools as they are now: their
    # origins are filled in by the caller, which knows the workspace's tools.
    if getattr(args, "no_approve", False):
        changes["preapproved"], changes["preapproved_from"] = (), {}
    elif args.approve:
        changes["preapproved"] = tuple(dict.fromkeys(args.approve))
        changes["preapproved_from"] = {}
    try:
        return AgentConfig.model_validate({**base.model_dump(), **changes})
    except ValidationError as exc:
        problems = "; ".join(
            f"{'.'.join(str(part) for part in error['loc'])}: {error['msg']}".lstrip(": ")
            for error in exc.errors()
        )
        raise _UsageError(f"this is not a configuration an agent can have: {problems}") from exc


def _confirmed(question: str, args: argparse.Namespace, stdin: TextIO, err: TextIO) -> str | None:
    """How the change was confirmed, or None (after saying so) when it wasn't."""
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


def _create_or_update(
    args: argparse.Namespace, settings: Settings, out: TextIO, err: TextIO, stdin: TextIO
) -> int:
    scope, creating = settings.scope(), args.action == "create"
    existing: AgentRecord | None = None
    if creating:
        store = _store(settings)
        if store is not None and store.get_agent(scope, args.agent) is not None:
            raise StorageError(
                f"there already is an agent {args.agent} for {scope}: "
                f"`vanthor agents update {args.agent}` changes it"
            )
        # The limits a run has today, written down: from now on they are the
        # agent's, whatever the environment of the thing that starts it says.
        base = AgentConfig(
            max_iterations=settings.max_iterations,
            max_tool_calls=settings.max_tool_calls,
            timeout_seconds=settings.timeout_seconds,
            max_total_tokens=settings.max_total_tokens,
            max_cost=settings.max_cost,
        )
    else:
        _found, existing = _agent(settings, args.agent)
        base = existing.config
    config = _config(args, base)
    document = security.load_policy(settings).document
    if args.approve and not getattr(args, "no_approve", False):
        # Stored with the approval: which tool was meant, not only its name.
        origins = tool_origins(document)
        config = config.model_copy(
            update={
                "preapproved_from": {
                    tool: origins[tool] for tool in config.preapproved if tool in origins
                }
            }
        )
    if existing is not None and config == existing.config:
        print(
            terminal_safe(f"Nothing to change: agent {args.agent} is already like that."), file=out
        )
        return EXIT_OK
    known = known_tools(settings, document)
    # A file tool of an engineering assignment, where Forge's runs are
    # switched off (ADR-0022, section 17.11, L6). One the agent already
    # has is kept and does nothing here, so that its other settings can be
    # changed. One it is being given is refused, with the reason.
    dormant = switched_off_tools(settings)
    held = set() if existing is None else set(existing.config.tools) & dormant
    given = sorted(set(config.tools) & dormant - held)
    if given:
        raise _UsageError(f"{', '.join(given)} {SWITCHED_OFF_NOTE}: nothing was changed")
    unknown = sorted(set(config.tools) - set(known) - held)
    if unknown:
        raise _UsageError(
            f"{', '.join(unknown)} is not a tool of {scope} (see `vanthor tools`): "
            "an agent can only be given tools that exist here"
        )
    delegation_lines = [
        *_delegation_lines(settings, args.agent, config),
        *_verification_lines(settings, args.agent, config),
        *_proposal_lines(config),
    ]
    for line in _agent_lines(args.agent, config):
        print(terminal_safe(line), file=err)
    for line in delegation_lines:
        print(terminal_safe(line), file=err)
    if config.max_cost is not None and settings.price_table is None:
        print(
            "  note: a cost limit needs prices. Without VANTHOR_PRICE_TABLE where the worker "
            "runs, every run of this agent ends as cost_unknown after its first model call.",
            file=err,
        )
    if (config.budget_day, config.budget_month) != (None, None) and settings.price_table is None:
        print(
            "  note: a budget needs prices. Without VANTHOR_PRICE_TABLE where the worker runs, "
            "and a price in it for every model that may answer, no task of this agent is "
            "started.",
            file=err,
        )
    if (config.budget_day, config.budget_month) != (None, None) and config.max_cost is None:
        # Said where the budget is set, because it is felt later, and the
        # same thing `budget set` says about a workspace's budget.
        print(
            "  note: this agent has no cost limit per run (--max-cost), so each of its runs "
            "reserves all its budget has left. Its tasks then run one after the other, and a "
            "run that was killed holds the budget until its reservation is released "
            "(`vanthor budget show`, `vanthor budget release`).",
            file=err,
        )
    if not creating:
        # What already queues work for this agent by itself runs with what
        # is being confirmed here: other tools, other approvals.
        for line in _queuing_by_itself(settings, args.agent):
            print(terminal_safe(line), file=err)
    question = (
        f"Register agent {args.agent} for {scope}? Tasks queued for it run with nobody watching."
        if creating
        else f"Change agent {args.agent} for {scope} to this?"
    )
    method = _confirmed(question, args, stdin, err)
    if method is None:
        return EXIT_FAILED
    target = _writer(settings)
    if existing is None:
        target.create_agent(scope, args.agent, config, actor=security.actor(), confirmation=method)
        print(terminal_safe(f"Registered agent {args.agent} for {scope}."), file=out)
        print(
            terminal_safe(
                f'  `vanthor agents enqueue {args.agent} "..."` queues a task, and '
                "`vanthor agents run-due` runs what is due."
            ),
            file=out,
        )
    else:
        target.update_agent(
            scope,
            args.agent,
            expected_revision=existing.revision,
            config=config,
            actor=security.actor(),
            confirmation=method,
        )
        print(terminal_safe(f"Changed agent {args.agent} for {scope}."), file=out)
    return EXIT_OK


def _set_status(
    args: argparse.Namespace, settings: Settings, out: TextIO, err: TextIO, stdin: TextIO
) -> int:
    scope = settings.scope()
    _reader, agent = _agent(settings, args.agent)
    wanted = "enabled" if args.action == "enable" else "disabled"
    if agent.status == wanted:
        print(terminal_safe(f"Nothing to change: agent {agent.id} is already {wanted}."), file=out)
        return EXIT_OK
    method = NOT_REQUIRED
    if wanted == "enabled":
        # Enabling an agent also lets its schedules fire again, and one
        # whose moment came while the agent was off queues a task the next
        # time a worker looks. That is work this answer authorizes, so it is
        # named before the question. So is everything else that queues work
        # for this agent by itself: its other enabled schedules, and the
        # enabled triggers that name it as their target.
        owed = _owed_schedules(settings, agent.id)
        for line in _queuing_by_itself(settings, agent.id, owed=owed):
            print(terminal_safe(line), file=err)
        confirmed = _confirmed(
            f"Enable agent {agent.id} for {scope}? Its queued tasks will run with nobody "
            "watching"
            + (
                f", and the {len(owed)} schedule(s) above that are due each queue a task the "
                "next time a worker looks."
                if owed
                else "."
            ),
            args,
            stdin,
            err,
        )
        if confirmed is None:
            return EXIT_FAILED
        method = confirmed
    _writer(settings).update_agent(
        scope,
        agent.id,
        expected_revision=agent.revision,
        status="enabled" if wanted == "enabled" else "disabled",
        actor=security.actor(),
        confirmation=method,
    )
    after = (
        "Its queued tasks can be claimed again."
        if wanted == "enabled"
        else "Its tasks stay queued and are not claimed. A run that is going on is not "
        "stopped by this: `vanthor stop` does that."
    )
    print(terminal_safe(f"Agent {agent.id} is {wanted}. {after}"), file=out)
    return EXIT_OK


def _owed_schedules(settings: Settings, agent_id: str) -> list[str]:
    """The IDs of the agent's enabled schedules that queue a task at a
    worker's next look. Reads only, and creates no table."""
    path = settings.database_path()
    if not has_schedule_table(path):
        return []
    due = read_schedule_store(path).due_now(settings.scope(), agent_id=agent_id)
    return [schedule.id for schedule in due]


def _queuing_by_itself(
    settings: Settings, agent_id: str, *, owed: Collection[str] = ()
) -> list[str]:
    """One line for everything enabled that queues a task for the agent with
    nobody asking: its schedules, and the triggers whose target it is.

    Shown before the question of ``enable`` and ``update``. Enabling an
    agent, or giving it other tools, decides what all of these run with, so
    a person is shown them and not left to remember them. A schedule named
    in ``owed`` is due: its task is queued the next time a worker looks.
    Reads only.
    """
    store = _store(settings)
    delegating = sorted(
        agent.id
        for agent in (() if store is None else store.list_agents(settings.scope()))
        if agent_id in agent.config.delegates and agent.status == "enabled"
    )
    checking = sorted(
        agent.id
        for agent in (() if store is None else store.list_agents(settings.scope()))
        if agent.config.verify_with == agent_id and agent.status == "enabled"
    )
    return [
        *schedules.queuing_for(settings, agent_id, owed=owed),
        *triggers.queuing_for(settings, agent_id),
        *(
            [
                f"  agents whose delegated work it checks: {', '.join(checking)} (a check "
                "has no tools, whatever this agent is given)"
            ]
            if checking
            else []
        ),
        *(
            [
                f"  agents whose runs may delegate work to it: {', '.join(delegating)} "
                "(delegated work gets no more than the delegating agent has)"
            ]
            if delegating
            else []
        ),
    ]


def _enqueue(args: argparse.Namespace, settings: Settings, out: TextIO) -> int:
    scope = settings.scope()
    _reader, agent = _agent(settings, args.agent)
    available: datetime | None = None
    if args.not_before is not None:
        try:
            available = datetime.fromisoformat(args.not_before)
            if available.tzinfo is not None:
                # A moment at the edge of the calendar can be written with
                # an offset and still have no UTC form (year 10000).
                available = available.astimezone(UTC)
        except (ValueError, OverflowError):
            available = None
        if available is None or available.tzinfo is None:
            raise _UsageError(
                "--not-before must be a date and time with a time zone, "
                "for example 2026-11-27T06:00:00Z"
            )
    if args.max_attempts is not None and not 1 <= args.max_attempts <= MAX_ATTEMPTS:
        raise _UsageError(f"--max-attempts must be between 1 and {MAX_ATTEMPTS}")
    if not args.objective.strip():
        raise _UsageError("the objective must not be empty")
    if secrets_cli.workspace_cleaner(settings)(args.objective) != args.objective:
        raise _UsageError("the objective contains a known credential")
    if args.dedupe_key is not None and re.fullmatch(DEDUPE_KEY_PATTERN, args.dedupe_key) is None:
        raise _UsageError(
            "--dedupe-key must be 1 to 64 letters, digits or . _ : - and start with a letter "
            "or a digit"
        )
    # Only now, with nothing left to refuse: opening the store that writes
    # is what brings an older database up to date.
    store = _writer(settings)
    if args.dedupe_key is None:
        created = True
        task = store.enqueue(
            scope,
            agent.id,
            args.objective,
            actor=security.actor(),
            max_attempts=args.max_attempts,
            available_at=available,
        )
    else:
        try:
            queued = store.enqueue_once(
                scope,
                agent.id,
                args.objective,
                dedupe_key=args.dedupe_key,
                actor=security.actor(),
                max_attempts=args.max_attempts,
                available_at=available,
            )
        except DedupeKeyPruned as gone:
            # The same answer as for a key whose task is still there, and
            # the same exit code: the command was run again, the key is
            # there so that this is harmless, and a prune in between must
            # not turn a cron line that worked into one that fails.
            if args.json:
                shown = {
                    "id": gone.task_id,
                    "agent": agent.id,
                    "status": "pruned",
                    "dedupe_key": gone.dedupe_key,
                    "pruned_at": gone.pruned_at,
                    "created": False,
                }
                print(json.dumps(shown, indent=2), file=out)
                return EXIT_OK
            print(
                terminal_safe(
                    f"Nothing was queued: agent {agent.id} already had task {gone.task_id} "
                    f"with the key {gone.dedupe_key}. That task was removed by `vanthor "
                    f"agents prune` on {gone.pruned_at[:10]}, and a key is never free again. "
                    "Use another key to queue this as new work."
                ),
                file=out,
            )
            return EXIT_OK
        task, created = queued.task, queued.created
    if args.json:
        shown = {**_task_json(task, full=True), "created": created}
        print(json.dumps(shown, indent=2), file=out)
        return EXIT_OK
    if not created:
        # Not an error: the command was run twice, and the key is there so
        # that this is harmless. What it found is said, so that a key reused
        # by mistake for different work is noticed.
        print(
            terminal_safe(
                f"Nothing was queued: agent {agent.id} already has task {task.id} "
                f"({task.status}) with the key {task.dedupe_key}."
            ),
            file=out,
        )
    else:
        print(terminal_safe(f"Queued task {task.id} for agent {agent.id} ({scope})."), file=out)
    # Also for the task that was already there: a cron line that queues with
    # a key every night says "nothing was queued" from the second night on,
    # and would never say why nothing runs.
    if agent.status != "enabled" and task.status == "queued":
        print(
            terminal_safe(
                f"  Agent {agent.id} is disabled: the task waits until "
                f"`vanthor agents enable {agent.id}`."
            ),
            file=out,
        )
    return EXIT_OK


_WAIT = re.compile(r"([1-9][0-9]{0,5})([mhd])")
_WAIT_UNITS = {"m": 60.0, "h": 3600.0, "d": 86400.0}


def _wait_seconds(text: str) -> float:
    """``30m``, ``2h`` or ``1d`` as seconds, within what an agent may have."""
    match = _WAIT.fullmatch(text.strip())
    seconds = 0.0 if match is None else int(match.group(1)) * _WAIT_UNITS[match.group(2)]
    if not MIN_WAIT_SECONDS <= seconds <= MAX_WAIT_SECONDS:
        raise _UsageError(
            "--wait-at-most needs a time as a whole number of minutes, hours or days, from "
            "1m to 7d, for example 30m or 2h"
        )
    return seconds


def _wait_text(seconds: float) -> str:
    for unit, size in (("d", 86400.0), ("h", 3600.0), ("m", 60.0)):
        if seconds >= size and seconds % size == 0:
            return f"{int(seconds // size)}{unit}"
    return f"{seconds:g} s"


def _cancel_or_retry(
    args: argparse.Namespace, settings: Settings, out: TextIO, err: TextIO, stdin: TextIO
) -> int:
    reader, scope = _store(settings), settings.scope()
    if reader is None or reader.get_task(scope, args.task) is None:
        # Said by the look, before the store that writes is opened: a typo
        # in a task's ID changes nothing, not even the schema version.
        raise StorageError(f"there is no task {args.task} for {scope}")
    store = _writer(settings)
    if args.action == "cancel" and args.tree:
        done = store.cancel_tree(scope, args.task, actor=security.actor())
        task = done.task
        if done.cancelled:
            print(
                terminal_safe(
                    f"Cancelled {len(done.cancelled)} queued task(s) of the tree below "
                    f"{task.id}: {', '.join(done.cancelled)}. They will not run."
                ),
                file=out,
            )
        else:
            print(
                terminal_safe(f"Nothing was queued at or below task {task.id}: nothing changed."),
                file=out,
            )
        if done.running:
            print(
                terminal_safe(
                    f"  still running and not stopped: {', '.join(done.running)}. A running "
                    "task can't be cancelled, so each is marked: when its run ends without "
                    "finishing it, it is cancelled instead of queued again, and what is "
                    "queued below it is cancelled then. Until then nothing below it was "
                    "touched. `vanthor stop` ends every run before its next step."
                ),
                file=out,
            )
    elif args.action == "cancel":
        task = store.cancel_task(scope, args.task, actor=security.actor())
        print(terminal_safe(f"Cancelled task {task.id}. It will not run."), file=out)
        below = [
            found
            for child in worker.read_delegations(settings.database_path()).results_for(
                scope, task.id
            )
            for found, state in (
                (child.task_id, child.status),
                # The check of a child's answer hangs under this task too.
                *(
                    []
                    if child.verification is None
                    else [(child.verification.task_id, child.verification.status)]
                ),
            )
            if state in {"queued", "running"}
        ]
        if below:
            # As before slice 2, a cancelled task's children are left as
            # they are (ADR-0021, decision 12). Said, with the way to end
            # them too.
            print(
                terminal_safe(
                    f"  {len(below)} task(s) it delegated are not over and were left as they "
                    f"are: {', '.join(below)}. `vanthor agents cancel {task.id} --tree` "
                    "cancels the queued ones too."
                ),
                file=out,
            )
    else:
        # Tool calls of the task whose outcome nobody knows (ADR-0031). A
        # new run may make the same calls: whether that is acceptable is a
        # person's decision, taken with the calls in front of them, at a
        # terminal. No flag answers the question, and `--yes` does not exist
        # here: a script, or an agent with a shell, can't put such a task
        # back by itself.
        open_calls = effects_cli.lines(
            [
                effect
                for effect in effects_cli.read_effects(settings.database_path(), scope, args.task)
                if effect.unresolved
            ]
        )
        confirmation = ""
        if open_calls:
            print(
                terminal_safe(
                    f"Task {args.task} has {len(open_calls)} tool call(s) whose outcome is "
                    "not known:"
                ),
                file=err,
            )
            for line in open_calls:
                print(terminal_safe(f"  {line}"), file=err)
            print(
                "What such a call changed, VANTHOR can't find out. Another run of the task is "
                "told of these calls and may make them again.",
                file=err,
            )
            if not args.effects_reviewed:
                print(
                    terminal_safe(
                        "error: not put back in the queue. Look at what the call(s) may "
                        f"have changed, then `vanthor agents retry {args.task} "
                        "--effects-reviewed`."
                    ),
                    file=err,
                )
                return EXIT_FAILED
            answer, confirmation = confirm_in_person(
                terminal_safe(
                    f"You have looked, and task {args.task} may run again, repeating these calls?"
                ),
                stdin=stdin,
                err=err,
            )
            if not answer:
                print(
                    "error: not put back in the queue. This question is answered by a person "
                    "at a terminal.",
                    file=err,
                )
                return EXIT_FAILED
        task = store.retry_task(
            scope,
            args.task,
            actor=security.actor(),
            effects_reviewed=bool(open_calls),
            confirmation=confirmation,
        )
        print(
            terminal_safe(
                f"Task {task.id} is queued again (attempt {task.attempts + 1} of "
                f"{task.max_attempts})."
            ),
            file=out,
        )
    return EXIT_OK


# ---------------------------------------------------------------- showing
def _stamp(moment: datetime | None) -> str:
    return "-" if moment is None else f"{moment.astimezone(UTC):%Y-%m-%d %H:%M:%S}"


def _iso(moment: datetime | None) -> str | None:
    return None if moment is None else moment.astimezone(UTC).isoformat()


def _limits_text(config: AgentConfig) -> str:
    parts = [
        f"{config.max_iterations} model calls",
        f"{config.max_tool_calls} tool calls",
        f"{config.timeout_seconds:g} s",
    ]
    if config.max_total_tokens is not None:
        parts.append(f"{config.max_total_tokens} tokens")
    if config.max_cost is not None:
        parts.append(f"cost {format_money(config.max_cost)}")
    return ", ".join(parts)


def _agent_lines(agent_id: str, config: AgentConfig, status: str = "") -> list[str]:
    lines = [f"Agent {agent_id}" + (f" ({status})" if status else "")]
    if config.description:
        lines.append(f"  description:   {config.description}")
    lines += [
        f"  provider:      {config.provider or "the worker's (VANTHOR_PROVIDER)"}",
        f"  model:         {config.model or "the worker's (VANTHOR_MODEL)"}",
        f"  tools:         {', '.join(config.tools) or 'none'}",
        "  approved beforehand, every call: "
        + (
            ", ".join(_approved(tool, config) for tool in config.preapproved)
            or "none (a tool that needs approval is declined)"
        ),
        f"  each run:      at most {_limits_text(config)}",
        f"  each task:     at most {config.max_attempts} attempt(s)",
        "  at once:       "
        + ("one task at a time" if config.one_at_a_time else "as many tasks as there are workers"),
    ]
    budgets = [
        f"{format_money(amount)} per UTC {period}"
        for period, amount in (("day", config.budget_day), ("month", config.budget_month))
        if amount is not None
    ]
    if budgets:
        lines.append(
            f"  all its runs:  at most {' and '.join(budgets)}, in the price table's currency"
        )
    if config.delegates:
        lines.append(f"  may delegate to: {', '.join(config.delegates)}")
    if config.wait_at_most_seconds is not None:
        lines.append(
            f"  waits at most: {_wait_text(config.wait_at_most_seconds)} for a task it "
            "delegated, then is run again without its answer"
        )
    if config.verify_with is not None:
        lines.append(f"  checked by:    {config.verify_with} (what its tasks delegate)")
    if config.propose_knowledge:
        lines.append(
            "  proposes:      what its tasks delegate, as project knowledge for a person to decide"
        )
    if config.instructions:
        lines.append(f"  instructions:  {config.instructions}")
    return lines


def _proposal_lines(config: AgentConfig) -> list[str]:
    """What a person is shown, before the question, about answers being
    proposed as project knowledge (ADR-0021, section 18): who proposes,
    what a proposal is and is not, and what accepting one means."""
    if not config.propose_knowledge:
        return []
    lines = [
        "  proposed knowledge: when a task this agent delegated completes, the harness "
        "stores its answer as a proposal. No model asks for it, and no model chooses the "
        "text: it is the answer, whole.",
        "    a proposal is not knowledge: no run is shown it. `vanthor knowledge proposals "
        "list | show | accept | reject` is where a person decides each one.",
        "    an accepted answer is stored as project knowledge, and every later run of "
        "every agent of this workspace may be shown it, as untrusted reference data. It is "
        "a model's text: read it before you accept it.",
        f"    at most {MAX_PENDING_PROPOSALS} proposals wait at a time, each at most "
        f"{MAX_PROPOSAL_CHARS} characters, and a text is proposed once.",
    ]
    if not config.delegates:
        lines.append("    note: this agent delegates to nobody, so there is nothing to propose.")
    return lines


def _verification_lines(settings: Settings, agent_id: str, config: AgentConfig) -> list[str]:
    """What a person is shown, before the question, about the agent that
    checks what this one delegates (ADR-0021, section 17): what a check is
    given, what it may use, who pays and what it counts against. Raises
    :class:`_UsageError` for a verifier that can't be stored: itself, or an
    agent that is not registered.
    """
    name = config.verify_with
    if name is None:
        return []
    if name == agent_id:
        raise _UsageError("an agent can't check its own work: --verify-with needs another agent")
    store, scope = _store(settings), settings.scope()
    verifier = None if store is None else store.get_agent(scope, name)
    if verifier is None:
        raise _UsageError(
            f"there is no agent {name} for {scope}: only an agent that is registered can "
            "check another's work"
        )
    usable = for_checking(narrowed(verifier.config, checking_ceiling(authority_of(config))))
    lines = [
        f"  verification: when a task this agent delegated completes, the harness queues a "
        f"task for agent {name}. No model asks for it.",
        "    it is shown what was asked and what was answered, as data, and must end with "
        f"one of: {', '.join(VERDICTS)}. Anything else is recorded as unsure.",
        f"    a check runs with no tools and nobody to delegate to, at most "
        f"{_limits_text(usable)}, with {name}'s own instructions and model.",
        "    a verdict changes nothing by itself: no retry, no trigger. This agent's task "
        "waits for the check as it waits for the work, and is shown the verdict beside the "
        "answer.",
        f"    a check is one of the at most {MAX_TREE_TASKS} tasks of its tree, and is "
        "counted against THIS agent's budget"
        + (
            f" and against {name}'s own"
            if (verifier.config.budget_day, verifier.config.budget_month) != (None, None)
            else ""
        )
        + ".",
    ]
    if verifier.status != "enabled":
        lines.append(f"    note: {name} is disabled: nothing is checked while it is.")
    if name in config.delegates:
        lines.append(
            f"    note: {name} is also in --delegate-to. Work {name} does itself is not "
            "checked: an agent does not check its own work."
        )
    if not config.delegates:
        lines.append("    note: this agent delegates to nobody, so there is nothing to check.")
    if verifier.config.model == config.model and verifier.config.provider == config.provider:
        lines.append(
            f"    note: {name} answers with the same provider and model as this agent. A "
            "second model reading the first one's output shares fewer blind spots when it "
            "is a different one (--model). A verdict is an opinion, not proof."
        )
    return lines


def _delegation_lines(settings: Settings, agent_id: str, config: AgentConfig) -> list[str]:
    """What a person is shown, before the question, about the agents this
    one may delegate to (ADR-0021): for each, the tools and approvals that
    are being put behind a model's choice, cut to what delegated work can
    really use. Raises :class:`_UsageError` for a list that can't be stored.
    """
    if not config.delegates:
        return []
    if agent_id in config.delegates:
        raise _UsageError("an agent can't delegate to itself")
    store, scope = _store(settings), settings.scope()
    lines = [
        "  delegation: a run of this agent may queue a task for each agent below, with an "
        "objective the model writes.",
        f"    at most {MAX_DELEGATIONS_PER_RUN} per run, {MAX_DELEGATIONS_PER_TASK} per task, "
        f"{MAX_DELEGATION_DEPTH} deep and {MAX_TREE_TASKS} tasks in all for one task a person "
        "queued.",
        (
            "    a task waits until everything it delegated is over, however long "
            "(--wait-at-most sets a deadline)."
            if config.wait_at_most_seconds is None
            else f"    a task waits at most {_wait_text(config.wait_at_most_seconds)} for each "
            "task it delegated, and is then run again and shown it as not finished. If it "
            "completes then, what it delegated and is still queued is cancelled."
        ),
        "    delegated work is counted against THIS agent's budget, and gets the tools and "
        "approvals both agents have:",
    ]
    ceiling = authority_of(config)
    for name in config.delegates:
        target = None if store is None else store.get_agent(scope, name)
        if target is None:
            raise _UsageError(
                f"there is no agent {name} for {scope}: an agent can only delegate to an "
                "agent that is registered"
            )
        usable = narrowed(target.config, ceiling)
        approved = ", ".join(_approved(tool, usable) for tool in usable.preapproved) or "none"
        note = "" if target.status == "enabled" else "  (disabled: nothing is delegated to it)"
        if (target.config.budget_day, target.config.budget_month) != (None, None):
            note += (
                "  (has a budget of its own: delegated work is counted against it as well, "
                "and needs room in both)"
            )
        lines.append(
            f"    {name}: tools {', '.join(usable.tools) or 'none'}; approved beforehand: "
            f"{approved}{note}"
        )
        # Reach is transitive: what this agent asks of `name`, a run of
        # `name` may hand on to the agents in *its* list, as deep as a
        # delegation goes. A person who lists `name` is shown where that
        # leads, with what would be left of each agent's authority there.
        reached = {agent_id, name}
        level = [(name, usable)]
        for _ in range(MAX_DELEGATION_DEPTH - 1):
            following: list[tuple[str, AgentConfig]] = []
            for via, via_config in level:
                if DELEGATE_TOOL not in via_config.tools:
                    continue
                for further in via_config.delegates:
                    onward = None if store is None else store.get_agent(scope, further)
                    if onward is None or further in reached:
                        continue
                    reached.add(further)
                    left = narrowed(onward.config, authority_of(via_config))
                    lines.append(
                        f"      and through {via}, whose own list names it: {further}, with "
                        f"tools {', '.join(left.tools) or 'none'}; approved beforehand: "
                        f"{', '.join(_approved(tool, left) for tool in left.preapproved) or 'none'}"
                    )
                    following.append((further, left))
            level = following
    if DELEGATE_TOOL not in config.tools:
        lines.append(
            f"    note: without the tool `{DELEGATE_TOOL}` (--tool {DELEGATE_TOOL}) its runs "
            "have no way to delegate."
        )
    return lines


def _amount(text: str, option: str, example: str) -> Decimal:
    """An amount of money typed on the command line.

    A sign and "not a number" are refused where the configuration is
    validated, with everything else that can't be a configuration. What is
    refused here is what would be *printed* before that: a number a person
    can't have meant, whose digits fill the screen and the audit record.
    """
    try:
        amount = Decimal(text)
    except InvalidOperation:
        raise _UsageError(f"{option} must be a number, for example {example}") from None
    if amount.is_finite():
        exponent = amount.as_tuple().exponent
        places = -exponent if isinstance(exponent, int) and exponent < 0 else 0
        if amount > MAX_AMOUNT or places > MAX_AMOUNT_DECIMAL_PLACES:
            raise _UsageError(
                f"{option} must be at most {MAX_AMOUNT:f}, with at most "
                f"{MAX_AMOUNT_DECIMAL_PLACES} decimal places"
            )
    return amount


def _budget_state(settings: Settings, agent: AgentRecord) -> tuple[PeriodStatus, ...]:
    """What the agent's own budgets hold now. A look: it creates and migrates
    nothing, and what decides is the reservation a run makes."""
    config = agent.config
    if (config.budget_day, config.budget_month) == (None, None):
        return ()
    return read_agent_periods(
        settings.database_path(),
        settings.scope(),
        AgentAllowance(agent_id=agent.id, day=config.budget_day, month=config.budget_month),
        currency=settings.prices().currency,
        now=budget_cli.now(),
    )


def _period_line(period: PeriodStatus) -> str:
    held = (
        f", {format_money(period.reserved)} reserved by runs not finished"
        if period.reserved
        else ""
    )
    other = (
        f". Runs counted in {', '.join(period.other_currencies)} are not in it, and until "
        f"that {period.period} is over nothing is admitted"
        if period.other_currencies
        else ""
    )
    return (
        f"  {period.period + ' ' + period.key + ':':<14} {format_money(period.spent)} of "
        f"{format_money(period.amount)} {period.currency} spent{held}, "
        f"{format_money(max(period.available, Decimal(0)))} left{other}"
    )


def _period_json(period: PeriodStatus) -> dict[str, object]:
    return {
        "period": period.period,
        "key": period.key,
        "amount": format_money(period.amount),
        "currency": period.currency,
        "spent": format_money(period.spent),
        "reserved": format_money(period.reserved),
        "available": format_money(period.available),
        "other_currencies": list(period.other_currencies),
    }


def _approved(tool: str, config: AgentConfig) -> str:
    """An approved tool with where it came from when it was approved."""
    origin = config.preapproved_from.get(tool)
    if origin is None:
        return f"{tool} (origin not stored: declined until it is approved again)"
    return f"{tool} (built-in)" if origin == BUILTIN_ORIGIN else f"{tool} (plugin {origin})"


# Said once under a view that shows a conflict: what the mark means, and
# what it does not.
CONFLICT_LEGEND = (
    "conflict N: these tasks were asked the same thing by the same task and their answers "
    "(or the verdicts on one answer) are not the same. Found by comparing texts. The "
    "harness chose none of them: the task that asked is shown all, marked."
)


def _conflict_text(group: int, kind: str, *, lead: str = ". ") -> str:
    """How a view says that a task's answer and a sibling's do not agree."""
    if not group:
        return ""
    return f"{lead}conflict {group} ({CONFLICT_WORDS.get(kind, 'differ')})"


def _verdict_text(check: Verification | None) -> str:
    """A check's verdict in words: the one the harness read, or that there
    is none and how the checking task stands."""
    if check is None:
        return "none"
    if check.verdict is None:
        return f"none (the check is {check.status})"
    return check.verdict + ("" if check.parsed else " (no verdict could be read)")


def _verification_json(check: Verification | None) -> dict[str, object] | None:
    """A check for ``--json``: IDs, the status and the verdict. The
    checker's reason is in its own task's answer (``agents task``)."""
    if check is None:
        return None
    return {
        "task": check.task_id,
        "agent": check.agent_id,
        "status": check.status,
        "verdict": check.verdict,
        "parsed": check.parsed if check.verdict is not None else None,
    }


def _agent_json(agent: AgentRecord) -> dict[str, object]:
    return {
        "id": agent.id,
        "status": agent.status,
        "config": agent.config.model_dump(mode="json"),
        "created_at": _iso(agent.created_at),
        "updated_at": _iso(agent.updated_at),
    }


def _task_line(task: TaskRecord) -> str:
    objective = " ".join(task.objective.split())
    if len(objective) > MAX_OBJECTIVE_SHOWN:
        objective = objective[: MAX_OBJECTIVE_SHOWN - 3] + "..."
    detail = f" ({task.error_code})" if task.error_code and task.status != "completed" else ""
    return (
        f"{task.id}  {task.agent_id:<16} {task.status + detail:<28} "
        f"{task.attempts}/{task.max_attempts}  {_stamp(task.updated_at)}  {objective}"
    )


def _task_json(task: TaskRecord, *, full: bool = False) -> dict[str, object]:
    shown: dict[str, object] = {
        "id": task.id,
        "agent": task.agent_id,
        "status": task.status,
        "attempts": task.attempts,
        "max_attempts": task.max_attempts,
        "run_count": task.runs,
        "hand_backs": task.hand_backs,
        "objective": task.objective,
        "available_at": _iso(task.available_at),
        "created_at": _iso(task.created_at),
        "started_at": _iso(task.started_at),
        "finished_at": _iso(task.finished_at),
        "worker": task.lease_owner or None,
        "lease_expires_at": _iso(task.lease_expires_at),
        "execution_id": task.execution_id or None,
        "error_code": task.error_code or None,
        "dedupe_key": task.dedupe_key or None,
        "schedule": task.schedule_id or None,
        "scheduled_for": _iso(task.scheduled_for),
        "trigger": task.trigger_id or None,
        "source_task": task.source_task_id or None,
        "chain_root": task.chain_root or None,
        "chain_depth": task.chain_depth,
    }
    if full:
        shown["result"] = task.result
        shown["error_message"] = task.error_message or None
    return shown


def _print_task(task: TaskRecord, runs: tuple[RunRecord, ...], out: TextIO) -> None:
    lines = [
        f"Task {task.id} for agent {task.agent_id}: {task.status}",
        f"  attempts:   {task.attempts} of {task.max_attempts}",
        f"  queued:     {_stamp(task.created_at)} UTC",
    ]
    if task.schedule_id:
        lines.append(
            f"  schedule:   {task.schedule_id}, the firing of {_stamp(task.scheduled_for)} UTC"
        )
    if task.trigger_id:
        lines.append(
            f"  trigger:    {task.trigger_id}, after task {task.source_task_id} (follow-up "
            f"{task.chain_depth} of at most {MAX_CHAIN_DEPTH} in the chain of {task.chain_root})"
        )
    if task.dedupe_key:
        lines.append(f"  key:        {task.dedupe_key}")
    if task.hand_backs:
        lines.append(f"  handed back: {task.hand_backs} of at most {MAX_HAND_BACKS} times")
    if task.status == "queued":
        lines.append(f"  not before: {_stamp(task.available_at)} UTC")
    if task.status == "running":
        lines.append(
            f"  claimed by: {task.lease_owner}, lease until {_stamp(task.lease_expires_at)} UTC"
        )
    if task.finished_at is not None:
        lines.append(f"  ended:      {_stamp(task.finished_at)} UTC")
    if task.error_code:
        lines.append(f"  last error: {task.error_code}: {task.error_message}")
    for line in lines:
        print(terminal_safe(line), file=out)
    # The two values that may span lines. Their further lines are indented
    # past every label of this command, so text a person or a model stored
    # can't continue as "  ended: ..." or as a run of its own.
    print(f"  objective:  {indented(task.objective, _CONTINUATION)}", file=out)
    if task.result is not None:
        # Model output: untrusted text on its way to a terminal.
        print(f"  answer:     {indented(task.result, _CONTINUATION)}", file=out)
    if runs:
        print("  runs, newest first:", file=out)
    for run in runs:
        print(terminal_safe(f"    {_run_line(run)}"), file=out)


def _run_line(run: RunRecord) -> str:
    seconds = run.seconds
    took = "-" if seconds is None else f"{seconds:.1f}s"
    detail = f" ({run.error_code})" if run.error_code else ""
    # Not counted as an attempt: handed back before a first model call, or
    # (a run that completed) it delegated and its task was queued again.
    counted = (
        "" if run.counted else " [delegated]" if run.outcome == "completed" else " [handed back]"
    )
    return (
        f"{_stamp(run.started_at)}  {run.task_id} #{run.run}  {run.agent_id:<16} "
        f"{run.outcome + detail + counted:<32} {took:>8}  {run.model_calls} model, "
        f"{run.tool_calls} tool  {run.execution_id or '-'}"
    )


def _run_json(run: RunRecord) -> dict[str, object]:
    return {
        "task": run.task_id,
        "run": run.run,
        "agent": run.agent_id,
        "worker": run.worker,
        "started_at": _iso(run.started_at),
        "finished_at": _iso(run.finished_at),
        "seconds": run.seconds,
        "outcome": run.outcome,
        "counted": run.counted,
        "execution_id": run.execution_id or None,
        "error_code": run.error_code or None,
        "iterations": run.iterations,
        "tool_calls": run.tool_calls,
        "model_calls": run.model_calls,
        "input_tokens": run.input_tokens,
        "output_tokens": run.output_tokens,
        "currency": run.currency or None,
        "cost": None if run.cost is None else format_money(run.cost),
    }


def _metrics_lines(metrics: AgentMetrics) -> list[str]:
    tasks = ", ".join(f"{count} {status}" for status, count in metrics.tasks if count) or "none"
    rate = metrics.success_rate
    lines = [
        f"  tasks:         {tasks}",
        f"  runs:          {metrics.runs} ended: {metrics.completed} completed, "
        f"{metrics.failed} not completed, {metrics.abandoned} abandoned"
        + (f" ({rate:.0%} completed)" if rate is not None else ""),
    ]
    if metrics.handed_back or metrics.in_progress:
        lines.append(
            f"                 {metrics.in_progress} running now, {metrics.handed_back} handed "
            "back before their first model call"
        )
    if metrics.average_seconds is not None and metrics.longest_seconds is not None:
        lines.append(
            f"  duration:      {metrics.average_seconds:.1f}s on average, "
            f"{metrics.longest_seconds:.1f}s the longest"
        )
    lines.append(
        f"  usage:         {metrics.model_calls} model calls, {metrics.tool_calls} tool calls, "
        f"{metrics.input_tokens} input and {metrics.output_tokens} output tokens"
    )
    known = ", ".join(f"{format_money(amount)} {currency}" for currency, amount in metrics.costs)
    if known or metrics.cost_unknown:
        unknown = (
            f" ({metrics.cost_unknown} run(s) of unknown cost are not in it)"
            if metrics.cost_unknown
            else ""
        )
        lines.append(f"  known cost:    {known or '0'}{unknown}")
    if metrics.last_run_at is not None:
        lines.append(f"  last run:      {_stamp(metrics.last_run_at)} UTC")
    if metrics.oldest_run_at is not None:
        # How far back the figures go: a run that was pruned is not in them.
        lines.append(f"  oldest run:    {_stamp(metrics.oldest_run_at)} UTC")
    return lines


def _trend_lines(trend: AgentTrend) -> list[str]:
    """One agent's trend: a line per period, the oldest first. An empty
    period is a line too. No verdict: the numbers stand next to each other."""
    unit = "day" if trend.by == "day" else "week from Monday"
    lines = [f"{trend.agent_id}: by {unit} (UTC), the last {len(trend.periods)}"]
    for period in trend.periods:
        metrics = period.metrics
        if not (metrics.runs or metrics.handed_back or metrics.in_progress):
            lines.append(f"  {period.key}   no runs")
            continue
        rate = metrics.success_rate
        parts = [
            f"{metrics.runs:>4} run(s)",
            "   -  completed" if rate is None else f"{rate:>4.0%} completed",
            "avg    -  "
            if metrics.average_seconds is None
            else f"avg {metrics.average_seconds:>6.1f}s",
        ]
        known = ", ".join(
            f"{format_money(amount)} {currency}" for currency, amount in metrics.costs
        )
        if known:
            parts.append(known)
        if metrics.cost_unknown:
            parts.append(f"{metrics.cost_unknown} of unknown cost")
        if metrics.abandoned:
            parts.append(f"{metrics.abandoned} abandoned")
        if metrics.handed_back:
            parts.append(f"{metrics.handed_back} handed back")
        if metrics.in_progress:
            parts.append(f"{metrics.in_progress} running")
        lines.append(f"  {period.key}  " + "   ".join(parts))
    lines.append("  (runs by the day they started. Runs removed by `agents prune` are not counted)")
    return lines


def _trend_json(trend: AgentTrend) -> dict[str, object]:
    return {
        "agent": trend.agent_id,
        "periods": [
            {
                "start": period.key,
                **{
                    key: value
                    for key, value in _metrics_json(period.metrics).items()
                    if key not in {"agent", "tasks", "oldest_run_at"}
                },
            }
            for period in trend.periods
        ],
    }


def _metrics_json(metrics: AgentMetrics) -> dict[str, object]:
    return {
        "agent": metrics.agent_id,
        "tasks": dict(metrics.tasks),
        "runs": metrics.runs,
        "completed": metrics.completed,
        "not_completed": metrics.failed,
        "abandoned": metrics.abandoned,
        "handed_back": metrics.handed_back,
        "in_progress": metrics.in_progress,
        "success_rate": metrics.success_rate,
        "average_seconds": metrics.average_seconds,
        "longest_seconds": metrics.longest_seconds,
        "iterations": metrics.iterations,
        "tool_calls": metrics.tool_calls,
        "model_calls": metrics.model_calls,
        "input_tokens": metrics.input_tokens,
        "output_tokens": metrics.output_tokens,
        "known_cost": {currency: format_money(amount) for currency, amount in metrics.costs},
        "runs_of_unknown_cost": metrics.cost_unknown,
        "last_run_at": _iso(metrics.last_run_at),
        "oldest_run_at": _iso(metrics.oldest_run_at),
    }
