"""``vanthor agents schedule``: recurring work for an agent (ADR-0020, slice 2).

A schedule says "queue this objective for this agent, at these moments":
``every 15m``, or ``daily 06:30`` in UTC. Nothing here runs anything, and
nothing wakes up when a moment comes. The worker (``agents run-due``,
``agents work``) queues one task for each firing that has become due when it
looks, and from then on that task is a task like any other.

Who can change a schedule: a person, with these commands. No tool reads or
changes one, and model output is never an argument here.

* **Storing a schedule authorizes work nobody will watch, again and again**,
  so it is confirmed: typed on a terminal, or ``--yes`` without one. So is
  changing one, and enabling a disabled one. Disabling is not asked about:
  it only takes away.
* **Every change is written to the audit log** in the same transaction: the
  schedule, its agent, its timing, and a digest of its objective, keyed with
  the audit key of this database (``cli/audit_key.py``).
* **A stored row that is not valid can still be seen and switched off.**
  ``list`` and ``show`` say that it is not valid instead of failing, and
  ``disable`` needs only the ID.
* **A schedule is never removed.** The tasks it queued name it. ``disable``
  keeps it from queuing anything.
* **Nothing here creates a database.** A schedule is for an agent, and an
  agent's ``create`` is what creates one.
"""

from __future__ import annotations

import argparse
import json
import re
from collections.abc import Collection
from datetime import UTC, datetime
from typing import TextIO

from vanthor.cli import secrets as secrets_cli
from vanthor.cli import security
from vanthor.cli.approval import confirm
from vanthor.cli.worker import indented, open_schedule_store, read_schedule_store, read_store
from vanthor.config.settings import Settings
from vanthor.core.errors import StorageError
from vanthor.memory.agents import MAX_ATTEMPTS
from vanthor.memory.schedules import (
    MAX_CONSECUTIVE_FAILURES,
    SYNTAX_HELP,
    InvalidSchedule,
    ScheduleRecord,
    ScheduleSpec,
    ScheduleSyntaxError,
    parse_schedule,
)
from vanthor.memory.sqlite_agents import has_agent_tables
from vanthor.memory.sqlite_schedules import SQLiteScheduleStore, has_schedule_table
from vanthor.memory.store import IDENTIFIER_PATTERN
from vanthor.observability.events import terminal_safe

EXIT_OK, EXIT_FAILED, EXIT_USAGE = 0, 1, 2
MAX_OBJECTIVE_SHOWN = 60
# Where an objective that spans lines continues: right of every label.
_CONTINUATION = " " * 16


class ScheduleUsageError(Exception):
    """What was typed can't be used. Nothing was changed."""


def add_parser(actions: argparse._SubParsersAction[argparse.ArgumentParser]) -> None:
    schedule = actions.add_parser(
        "schedule",
        help="recurring tasks: queue an objective for an agent every so often, or daily",
    )
    verbs = schedule.add_subparsers(dest="schedule_action", required=True)

    add = verbs.add_parser(
        "add", help="store a schedule for an agent (asks first). It starts enabled"
    )
    add.add_argument("schedule", metavar="ID", help="the schedule's name")
    add.add_argument("agent", metavar="AGENT", help="the agent its tasks are for")
    add.add_argument("when", metavar="WHEN", help=f"when it fires: {SYNTAX_HELP}")
    add.add_argument("objective", help="what the agent should accomplish, each time")
    add.add_argument(
        "--start-now",
        action="store_true",
        help="also queue one task the next time a worker looks, without waiting for the "
        "first scheduled moment",
    )

    update = verbs.add_parser("update", help="change a schedule (asks first)")
    update.add_argument("schedule", metavar="ID")
    update.add_argument("--when", metavar="WHEN", help=f"when it fires: {SYNTAX_HELP}")
    update.add_argument("--objective", help="what the agent should accomplish, each time")
    for parser in (add, update):
        parser.add_argument(
            "--max-attempts",
            type=int,
            metavar="N",
            help="how many attempts each of its tasks may have (default: the agent's). More "
            "than 1 says that running one again after a failure or a crash is safe",
        )

    listing = verbs.add_parser("list", help="the schedules of this workspace")
    listing.add_argument("--agent", metavar="AGENT", help="only this agent's")
    show = verbs.add_parser("show", help="one schedule: its timing, its objective, its firings")
    show.add_argument("schedule", metavar="ID")
    for parser in (listing, show):
        parser.add_argument("--json", action="store_true", help="print JSON")

    enable = verbs.add_parser("enable", help="let a disabled schedule fire again (asks first)")
    disable = verbs.add_parser(
        "disable",
        help="keep a schedule from queuing anything. Tasks it queued are untouched. Works "
        "by the ID alone, also for a stored schedule that is not valid",
    )
    for parser in (enable, disable):
        parser.add_argument("schedule", metavar="ID")
    for parser in (add, update, enable):
        parser.add_argument(
            "--yes",
            action="store_true",
            help="confirm without being asked (needed when there is no terminal)",
        )


