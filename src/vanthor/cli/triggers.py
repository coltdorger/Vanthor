"""``vanthor agents trigger``: a task that follows another (ADR-0020, slice 3).

A trigger says "when a task of agent A ends as completed (or failed, or
either), queue this objective for agent B". Nothing here runs anything. The
queue applies the rule when a worker records the end of a task, and from
then on the follow-up is a task like any other.

Who can change a trigger: a person, with these commands. No tool reads or
changes one, and model output is never an argument here. What a trigger is
made of is all typed by that person: two agents that exist, one of three
endings, and a fixed objective. Nothing of the task that ended is passed on.

* **Storing a trigger widens what runs with nobody watching**, so it is
  confirmed: typed on a terminal, or ``--yes`` without one. So is changing
  one, and enabling a disabled one. What is being authorized is printed
  before the question, with the tools of the agent that will run it.
  Disabling is not asked about: it only takes away.
* **Every change is written to the audit log** in the same transaction: the
  trigger, its two agents, the ending, and a digest of its objective, keyed
  with the audit key of this database.
* **A stored row that is not valid can still be seen and switched off.**
* **A trigger is never removed.** The tasks it queued name it.
* **Nothing here creates a database.** A trigger is between two agents, and
  an agent's ``create`` is what creates one.
"""

from __future__ import annotations

import argparse
import json
import re
from datetime import UTC, datetime
from pathlib import Path
from typing import TextIO

from vanthor.cli import secrets as secrets_cli
from vanthor.cli import security
from vanthor.cli.approval import confirm
from vanthor.cli.worker import indented, read_store
from vanthor.config.settings import Settings
from vanthor.core.errors import StorageError
from vanthor.memory.agents import (
    MAX_ATTEMPTS,
    MAX_CHAIN_DEPTH,
    MAX_CHAIN_TASKS,
    AgentRecord,
)
from vanthor.memory.sqlite_agents import has_agent_tables
from vanthor.memory.sqlite_triggers import SQLiteTriggerStore, has_trigger_table
from vanthor.memory.store import IDENTIFIER_PATTERN
from vanthor.memory.triggers import TRIGGER_ON, InvalidTrigger, TriggerOn, TriggerRecord
from vanthor.observability.events import terminal_safe

EXIT_OK, EXIT_FAILED, EXIT_USAGE = 0, 1, 2
MAX_OBJECTIVE_SHOWN = 60
# Where an objective that spans lines continues: right of every label.
_CONTINUATION = " " * 16
BOUNDS = (
    f"a chain of triggered tasks is at most {MAX_CHAIN_DEPTH} follow-ups deep and "
    f"{MAX_CHAIN_TASKS} tasks in all, and one task sets a trigger off once"
)


class TriggerUsageError(Exception):
    """What was typed can't be used. Nothing was changed."""


def open_trigger_store(path: Path) -> SQLiteTriggerStore:
    """The one place the CLI chooses the trigger backend."""
    return SQLiteTriggerStore(path)


def read_trigger_store(path: Path) -> SQLiteTriggerStore:
    """The triggers, for a look: it creates nothing, migrates nothing and
    can't write (ADR-0020, section 11.7)."""
    return SQLiteTriggerStore(path, read_only=True)


