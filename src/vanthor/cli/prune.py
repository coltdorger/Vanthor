"""``vanthor agents prune``: remove what is old (ADR-0020, slice 4).

The first command that deletes what a person stored about an agent's work,
so it is built to do less than it is asked rather than more:

* **It looks unless told otherwise.** Without ``--apply`` it opens the
  database for reading only, which can't write, and prints what would go.
* **Removing takes a flag and an answer.** ``--apply`` shows the same
  counts and asks, on a terminal, or needs ``--yes`` without one. A prune
  can't be undone, so one word typed out of habit is not enough.
* **The moment is worked out once.** "Ninety days ago" is computed here,
  one time, and handed to the look and to the removal. What was shown and
  what is removed are chosen by the same moment.
* **No age is assumed.** There is no right one.
* **It never removes more than it showed.** What a person confirmed is a
  number of tasks. The first write checks, under the lock, that no more
  would go now, and refuses the whole prune otherwise. Every later write
  is told how many tasks are still covered. A task that became removable
  in between is left, and the command says to run it again.
* **It lets the others in.** A large prune is many short writes, and
  between two of them the command waits a moment with the database
  closed (:func:`pause`). SQLite does not hand its write lock out in turn:
  a worker that waits for it tries again every so often, and would find
  it taken every time if one write followed the other at once.

What may be removed at all is the store's business
(:mod:`vanthor.memory.sqlite_retention`): only tasks that are over, never
the audit log or the usage ledger, and the audit record in the transaction
that removes. This is the only module that calls it.
"""

from __future__ import annotations

import argparse
import json
import re
import time
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import TextIO

from vanthor.cli import security
from vanthor.cli.approval import confirm
from vanthor.config.settings import Settings
from vanthor.core.errors import StorageError
from vanthor.memory.retention import (
    DEFAULT_PRUNE_BATCH,
    MIN_PRUNE_AGE_SECONDS,
    PruneRequest,
    PruneResult,
)
from vanthor.memory.sqlite_agents import SQLiteAgentStore
from vanthor.memory.sqlite_retention import SQLiteRetention, has_prunable_tables
from vanthor.observability.events import terminal_safe

EXIT_OK, EXIT_FAILED, EXIT_USAGE = 0, 1, 2
# An age: a whole number of hours or days. Nothing shorter than an hour, and
# no months or years, whose length is not a number.
_AGE = re.compile(r"^([1-9][0-9]{0,4})([hd])$")
_SECONDS = {"h": 3600.0, "d": 86400.0}
# A prune is a loop of short writes. This bounds the loop, far above
# anything a database here holds.
_MAX_BATCHES = 100_000
# How many tasks one write removes. A name of this module so that a test
# can make a prune of five tasks take three writes.
BATCH = DEFAULT_PRUNE_BATCH
# How long the database is left alone between two writes. A writer that
# waits for SQLite's lock asks again at most every 100 ms (the steps of
# SQLite's own busy handler), so this gives each of them at least two
# tries. It is what makes a large prune slower on purpose: 60,000 tasks are
# 120 writes and half a minute of waiting.
PAUSE_SECONDS = 0.25


class _UsageError(Exception):
    """What was typed can't be used. Nothing was changed."""


def add_parser(actions: argparse._SubParsersAction[argparse.ArgumentParser]) -> None:
    prune = actions.add_parser(
        "prune",
        help="remove finished tasks, or only their stored events, that are older than an "
        "age. Shows what would go and removes nothing unless --apply is given. Never the "
        "audit log, never a queued or running task",
    )
    prune.add_argument(
        "--older-than",
        metavar="AGE",
        help="remove tasks that ended (completed, failed or cancelled) longer ago than "
        "this, with their runs and stored events: 90d, 36h",
    )
    prune.add_argument(
        "--events-older-than",
        metavar="AGE",
        help="remove only the stored events (`agents log`) of tasks that ended longer ago "
        "than this. The tasks, their answers and the metrics stay",
    )
    prune.add_argument("--agent", metavar="ID", help="only this agent's")
    prune.add_argument(
        "--apply",
        action="store_true",
        help="remove it (asks first). Without this nothing is changed. It can't be undone",
    )
    prune.add_argument(
        "--yes",
        action="store_true",
        help="with --apply: confirm without being asked (needed when there is no terminal)",
    )
    prune.add_argument("--json", action="store_true", help="print JSON")