def run(
    args: argparse.Namespace, settings: Settings, out: TextIO, err: TextIO, stdin: TextIO
) -> int:
    try:
        if args.schedule_action == "add":
            return _add(args, settings, out, err, stdin)
        if args.schedule_action == "update":
            return _update(args, settings, out, err, stdin)
        if args.schedule_action == "enable":
            return _enable(args, settings, out, err, stdin)
        if args.schedule_action == "disable":
            return _disable(args, settings, out)
        return _view(args, settings, out)
    except ScheduleUsageError as exc:
        print(terminal_safe(f"error: {exc}"), file=err)
        return EXIT_USAGE
    except StorageError as exc:
        print(terminal_safe(f"error: {exc.message}"), file=err)
        return EXIT_FAILED


# ---------------------------------------------------------------- reading
def _store(settings: Settings) -> SQLiteScheduleStore | None:
    """The store to look with, or None when there is nothing to read.

    Opened for reading only: looking creates no database and brings no older
    one up to date, and this store can't write (ADR-0020, section 11.7).
    ``add``, ``update`` and ``enable`` look with it too, for what they check
    and show before their question. The store that writes
    (:func:`open_schedule_store`) is opened after the answer.
    """
    path = settings.database_path()
    return read_schedule_store(path) if has_schedule_table(path) else None


def _check_agent(settings: Settings, agent_id: str) -> None:
    """Refuse a schedule for an agent that is not there, without changing
    anything: no database is created for it and none is migrated."""
    path, scope = settings.database_path(), settings.scope()
    if not has_agent_tables(path) or read_store(path).get_agent(scope, agent_id) is None:
        raise StorageError(f"there is no agent {agent_id} for {scope}")


def _schedule(settings: Settings, schedule_id: str) -> ScheduleRecord:
    """A stored schedule, looked up without changing anything. A database
    without the schedules' table has none."""
    store = _store(settings)
    schedule = None if store is None else store.get_schedule(settings.scope(), schedule_id)
    if schedule is None:
        raise StorageError(f"there is no schedule {schedule_id} for {settings.scope()}")
    return schedule


def queuing_for(settings: Settings, agent_id: str, *, owed: Collection[str] = ()) -> list[str]:
    """One line for each enabled schedule of ``agent_id``, the ones that are
    due (``owed``) first. For the question of ``agents enable`` and ``agents
    update``: what the agent may do is what these tasks run with. Reads
    only, and leaves out a stored row that is not valid (it queues nothing)."""
    store = _store(settings)
    if store is None:
        return []
    enabled = [
        schedule
        for schedule in store.list_stored(settings.scope(), agent_id=agent_id)
        if isinstance(schedule, ScheduleRecord) and schedule.status == "enabled"
    ]
    return [
        f"  schedule {schedule.id} ({schedule.spec.describe()}) "
        + (
            "is due: it queues a task at the next look"
            if schedule.id in owed
            else "is enabled: it queues a task for this agent each time it is due"
        )
        # The ones that are due first: they are what the question counts.
        for schedule in sorted(enabled, key=lambda schedule: schedule.id not in owed)
    ]