def add_parser(actions: argparse._SubParsersAction[argparse.ArgumentParser]) -> None:
    trigger = actions.add_parser(
        "trigger",
        help="follow-up tasks: when a task of one agent ends, queue a fixed objective for "
        "another agent",
    )
    verbs = trigger.add_subparsers(dest="trigger_action", required=True)

    add = verbs.add_parser(
        "add", help="store a trigger between two agents (asks first). It starts enabled"
    )
    add.add_argument("trigger", metavar="ID", help="the trigger's name")
    add.add_argument("source", metavar="SOURCE", help="the agent whose tasks set it off")
    add.add_argument(
        "on",
        metavar="ON",
        choices=TRIGGER_ON,
        help="which ending sets it off: completed, failed, or any (either of the two)",
    )
    add.add_argument("target", metavar="TARGET", help="the agent the follow-up task is for")
    add.add_argument(
        "objective",
        help="what TARGET should accomplish, each time. A fixed text: nothing of the task "
        "that ended is added to it",
    )

    update = verbs.add_parser("update", help="change a trigger (asks first)")
    update.add_argument("trigger", metavar="ID")
    update.add_argument("--on", choices=TRIGGER_ON, help="which ending sets it off")
    update.add_argument("--objective", help="what the follow-up task asks for")
    for parser in (add, update):
        parser.add_argument(
            "--max-attempts",
            type=int,
            metavar="N",
            help="how many attempts each of its tasks may have (default: the agent's)",
        )

    listing = verbs.add_parser("list", help="the triggers of this workspace")
    listing.add_argument("--agent", metavar="AGENT", help="only those from or for this agent")
    show = verbs.add_parser("show", help="one trigger: its agents, its objective, its firings")
    show.add_argument("trigger", metavar="ID")
    for parser in (listing, show):
        parser.add_argument("--json", action="store_true", help="print JSON")

    enable = verbs.add_parser("enable", help="let a disabled trigger fire again (asks first)")
    disable = verbs.add_parser(
        "disable",
        help="keep a trigger from queuing anything. Tasks it queued are untouched. Works by "
        "the ID alone, also for a stored trigger that is not valid",
    )
    for parser in (enable, disable):
        parser.add_argument("trigger", metavar="ID")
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
        if args.trigger_action == "add":
            return _add(args, settings, out, err, stdin)
        if args.trigger_action == "update":
            return _update(args, settings, out, err, stdin)
        if args.trigger_action == "enable":
            return _enable(args, settings, out, err, stdin)
        if args.trigger_action == "disable":
            return _disable(args, settings, out)
        return _view(args, settings, out)
    except TriggerUsageError as exc:
        print(terminal_safe(f"error: {exc}"), file=err)
        return EXIT_USAGE
    except StorageError as exc:
        print(terminal_safe(f"error: {exc.message}"), file=err)
        return EXIT_FAILED


# ---------------------------------------------------------------- reading
def _store(settings: Settings) -> SQLiteTriggerStore | None:
    """The store to look with, or None when there is nothing to read.

    Opened for reading only: looking creates no database and brings no older
    one up to date, and this store can't write. ``add``, ``update`` and
    ``enable`` look with it too, for everything they check and show before
    their question. The store that writes (:func:`open_trigger_store`) is
    opened after the answer, and that is what migrates an older database.
    """
    path = settings.database_path()
    return read_trigger_store(path) if has_trigger_table(path) else None


def _agent(settings: Settings, agent_id: str) -> AgentRecord:
    """An agent, looked up without changing anything."""
    path, scope = settings.database_path(), settings.scope()
    agent = read_store(path).get_agent(scope, agent_id) if has_agent_tables(path) else None
    if agent is None:
        raise StorageError(f"there is no agent {agent_id} for {scope}")
    return agent


def _trigger(settings: Settings, trigger_id: str) -> TriggerRecord:
    """A stored trigger, looked up without changing anything. A database
    without the triggers' table has none."""
    store = _store(settings)
    trigger = None if store is None else store.get_trigger(settings.scope(), trigger_id)
    if trigger is None:
        raise StorageError(f"there is no trigger {trigger_id} for {settings.scope()}")
    return trigger


def queuing_for(settings: Settings, agent_id: str) -> list[str]:
    """One line for each enabled trigger that queues tasks for ``agent_id``.
    For the question of ``agents enable`` and ``agents update``: what the
    agent may do is what these follow-ups run with. Reads only, and leaves
    out a stored row that is not valid (it never fires)."""
    store = _store(settings)
    if store is None:
        return []
    return [
        f"  trigger {trigger.id} is enabled: it queues a task for this agent each time a "
        f"task of agent {trigger.source_agent_id} ends as {_ending(trigger.on)}"
        for trigger in store.list_stored(settings.scope(), agent_id=agent_id)
        if isinstance(trigger, TriggerRecord)
        and trigger.status == "enabled"
        and trigger.target_agent_id == agent_id
    ]


def _digest_key(settings: Settings, *, required: bool = True) -> bytes | None:
    """The audit key of this database, for the digest of an objective.
    ``required`` False: None when the key file can't be used, for the one
    command that must depend on nothing but the database."""
    try:
        return security.open_argument_key(settings.database_path())
    except StorageError:
        if required:
            raise
        return None