def now() -> datetime:
    """The moment a prune counts back from. Replaced in tests."""
    return datetime.now(UTC)


def pause() -> None:
    """Leave the database to other writers for a moment, between two
    writes of one prune. Nothing is open while it waits. Replaced in tests,
    which then are all of the time there is."""
    time.sleep(PAUSE_SECONDS)


def age_seconds(text: str, option: str) -> float:
    """``90d`` or ``36h`` as seconds."""
    match = _AGE.fullmatch(text.strip())
    if match is None:
        raise _UsageError(
            f"{option} needs an age as a whole number of hours or days, for example 90d or 36h"
        )
    seconds = int(match.group(1)) * _SECONDS[match.group(2)]
    if seconds < MIN_PRUNE_AGE_SECONDS:  # pragma: no cover - the pattern has no smaller unit
        raise _UsageError(f"{option} must be at least one hour")
    return seconds


def run(
    args: argparse.Namespace, settings: Settings, out: TextIO, err: TextIO, stdin: TextIO
) -> int:
    try:
        return _prune(args, settings, out, err, stdin)
    except _UsageError as exc:
        print(terminal_safe(f"error: {exc}"), file=err)
        return EXIT_USAGE
    except StorageError as exc:
        print(terminal_safe(f"error: {exc.message}"), file=err)
        return EXIT_FAILED


def _prune(
    args: argparse.Namespace, settings: Settings, out: TextIO, err: TextIO, stdin: TextIO
) -> int:
    if args.older_than is None and args.events_older_than is None:
        raise _UsageError(
            "say what is old: --older-than AGE (tasks), --events-older-than AGE (only their "
            "stored events), or both. There is no default age"
        )
    if args.yes and not args.apply:
        raise _UsageError("--yes confirms --apply, and --apply was not given")
    moment = now()
    request = _request(args, moment)
    path, scope = settings.database_path(), settings.scope()
    if not has_prunable_tables(path):
        return _say(args, out, request, PruneResult(), applied=False, note="there are no tasks")
    if (
        request.agent_id is not None
        and SQLiteAgentStore(path, read_only=True).get_agent(scope, request.agent_id) is None
    ):
        raise StorageError(f"there is no agent {request.agent_id} for {scope}")
    # The look: a store that can't write, and migrates nothing.
    found = SQLiteRetention(path, read_only=True).preview(scope, request)
    if not args.apply:
        return _say(args, out, request, found, applied=False)
    if found.empty:
        # Nothing to do, so no store that writes is opened and nothing is
        # recorded: an empty prune is not an event.
        return _say(args, out, request, found, applied=True)
    for line in _lines(request, found, removed=False):
        print(terminal_safe(line), file=err)
    approved, method = confirm(
        f"Remove this for {scope}? It can't be undone.",
        stdin=stdin,
        err=err,
        assume_yes=args.yes,
    )
    if not approved:
        reason = (
            "there is no terminal to ask on: use --yes to confirm"
            if method == "non_interactive"
            else "not confirmed"
        )
        print(f"Nothing was removed ({reason}).", file=err)
        return EXIT_FAILED
    removed = _remove(path, settings, request, method, found)
    code = _say(args, out, request, removed, applied=True)
    if removed.beyond:
        # Not an error: everything that was shown and confirmed is gone.
        print(
            "note: more tasks can be removed now than were shown (a trigger chain ended, or "
            "a schedule moved on, while this ran). They were left: run the command again to "
            "see them.",
            file=err,
        )
    if removed.skipped:
        print(
            terminal_safe(
                f"error: {removed.skipped} task(s) could not be removed and are still there, "
                "whole: the database refused something about each (a row that points at it, "
                "or an error while it was removed). Everything else was removed"
            ),
            file=err,
        )
        return EXIT_FAILED
    return code