def _digest_key(settings: Settings, *, required: bool = True) -> bytes | None:
    """The audit key of this database, for the digest of an objective.

    ``required`` False: None when the key file can't be used. Switching a
    schedule off must not depend on anything but the database, and its
    record then holds the plain hash.
    """
    try:
        return security.open_argument_key(settings.database_path())
    except StorageError:
        if required:
            raise
        return None


def _view(args: argparse.Namespace, settings: Settings, out: TextIO) -> int:
    store, scope = _store(settings), settings.scope()
    if args.schedule_action == "list":
        # Every stored row, also one that is not valid: a row a person can't
        # see is one they can't switch off.
        schedules = () if store is None else store.list_stored(scope, agent_id=args.agent)
        if args.json:
            shown = {"schedules": [schedule_json(schedule) for schedule in schedules]}
            print(json.dumps(shown, indent=2), file=out)
            return EXIT_OK
        print(terminal_safe(f"Schedules for {scope}:"), file=out)
        if not schedules:
            print(
                '  (none: `vanthor agents schedule add ID AGENT "every 1h" "..."` stores one)',
                file=out,
            )
        for schedule in schedules:
            print(terminal_safe(_schedule_line(schedule)), file=out)
        return EXIT_OK
    stored = () if store is None else store.list_stored(scope)
    found = next((schedule for schedule in stored if schedule.id == args.schedule), None)
    if found is None:
        raise StorageError(f"there is no schedule {args.schedule} for {scope}")
    if args.json:
        print(json.dumps(schedule_json(found), indent=2), file=out)
        return EXIT_OK
    if isinstance(found, InvalidSchedule):
        for line in _invalid_lines(found):
            print(terminal_safe(line), file=out)
        print(f"  objective:      {_indented(found.objective)}", file=out)
        return EXIT_OK
    for line in _schedule_lines(found.id, found.agent_id, found.spec, found.status):
        print(terminal_safe(line), file=out)
    for line in (
        *_disabled_lines(found),
        f"  missed firings: {_missed_text(found)}",
        f"  each task:      {_attempts_text(found.max_attempts)}",
        f"  next firing:    {_stamp(found.next_fire_at)} UTC"
        + ("" if found.status == "enabled" else " (disabled: it does not fire)"),
        f"  last firing:    {_stamp(found.last_fired_at)}"
        + (f" UTC, task {found.last_task_id}" if found.last_task_id else ""),
        f"  tasks queued:   {found.fired}, and {found.passed_over} firing(s) went by without one",
        f"  failed in a row: {_failures_text(found)}",
    ):
        print(terminal_safe(line), file=out)
    print(f"  objective:      {_indented(found.objective)}", file=out)
    return EXIT_OK


# ---------------------------------------------------------------- changes
def _spec(text: str) -> ScheduleSpec:
    try:
        return parse_schedule(text)
    except ScheduleSyntaxError as exc:
        raise ScheduleUsageError(str(exc)) from None


def _attempts(args: argparse.Namespace) -> int | None:
    if args.max_attempts is not None and not 1 <= args.max_attempts <= MAX_ATTEMPTS:
        raise ScheduleUsageError(f"--max-attempts must be between 1 and {MAX_ATTEMPTS}")
    return None if args.max_attempts is None else int(args.max_attempts)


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