def _view(args: argparse.Namespace, settings: Settings, out: TextIO) -> int:
    store, scope = _store(settings), settings.scope()
    if args.trigger_action == "list":
        # Every stored row, also one that is not valid: a row a person can't
        # see is one they can't switch off.
        triggers = () if store is None else store.list_stored(scope, agent_id=args.agent)
        if args.json:
            shown = {"triggers": [trigger_json(trigger) for trigger in triggers]}
            print(json.dumps(shown, indent=2), file=out)
            return EXIT_OK
        print(terminal_safe(f"Triggers for {scope}:"), file=out)
        if not triggers:
            print(
                '  (none: `vanthor agents trigger add ID SOURCE completed TARGET "..."` adds one)',
                file=out,
            )
        for trigger in triggers:
            print(terminal_safe(_trigger_line(trigger)), file=out)
        return EXIT_OK
    stored = () if store is None else store.list_stored(scope)
    found = next((trigger for trigger in stored if trigger.id == args.trigger), None)
    if found is None:
        raise StorageError(f"there is no trigger {args.trigger} for {scope}")
    if args.json:
        print(json.dumps(trigger_json(found), indent=2), file=out)
        return EXIT_OK
    if isinstance(found, InvalidTrigger):
        for line in (
            f"Trigger {found.id} ({found.status}, NOT VALID)",
            f"  stored as:      {found.source_agent_id} / {found.on} / {found.target_agent_id}",
            "  problem:        the stored row is not a trigger this VANTHOR can read (a field "
            "was not written by a command). It never fires",
            f"  to silence it:  `vanthor agents trigger disable {found.id}`",
        ):
            print(terminal_safe(line), file=out)
        print(f"  objective:      {_indented(found.objective)}", file=out)
        return EXIT_OK
    for line in (
        *_trigger_lines(found.id, found.source_agent_id, found.on, found.target_agent_id, found),
        f"  each task:      {_attempts_text(found.max_attempts)}",
        f"  tasks queued:   {found.fired}, and {found.skipped} time(s) it was due and queued "
        "nothing (`vanthor audit list` has each reason)",
        f"  last task:      {found.last_task_id or 'none'}"
        + (f", queued {_stamp(found.last_fired_at)} UTC" if found.last_fired_at else ""),
        f"  bounds:         {BOUNDS}",
    ):
        print(terminal_safe(line), file=out)
    print(f"  objective:      {_indented(found.objective)}", file=out)
    return EXIT_OK


# ---------------------------------------------------------------- changes
def _attempts(args: argparse.Namespace) -> int | None:
    if args.max_attempts is not None and not 1 <= args.max_attempts <= MAX_ATTEMPTS:
        raise TriggerUsageError(f"--max-attempts must be between 1 and {MAX_ATTEMPTS}")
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


def _preview(
    trigger_id: str,
    source: str,
    on: str,
    target: AgentRecord,
    attempts: int | None,
    objective: str,
    err: TextIO,
) -> None:
    """What is being authorized, on the screen before the question: the
    rule, and what the agent that will run its tasks may do."""
    config = target.config
    for line in (
        *_trigger_lines(trigger_id, source, on, target.id),
        f"  its agent:      {target.id} ({target.status}); tools: "
        f"{', '.join(config.tools) or 'none'}; approved beforehand, every call: "
        f"{', '.join(config.preapproved) or 'none'}",
        f"  each task:      {_attempts_text(attempts)}",
        f"  bounds:         {BOUNDS}",
        "  passed on:      nothing. The task that ended gives the follow-up no text",
    ):
        print(terminal_safe(line), file=err)
    print(f"  objective:      {_indented(objective)}", file=err)