def _request(args: argparse.Namespace, moment: datetime) -> PruneRequest:
    def before(text: str | None, option: str) -> datetime | None:
        return None if text is None else moment - timedelta(seconds=age_seconds(text, option))

    try:
        return PruneRequest(
            tasks_before=before(args.older_than, "--older-than"),
            events_before=before(args.events_older_than, "--events-older-than"),
            agent_id=args.agent,
        )
    except ValueError as exc:
        raise _UsageError("--agent must be the ID of an agent") from exc


def _remove(
    path: Path, settings: Settings, request: PruneRequest, method: str, shown: PruneResult
) -> PruneResult:
    """Every batch of one prune, each a write of its own with its record,
    and a pause between two of them in which nothing is held.

    ``shown`` is what the person confirmed. The first batch refuses the
    prune if more would go now. Each batch may remove only as many tasks as
    ``shown`` still covers.
    """
    store = SQLiteRetention(path)
    total = PruneResult()
    for number in range(_MAX_BATCHES):
        if number:
            pause()
        batch = store.prune(
            settings.scope(),
            request,
            actor=security.actor(),
            confirmation=method,
            limit=BATCH,
            cursor=total.cursor,
            events_cursor=total.events_cursor,
            shown=None if number else shown,
            most_tasks=max(shown.tasks - total.tasks, 0),
        )
        total = total.plus(batch)
        if not batch.more:
            break
    return total


def _lines(request: PruneRequest, result: PruneResult, *, removed: bool) -> list[str]:
    verb = "Removed" if removed else "Would remove"
    lines: list[str] = []
    if request.tasks_before is not None:
        statuses = ", ".join(f"{count} {status}" for status, count in result.by_status)
        lines.append(
            f"{verb} {result.tasks} task(s) that ended before "
            f"{request.tasks_before:%Y-%m-%d %H:%M} UTC"
            + (f" ({statuses})" if statuses else "")
            + f", with {result.runs} run(s)"
        )
    if request.events_before is not None:
        lines.append(
            f"  stored events of tasks that ended before "
            f"{request.events_before:%Y-%m-%d %H:%M} UTC go, and those tasks stay"
        )
    lines.append(f"  stored events:  {result.events}")
    if request.agent_id is not None:
        lines.append(f"  only agent:     {request.agent_id}")
    if result.keys:
        lines.append(
            f"  dedupe keys:    {result.keys} stay taken: a pruned task's key is never free again"
        )
    if result.kept_chain or result.kept_latest:
        lines.append(
            f"  kept back:      {result.kept_chain} in a trigger chain that is still going, "
            f"{result.kept_latest} the newest task of a schedule or a trigger"
        )
    lines.append(
        "  never touched:  the audit log, the usage ledger, and every queued or running task"
    )
    return lines


def _say(
    args: argparse.Namespace,
    out: TextIO,
    request: PruneRequest,
    result: PruneResult,
    *,
    applied: bool,
    note: str = "",
) -> int:
    removed = applied and not result.empty
    if args.json:
        shown = {
            "applied": removed,
            "tasks_before": None
            if request.tasks_before is None
            else request.tasks_before.isoformat(),
            "events_before": (
                None if request.events_before is None else request.events_before.isoformat()
            ),
            "agent": request.agent_id,
            "tasks": result.tasks,
            "by_status": dict(result.by_status),
            "runs": result.runs,
            "events": result.events,
            "kept_back": {"chain": result.kept_chain, "newest": result.kept_latest},
            "keys_kept": result.keys,
            "skipped": result.skipped,
            "more_than_shown": result.beyond,
        }
        print(json.dumps(shown, indent=2), file=out)
        return EXIT_OK
    if result.empty:
        why = f": {note}" if note else ""
        print(f"Nothing to remove{why}.", file=out)
        if result.kept_chain or result.kept_latest:
            for line in _lines(request, result, removed=False)[-2:-1]:
                print(terminal_safe(line), file=out)
        return EXIT_OK
    for line in _lines(request, result, removed=removed):
        print(terminal_safe(line), file=out)
    if removed:
        print(
            "  The database file keeps its size: the freed space is reused by what is stored next.",
            file=out,
        )
    else:
        print("Nothing was removed. Add --apply to remove this.", file=out)
    return EXIT_OK