def _add(
    args: argparse.Namespace, settings: Settings, out: TextIO, err: TextIO, stdin: TextIO
) -> int:
    scope = settings.scope()
    # Everything that can be wrong with what was typed is said before
    # anything is shown: a preview is of something that can be stored.
    if re.fullmatch(IDENTIFIER_PATTERN, args.schedule) is None:
        raise ScheduleUsageError(
            "a schedule ID must be 1 to 64 letters, digits, dots, dashes or underscores, "
            "and start with a letter or a digit"
        )
    spec, attempts = _spec(args.when), _attempts(args)
    if not args.objective.strip():
        raise ScheduleUsageError("the objective must not be empty")
    if secrets_cli.workspace_cleaner(settings)(args.objective) != args.objective:
        raise ScheduleUsageError("the objective contains a known credential")
    _check_agent(settings, args.agent)
    # Looked up with the store that only reads. A database of slice 1 has no
    # schedules, and is brought up to date by the write below, after the
    # question: a typo or a "no" leaves it as it was.
    reader = _store(settings)
    if reader is not None and reader.get_schedule(scope, args.schedule) is not None:
        raise StorageError(
            f"there already is a schedule {args.schedule} for {scope}: "
            f"`vanthor agents schedule update {args.schedule}` changes it"
        )
    # What is being authorized, on the screen before the question.
    for line in _schedule_lines(args.schedule, args.agent, spec):
        print(terminal_safe(line), file=err)
    print(f"  each task:      {_attempts_text(attempts)}", file=err)
    # When it would first run, before the question: "daily 03:00" is in
    # UTC, and this line is where a person sees what that means today.
    first = f"{_stamp(read_schedule_store(settings.database_path()).first_firing(spec))} UTC"
    print(
        "  first firing:   "
        + (
            f"the next time a worker looks, then {first} and as scheduled"
            if args.start_now
            else f"{first} (the moment after it, if that one passes before this is confirmed)"
        ),
        file=err,
    )
    print(f"  objective:      {_indented(args.objective)}", file=err)
    method = _confirmed(
        f"Store schedule {args.schedule} for {scope}? It queues this task for agent "
        f"{args.agent} again and again, with nobody watching.",
        args,
        stdin,
        err,
    )
    if method is None:
        return EXIT_FAILED
    created = open_schedule_store(settings.database_path()).create_schedule(
        scope,
        args.schedule,
        agent_id=args.agent,
        spec=spec,
        objective=args.objective,
        max_attempts=attempts,
        start_now=args.start_now,
        actor=security.actor(),
        confirmation=method,
        digest_key=_digest_key(settings),
    )
    print(terminal_safe(f"Stored schedule {created.id} for agent {created.agent_id}."), file=out)
    print(
        terminal_safe(
            f"  Next firing: {_stamp(created.next_fire_at)} UTC. A worker queues its task: "
            "`vanthor agents run-due` (from cron or Task Scheduler) or `vanthor agents work`."
        ),
        file=out,
    )
    return EXIT_OK


def _update(
    args: argparse.Namespace, settings: Settings, out: TextIO, err: TextIO, stdin: TextIO
) -> int:
    scope = settings.scope()
    existing = _schedule(settings, args.schedule)
    spec = existing.spec if args.when is None else _spec(args.when)
    attempts = _attempts(args)
    objective = existing.objective if args.objective is None else args.objective
    if not objective.strip():
        raise ScheduleUsageError("the objective must not be empty")
    if secrets_cli.workspace_cleaner(settings)(objective) != objective:
        raise ScheduleUsageError("the objective contains a known credential")
    new_attempts = existing.max_attempts if attempts is None else attempts
    if (spec, objective, new_attempts) == (
        existing.spec,
        existing.objective,
        existing.max_attempts,
    ):
        print(
            terminal_safe(f"Nothing to change: schedule {existing.id} is already like that."),
            file=out,
        )
        return EXIT_OK
    for line in _schedule_lines(existing.id, existing.agent_id, spec, existing.status):
        print(terminal_safe(line), file=err)
    print(f"  each task:      {_attempts_text(new_attempts)}", file=err)
    print(f"  objective:      {_indented(objective)}", file=err)
    method = _confirmed(f"Change schedule {existing.id} for {scope} to this?", args, stdin, err)
    if method is None:
        return EXIT_FAILED
    updated = open_schedule_store(settings.database_path()).update_schedule(
        scope,
        existing.id,
        expected_revision=existing.revision,
        spec=spec,
        objective=objective,
        max_attempts=attempts,
        actor=security.actor(),
        confirmation=method,
        digest_key=_digest_key(settings),
    )
    print(
        terminal_safe(
            f"Changed schedule {updated.id}. Next firing: {_stamp(updated.next_fire_at)} UTC."
        ),
        file=out,
    )
    return EXIT_OK