def _add(
    args: argparse.Namespace, settings: Settings, out: TextIO, err: TextIO, stdin: TextIO
) -> int:
    scope = settings.scope()
    # Everything that can be wrong with what was typed is said before
    # anything is shown: a preview is of something that can be stored.
    if re.fullmatch(IDENTIFIER_PATTERN, args.trigger) is None:
        raise TriggerUsageError(
            "a trigger ID must be 1 to 64 letters, digits, dots, dashes or underscores, "
            "and start with a letter or a digit"
        )
    attempts = _attempts(args)
    if not args.objective.strip():
        raise TriggerUsageError("the objective must not be empty")
    if secrets_cli.workspace_cleaner(settings)(args.objective) != args.objective:
        raise TriggerUsageError("the objective contains a known credential")
    if args.source == args.target:
        raise TriggerUsageError(
            "a trigger can't queue a task for the agent that sets it off: running a task "
            "again is what --max-attempts is for"
        )
    _agent(settings, args.source)
    target = _agent(settings, args.target)
    # Looked up with the store that only reads. A database from before
    # triggers has none, and is brought up to date by the write below, after
    # the question: a typo or a "no" leaves it as it was.
    reader = _store(settings)
    if reader is not None and any(
        stored.id == args.trigger for stored in reader.list_stored(scope)
    ):
        raise StorageError(
            f"there already is a trigger {args.trigger} for {scope}: "
            f"`vanthor agents trigger update {args.trigger}` changes it"
        )
    on: TriggerOn = args.on
    _preview(args.trigger, args.source, on, target, attempts, args.objective, err)
    method = _confirmed(
        f"Store trigger {args.trigger} for {scope}? Every time a task of agent {args.source} "
        f"ends as {_ending(on)}, it queues this task for agent {args.target}, with nobody "
        "watching.",
        args,
        stdin,
        err,
    )
    if method is None:
        return EXIT_FAILED
    created = open_trigger_store(settings.database_path()).create_trigger(
        scope,
        args.trigger,
        source_agent_id=args.source,
        on=on,
        target_agent_id=args.target,
        objective=args.objective,
        max_attempts=attempts,
        actor=security.actor(),
        confirmation=method,
        digest_key=_digest_key(settings),
    )
    print(
        terminal_safe(
            f"Stored trigger {created.id}: {created.source_agent_id} ({created.on}) -> "
            f"{created.target_agent_id}."
        ),
        file=out,
    )
    print(
        "  It applies to tasks that end from now on. A worker queues and runs the follow-up: "
        "`vanthor agents run-due` or `vanthor agents work`.",
        file=out,
    )
    return EXIT_OK


def _update(
    args: argparse.Namespace, settings: Settings, out: TextIO, err: TextIO, stdin: TextIO
) -> int:
    scope = settings.scope()
    attempts = _attempts(args)
    existing = _trigger(settings, args.trigger)
    on: TriggerOn = existing.on if args.on is None else args.on
    objective = existing.objective if args.objective is None else args.objective
    if not objective.strip():
        raise TriggerUsageError("the objective must not be empty")
    if secrets_cli.workspace_cleaner(settings)(objective) != objective:
        raise TriggerUsageError("the objective contains a known credential")
    new_attempts = existing.max_attempts if attempts is None else attempts
    if (on, objective, new_attempts) == (existing.on, existing.objective, existing.max_attempts):
        print(
            terminal_safe(f"Nothing to change: trigger {existing.id} is already like that."),
            file=out,
        )
        return EXIT_OK
    target = _agent(settings, existing.target_agent_id)
    _preview(existing.id, existing.source_agent_id, on, target, new_attempts, objective, err)
    method = _confirmed(f"Change trigger {existing.id} for {scope} to this?", args, stdin, err)
    if method is None:
        return EXIT_FAILED
    updated = open_trigger_store(settings.database_path()).update_trigger(
        scope,
        existing.id,
        expected_revision=existing.revision,
        on=on,
        objective=objective,
        max_attempts=attempts,
        actor=security.actor(),
        confirmation=method,
        digest_key=_digest_key(settings),
    )
    print(terminal_safe(f"Changed trigger {updated.id}."), file=out)
    return EXIT_OK


def _enable(
    args: argparse.Namespace, settings: Settings, out: TextIO, err: TextIO, stdin: TextIO
) -> int:
    scope = settings.scope()
    trigger = _trigger(settings, args.trigger)
    if trigger.status == "enabled":
        print(
            terminal_safe(f"Nothing to change: trigger {trigger.id} is already enabled."),
            file=out,
        )
        return EXIT_OK
    # As for `add`: it may have been stored long ago, or by someone else,
    # and its agent may have been given other tools since.
    target = _agent(settings, trigger.target_agent_id)
    _preview(
        trigger.id,
        trigger.source_agent_id,
        trigger.on,
        target,
        trigger.max_attempts,
        trigger.objective,
        err,
    )
    method = _confirmed(
        f"Enable trigger {trigger.id} for {scope}? Every time a task of agent "
        f"{trigger.source_agent_id} ends as {_ending(trigger.on)}, it queues this task for "
        f"agent {trigger.target_agent_id}, with nobody watching.",
        args,
        stdin,
        err,
    )
    if method is None:
        return EXIT_FAILED
    open_trigger_store(settings.database_path()).update_trigger(
        scope,
        trigger.id,
        expected_revision=trigger.revision,
        status="enabled",
        actor=security.actor(),
        confirmation=method,
        digest_key=_digest_key(settings),
    )
    print(
        terminal_safe(
            f"Trigger {trigger.id} is enabled. It applies to tasks that end from now on: "
            "what ended while it was off sets nothing off."
        ),
        file=out,
    )
    return EXIT_OK