def _enable(
    args: argparse.Namespace, settings: Settings, out: TextIO, err: TextIO, stdin: TextIO
) -> int:
    scope = settings.scope()
    schedule = _schedule(settings, args.schedule)
    if schedule.status == "enabled":
        print(
            terminal_safe(f"Nothing to change: schedule {schedule.id} is already enabled."),
            file=out,
        )
        return EXIT_OK
    # What is being authorized, on the screen before the question, as for
    # `add`: the schedule may have been stored long ago, or by someone else,
    # and "enable tick" alone does not say what will run.
    for line in (
        *_schedule_lines(schedule.id, schedule.agent_id, schedule.spec, schedule.status),
        *_disabled_lines(schedule),
        f"  each task:      {_attempts_text(schedule.max_attempts)}",
    ):
        print(terminal_safe(line), file=err)
    print(f"  objective:      {_indented(schedule.objective)}", file=err)
    method = _confirmed(
        f"Enable schedule {schedule.id} for {scope}? It queues this task for agent "
        f"{schedule.agent_id} ({schedule.spec.describe()}) with nobody watching.",
        args,
        stdin,
        err,
    )
    if method is None:
        return EXIT_FAILED
    updated = open_schedule_store(settings.database_path()).update_schedule(
        scope,
        schedule.id,
        expected_revision=schedule.revision,
        status="enabled",
        actor=security.actor(),
        confirmation=method,
        digest_key=_digest_key(settings),
    )
    print(
        terminal_safe(
            f"Schedule {schedule.id} is enabled. Next firing: {_stamp(updated.next_fire_at)} "
            "UTC. What went by while it was off is not caught up."
        ),
        file=out,
    )
    return EXIT_OK


def _disable(args: argparse.Namespace, settings: Settings, out: TextIO) -> int:
    """Switch a schedule off, by its ID and nothing else. The row is not
    read as a schedule first: one that does not parse is exactly the one a
    person needs to be able to switch off."""
    scope, path = settings.scope(), settings.database_path()
    if not has_schedule_table(path):
        raise StorageError(f"there is no schedule {args.schedule} for {scope}")
    changed = open_schedule_store(path).disable_schedule(
        scope,
        args.schedule,
        actor=security.actor(),
        digest_key=_digest_key(settings, required=False),
    )
    if not changed:
        print(
            terminal_safe(f"Nothing to change: schedule {args.schedule} is already disabled."),
            file=out,
        )
        return EXIT_OK
    print(
        terminal_safe(
            f"Schedule {args.schedule} is disabled. It queues nothing. A task it already "
            "queued is not cancelled by this: `vanthor agents cancel TASK_ID` does that."
        ),
        file=out,
    )
    return EXIT_OK


# ---------------------------------------------------------------- showing
def _stamp(moment: datetime | None) -> str:
    return "never" if moment is None else f"{moment.astimezone(UTC):%Y-%m-%d %H:%M:%S}"


def _iso(moment: datetime | None) -> str | None:
    return None if moment is None else moment.astimezone(UTC).isoformat()


def _indented(text: str) -> str:
    """A stored text that may span lines, safe for a terminal, with its
    further lines right of every label this command prints and marked as
    continuations (:func:`vanthor.cli.worker.indented`)."""
    return indented(text, _CONTINUATION)


def _failures_text(schedule: ScheduleRecord) -> str:
    return (
        f"{schedule.consecutive_failures} task(s). At {MAX_CONSECUTIVE_FAILURES} the "
        "schedule is switched off"
    )


def _disabled_lines(schedule: ScheduleRecord) -> list[str]:
    """Why the harness switched the schedule off, if it did."""
    if schedule.status == "enabled" or not schedule.disabled_reason:
        return []
    return [
        f"  switched off:   by VANTHOR: {schedule.disabled_reason}",
        f"                  `vanthor agents schedule enable {schedule.id}` switches it on "
        "again and starts the count from nothing",
    ]


def _invalid_lines(schedule: InvalidSchedule) -> list[str]:
    return [
        f"Schedule {schedule.id} ({schedule.status}, NOT VALID)",
        f"  agent:          {schedule.agent_id}",
        f"  stored timing:  {schedule.when}",
        "  problem:        the stored row is not a schedule this VANTHOR can read (its "
        "timing or another field was not written by a command). It is never fired",
        f"  to silence it:  `vanthor agents schedule disable {schedule.id}`",
    ]


def _attempts_text(max_attempts: int | None) -> str:
    if max_attempts is None:
        return "as many attempts as the agent gives a task"
    return f"at most {max_attempts} attempt(s)"


def _missed_text(schedule: ScheduleRecord) -> str:
    return (
        "one task for all of them, not one each"
        if schedule.missed == "once"
        else schedule.missed  # pragma: no cover - there is one policy so far
    )


def _schedule_lines(
    schedule_id: str, agent_id: str, spec: ScheduleSpec, status: str = ""
) -> list[str]:
    return [
        f"Schedule {schedule_id}" + (f" ({status})" if status else ""),
        f"  agent:          {agent_id}",
        f"  when:           {spec.describe()}",
    ]


def _schedule_line(schedule: ScheduleRecord | InvalidSchedule) -> str:
    objective = " ".join(schedule.objective.split())
    if len(objective) > MAX_OBJECTIVE_SHOWN:
        objective = objective[: MAX_OBJECTIVE_SHOWN - 3] + "..."
    if isinstance(schedule, InvalidSchedule):
        return (
            f"  {schedule.id:<20} {schedule.agent_id:<16} {schedule.status:<9} "
            f"NOT VALID: never fired (`vanthor agents schedule show {schedule.id}`)  {objective}"
        )
    status = (
        "disabled*"
        if schedule.status == "disabled" and schedule.disabled_reason
        else schedule.status
    )
    return (
        f"  {schedule.id:<20} {schedule.agent_id:<16} {status:<9} "
        f"{schedule.spec.text:<12} next {_stamp(schedule.next_fire_at)} UTC  {objective}"
    )


def schedule_json(schedule: ScheduleRecord | InvalidSchedule) -> dict[str, object]:
    if isinstance(schedule, InvalidSchedule):
        return {
            "id": schedule.id,
            "agent": schedule.agent_id,
            "valid": False,
            "stored_when": schedule.when,
            "status": schedule.status,
            "objective": schedule.objective,
        }
    return {
        "id": schedule.id,
        "agent": schedule.agent_id,
        "valid": True,
        "when": schedule.spec.text,
        "time_zone": "UTC",
        "period_seconds": schedule.spec.period_seconds,
        "status": schedule.status,
        "disabled_reason": schedule.disabled_reason or None,
        "missed": schedule.missed,
        "max_attempts": schedule.max_attempts,
        "objective": schedule.objective,
        "next_fire_at": _iso(schedule.next_fire_at),
        "last_fired_at": _iso(schedule.last_fired_at),
        "last_task": schedule.last_task_id or None,
        "tasks_queued": schedule.fired,
        "firings_passed_over": schedule.passed_over,
        "consecutive_failures": schedule.consecutive_failures,
        "consecutive_failures_limit": MAX_CONSECUTIVE_FAILURES,
        "created_at": _iso(schedule.created_at),
        "updated_at": _iso(schedule.updated_at),
    }