def _disable(args: argparse.Namespace, settings: Settings, out: TextIO) -> int:
    """Switch a trigger off, by its ID and nothing else. The row is not read
    as a trigger first: one that does not validate is exactly the one a
    person needs to be able to switch off."""
    scope, path = settings.scope(), settings.database_path()
    if not has_trigger_table(path):
        raise StorageError(f"there is no trigger {args.trigger} for {scope}")
    changed = open_trigger_store(path).disable_trigger(
        scope,
        args.trigger,
        actor=security.actor(),
        digest_key=_digest_key(settings, required=False),
    )
    if not changed:
        print(
            terminal_safe(f"Nothing to change: trigger {args.trigger} is already disabled."),
            file=out,
        )
        return EXIT_OK
    print(
        terminal_safe(
            f"Trigger {args.trigger} is disabled. It queues nothing. A task it already queued "
            "is not cancelled by this: `vanthor agents cancel TASK_ID` does that."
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
    further lines right of every label and marked as continuations."""
    return indented(text, _CONTINUATION)


def _ending(on: str) -> str:
    return "completed or failed" if on == "any" else on


def _attempts_text(max_attempts: int | None) -> str:
    if max_attempts is None:
        return "as many attempts as the agent gives a task"
    return f"at most {max_attempts} attempt(s)"


def _trigger_lines(
    trigger_id: str, source: str, on: str, target: str, stored: TriggerRecord | None = None
) -> list[str]:
    return [
        f"Trigger {trigger_id}" + (f" ({stored.status})" if stored is not None else ""),
        f"  when:           a task of agent {source} ends as {_ending(on)}",
        f"  then:           one task is queued for agent {target}",
    ]


def _trigger_line(trigger: TriggerRecord | InvalidTrigger) -> str:
    objective = " ".join(trigger.objective.split())
    if len(objective) > MAX_OBJECTIVE_SHOWN:
        objective = objective[: MAX_OBJECTIVE_SHOWN - 3] + "..."
    if isinstance(trigger, InvalidTrigger):
        return (
            f"  {trigger.id:<20} {trigger.status:<9} NOT VALID: never fires "
            f"(`vanthor agents trigger show {trigger.id}`)  {objective}"
        )
    rule = f"{trigger.source_agent_id} ({trigger.on}) -> {trigger.target_agent_id}"
    return f"  {trigger.id:<20} {trigger.status:<9} {rule:<40} {objective}"


def trigger_json(trigger: TriggerRecord | InvalidTrigger) -> dict[str, object]:
    if isinstance(trigger, InvalidTrigger):
        return {
            "id": trigger.id,
            "valid": False,
            "stored_source": trigger.source_agent_id,
            "stored_on": trigger.on,
            "stored_target": trigger.target_agent_id,
            "status": trigger.status,
            "objective": trigger.objective,
        }
    return {
        "id": trigger.id,
        "valid": True,
        "source": trigger.source_agent_id,
        "on": trigger.on,
        "target": trigger.target_agent_id,
        "status": trigger.status,
        "max_attempts": trigger.max_attempts,
        "objective": trigger.objective,
        "tasks_queued": trigger.fired,
        "skipped": trigger.skipped,
        "last_task": trigger.last_task_id or None,
        "last_fired_at": _iso(trigger.last_fired_at),
        "max_chain_depth": MAX_CHAIN_DEPTH,
        "max_chain_tasks": MAX_CHAIN_TASKS,
        "passes_on": None,
        "created_at": _iso(trigger.created_at),
        "updated_at": _iso(trigger.updated_at),
    }
