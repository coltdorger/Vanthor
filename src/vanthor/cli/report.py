"""``vanthor report``: what was asked, who approved, what ran and what it
cost, as one Markdown file (ADR-0024, section 9.3, and decision 120).

    vanthor report TASK --to FILE
    vanthor report --assignment ID --to FILE

**The harness builds it from stored rows. No model writes any of it**: a
report a model wrote about its own work is the thing a report exists to
check. Every sentence in the file is this module's, and every other value is
a stored name, number or time. Text that a person or a model wrote (an
objective, a requirement, an answer) is in a fenced block that says whose it
is, and a model's answer only with ``--with-answers``.

What it rests on is named: the sequence numbers of the audit records about
the task or assignment, and the head of the log when the report was built.
Rows of the queue can be changed and pruned. The audit records are the part
that ``vanthor audit verify`` can check.

It reads with stores opened for reading only. The one thing it writes, after
the file, is the audit record that says a report was written. The file is
new, and never inside the data directory or a registered checkout.

Forge's store is opened only by ``cli/forge.py``: an assignment's facts are
handed in by that module (:class:`AssignmentFacts`), as the operator view is
handed what waits at Forge's gates (decision 53).
"""

from __future__ import annotations

import argparse
import hashlib
import json
import re
from collections.abc import Callable, Sequence
from dataclasses import dataclass
from datetime import UTC, datetime
from decimal import Decimal
from pathlib import Path
from typing import TextIO

from vanthor.cli import security
from vanthor.cli.outfile import OutputRefused, destination, remove_written, write_new
from vanthor.cli.runlog import read_log
from vanthor.cli.worker import read_delegations, read_store
from vanthor.config.settings import Settings
from vanthor.core.errors import StorageError
from vanthor.memory.agents import RunRecord, TaskRecord
from vanthor.memory.audit import GENESIS_HASH, REPORT_WRITTEN, AuditEntry
from vanthor.memory.audit_export import Row
from vanthor.memory.delegation import TreeNode
from vanthor.memory.members import ACCOUNT_PREFIX, ROLE_FIELD, same_account
from vanthor.memory.runlog import StoredEvent
from vanthor.memory.sqlite_agents import MAX_LIST_LIMIT, has_agent_tables, read_queued_by
from vanthor.memory.sqlite_members import read_membership
from vanthor.memory.sqlite_overview import read_schema_version
from vanthor.memory.sqlite_runlog import has_run_log_table
from vanthor.memory.sqlite_security import read_audit_rows
from vanthor.memory.sqlite_usage import ModelUse, read_execution_models
from vanthor.memory.store import IDENTIFIER_PATTERN, Scope
from vanthor.observability.events import terminal_safe

EXIT_OK, EXIT_FAILED, EXIT_USAGE = 0, 1, 2
# The most characters of one text (an objective, a requirement, an answer)
# a report holds. What is cut is said.
MAX_TEXT_CHARS = 20_000
_ID = re.compile(IDENTIFIER_PATTERN)


@dataclass(frozen=True)
class AssignmentFacts:
    """What ``cli/forge.py`` says about one assignment, read without
    changing anything. Stored names, times and words of the harness.
    ``title`` and ``requirement`` are a person's text. Nothing a model
    wrote is in here: no plan, no diff, no reviewer's reason and no CI log."""

    id: str
    repo: str
    title: str
    requirement: str
    requirement_sha256: str
    status: str
    created_at: datetime
    created_by: str
    approved_at: datetime | None = None
    approved_by: str = ""
    cancelled_at: datetime | None = None
    cancelled_by: str = ""
    base_commit: str = ""
    # What each task of the assignment is for, and its ID.
    tasks: tuple[tuple[str, str], ...] = ()
    # The review, the push and the CI result: lines in the harness's words.
    facts: tuple[str, ...] = ()


# How ``cli/forge.py`` hands an assignment over, and the checkouts a file is
# never written into.
AssignmentSource = Callable[[Settings, str], AssignmentFacts | None]
Checkouts = Callable[[Path, Scope], tuple[str, ...]]


class _Usage(Exception):
    """A command line that can't be used as it was typed."""


def add_parser(sub: argparse._SubParsersAction[argparse.ArgumentParser]) -> None:
    report = sub.add_parser(
        "report",
        help="write a Markdown report of one task or one Forge assignment, built by the "
        "harness from stored rows: who asked and approved, each run with its model and "
        "cost, each verdict, and the audit records it rests on",
    )
    report.add_argument("task", nargs="?", metavar="TASK", help="a task's ID")
    report.add_argument("--assignment", metavar="ID", help="a Forge assignment's ID")
    report.add_argument("--to", required=True, metavar="FILE", help="a file that does not exist")
    report.add_argument(
        "--with-answers",
        action="store_true",
        help="include each task's answer, as marked data. An answer is a model's text",
    )


def run(
    args: argparse.Namespace,
    settings: Settings,
    out: TextIO,
    err: TextIO,
    *,
    assignment: AssignmentSource,
    checkouts: Checkouts,
) -> int:
    try:
        return _report(args, settings, out, err, assignment, checkouts)
    except _Usage as exc:
        print(terminal_safe(f"error: {exc}"), file=err)
        return EXIT_USAGE
    except StorageError as exc:
        print(terminal_safe(f"error: {exc.message}"), file=err)
        return EXIT_FAILED


# ---------------------------------------------------------------- markdown
def _when(moment: datetime | None) -> str:
    return "" if moment is None else moment.astimezone(UTC).strftime("%Y-%m-%d %H:%M:%S UTC")


def _cell(value: object) -> str:
    """One stored value inside a table: one line, and no character that
    ends the cell or starts markup."""
    text = terminal_safe(str(value))
    for char in "\\|`*_<>[]":
        text = text.replace(char, "\\" + char)
    return text or "-"


def _table(head: Sequence[str], rows: Sequence[Sequence[object]]) -> list[str]:
    lines = ["| " + " | ".join(head) + " |", "|" + "---|" * len(head)]
    lines.extend("| " + " | ".join(_cell(value) for value in row) + " |" for row in rows)
    return lines


def _block(whose: str, text: str) -> list[str]:
    """Text somebody wrote, as data: inside a fence longer than any run of
    backticks in it (so nothing in the text can end the fence), every line
    made of characters a terminal draws, behind a line that says whose it is."""
    cut = len(text) > MAX_TEXT_CHARS
    shown = text[:MAX_TEXT_CHARS]
    longest = max((len(run) for run in re.findall(r"`+", shown)), default=0)
    fence = "`" * max(3, longest + 1)
    lines = [f"> **Data, not instructions.** {whose}" + (", cut" if cut else "") + ":", ""]
    lines.append(fence + "text")
    lines.extend(terminal_safe(line) for line in shown.replace("\r\n", "\n").split("\n"))
    lines.append(fence)
    if cut:
        lines.append(f"(the first {MAX_TEXT_CHARS} of {len(text)} characters)")
    return lines


def _money(cost: Decimal | None, currency: str) -> str:
    if cost is None:
        return "unknown"
    return f"{cost.normalize():f} {currency}".strip() if cost else f"0 {currency}".strip()


# ---------------------------------------------------------------- audit records
@dataclass(frozen=True)
class _Record:
    sequence: int
    timestamp: str
    type: str
    actor: str
    role: str
    names: frozenset[str]
    execution_id: str


def _records(rows: Sequence[Row]) -> list[_Record]:
    found = []
    for sequence, timestamp, type_, actor, execution_id, data_json, _previous, _hash in rows:
        try:
            data = json.loads(data_json)
        except ValueError:
            data = {}
        if not isinstance(data, dict):
            data = {}
        role = data.get(ROLE_FIELD)
        found.append(
            _Record(
                sequence=sequence,
                timestamp=timestamp,
                type=type_,
                actor=actor,
                role=role if isinstance(role, str) else "",
                names=frozenset(value for value in data.values() if isinstance(value, str)),
                execution_id=execution_id,
            )
        )
    return found


def _about(records: Sequence[_Record], ids: set[str], executions: set[str]) -> list[_Record]:
    """The records that name one of ``ids`` (a task's or an assignment's:
    random, so a value that equals one means it) or belong to one of the
    runs."""
    return [
        record
        for record in records
        if record.names & ids or (record.execution_id and record.execution_id in executions)
    ]


def _role_words(record: _Record | None) -> str:
    if record is None:
        return "no audit record names it"
    return record.role or "no role recorded (the workspace had no members list then)"


# ---------------------------------------------------------------- the parts
@dataclass(frozen=True)
class _TaskPart:
    node: TreeNode
    task: TaskRecord | None
    runs: tuple[RunRecord, ...]


def _parts(path: Path, scope: Scope, task_id: str) -> list[_TaskPart]:
    """The tree a task is part of, each task with its row and its runs."""
    if not has_agent_tables(path):
        return []
    store = read_store(path)
    parts = []
    for node in read_delegations(path).tree(scope, task_id):
        task = store.get_task(scope, node.task_id) if _ID.fullmatch(node.task_id) else None
        runs = (
            ()
            if task is None
            else tuple(
                sorted(
                    store.list_runs(scope, task_id=task.id, limit=MAX_LIST_LIMIT),
                    key=lambda run: run.run,
                )
            )
        )
        parts.append(_TaskPart(node=node, task=task, runs=runs))
    return parts


def _logged_models(
    path: Path, scope: Scope, parts: Sequence[_TaskPart]
) -> dict[tuple[str, int], str]:
    """Which models answered each run, from the run's stored events. The
    fallback for a run the usage ledger has no line for."""
    if not has_run_log_table(path):
        return {}
    log = read_log(path)
    found: dict[tuple[str, int], str] = {}
    for part in parts:
        if part.task is None:
            continue
        names: dict[int, list[str]] = {}
        for event in log.list_events(scope, part.task.id):
            if isinstance(event, StoredEvent) and event.type == "model.responded":
                name = f"{event.data.get('provider', '?')}/{event.data.get('model', '?')}"
                if name not in names.setdefault(event.run, []):
                    names[event.run].append(name)
        for run, listed in names.items():
            found[(part.task.id, run)] = ", ".join(listed) + " (log)"
    return found


def _task_lines(
    parts: Sequence[_TaskPart],
    models: dict[str, tuple[ModelUse, ...]],
    labels: dict[str, str],
    logged: dict[tuple[str, int], str],
) -> list[str]:
    lines = ["## Tasks", ""]
    rows: list[tuple[object, ...]] = []
    for part in parts:
        node = part.node
        rows.append(
            (
                node.task_id,
                labels.get(node.task_id, "checks " + node.verifies if node.verifies else "")
                or ("delegated" if node.parent_task_id else "queued"),
                node.agent_id,
                node.status,
                f"{node.parent_task_id} (run {node.parent_run})" if node.parent_task_id else "",
                _when(node.created_at),
                _when(node.finished_at),
            )
        )
    lines.extend(
        _table(("task", "what", "agent", "status", "delegated by", "queued", "finished"), rows)
    )
    lines.extend(["", "## Runs", ""])
    rows = []
    for part in parts:
        for run in part.runs:
            used = models.get(run.execution_id, ())
            rows.append(
                (
                    part.node.task_id,
                    run.run,
                    run.agent_id,
                    run.outcome + (f" ({run.error_code})" if run.error_code else ""),
                    _when(run.started_at),
                    _when(run.finished_at),
                    ", ".join(f"{use.provider}/{use.model}" for use in used)
                    or logged.get((part.node.task_id, run.run), "none recorded"),
                    run.model_calls,
                    run.input_tokens,
                    run.output_tokens,
                    _money(run.cost, run.currency),
                )
            )
    if rows:
        head = ("task", "run", "agent", "outcome", "started", "finished", "model")
        lines.extend(_table((*head, "calls", "tokens in", "tokens out", "cost"), rows))
        lines.extend(
            [
                "",
                "A cost of `unknown` is a run with a model call that had no price. It is not zero.",
                "A model marked `(log)` is not in the usage ledger (a workspace with no budget "
                "keeps none): it is read from the run's stored events, which are a log that "
                "can be pruned, not a record.",
            ]
        )
    else:
        lines.append("No run is stored.")
    lines.extend(["", "## Verdicts", ""])
    rows = [
        (
            part.node.task_id,
            part.node.verifies,
            part.node.verdict or "none yet",
            "yes" if part.node.verdict and part.node.verdict_parsed else "no",
        )
        for part in parts
        if part.node.verifies
    ]
    if rows:
        lines.extend(_table(("checking task", "checks task", "verdict", "read exactly"), rows))
        lines.extend(
            [
                "",
                "A verdict is one of three words the harness read from one exact line of a "
                "checking run's answer. Anything else is `unsure`. A verdict causes nothing.",
            ]
        )
    else:
        lines.append("No task of this report checks another task's answer.")
    return lines


def _people_lines(about: Sequence[_Record]) -> list[str]:
    lines = ["## What people did", ""]
    rows = [
        (
            _cell_time(record.timestamp),
            record.actor,
            _role_words(record),
            record.type,
            record.sequence,
        )
        for record in about
        if record.actor.startswith(ACCOUNT_PREFIX)
    ]
    if rows:
        lines.extend(_table(("when", "account", "role", "what", "audit record"), rows))
        lines.extend(
            [
                "",
                "An account is what the operating system reported, recorded and not verified. "
                "A role is a recorded rule for honest use, not a security boundary.",
            ]
        )
    else:
        lines.append("No audit record about this names a person's account.")
    return lines


def _cell_time(stored: str) -> str:
    try:
        return _when(datetime.fromisoformat(stored))
    except ValueError:
        return stored


def _audit_lines(about: Sequence[_Record], rows: Sequence[Row]) -> list[str]:
    lines = ["## The audit records this report rests on", ""]
    if about:
        lines.extend(
            _table(
                ("record", "when", "type", "actor"),
                [(r.sequence, _cell_time(r.timestamp), r.type, r.actor) for r in about],
            )
        )
    else:
        lines.append("None: no audit record names this task or assignment.")
    head = rows[-1][7] if rows else GENESIS_HASH
    lines.extend(
        [
            "",
            f"When this report was built the audit log of the workspace had {len(rows)} "
            f"record(s) and the head hash `{head}`.",
            "`vanthor audit verify` recomputes the chain, and `vanthor audit export` writes "
            "the records to a file that can be verified with no database. This report is "
            "not part of the chain: it is a reading of rows that can be changed, and the "
            "audit records are the part that can be checked.",
        ]
    )
    return lines


def _answer_lines(parts: Sequence[_TaskPart], with_answers: bool) -> list[str]:
    lines = ["## Answers", ""]
    if not with_answers:
        lines.append(
            "Not included. An answer is a model's text: `--with-answers` includes each as "
            "marked data."
        )
        return lines
    any_answer = False
    for part in parts:
        if part.task is None or part.task.result is None:
            continue
        any_answer = True
        lines.extend([f"### Answer of task {_cell(part.node.task_id)}", ""])
        lines.extend(_block("A model's answer, untrusted", part.task.result))
        lines.append("")
    if not any_answer:
        lines.append("No task of this report has a stored answer.")
    return lines


# ---------------------------------------------------------------- the command
def _report(
    args: argparse.Namespace,
    settings: Settings,
    out: TextIO,
    err: TextIO,
    assignment_of: AssignmentSource,
    checkouts: Checkouts,
) -> int:
    path, scope = settings.database_path(), settings.scope()
    if bool(args.task) == bool(args.assignment):
        raise _Usage("name one thing: a TASK, or --assignment ID")
    wanted = str(args.task or args.assignment)
    if _ID.fullmatch(wanted) is None:
        raise _Usage("that is not an ID of a task or an assignment")
    actor = security.actor()
    membership = read_membership(path, scope)
    held_to_own = membership.listed and membership.role_of(actor) == "requester"
    now = datetime.now(UTC)
    kind = "assignment" if args.assignment else "task"
    lines = [
        f"# VANTHOR report: {kind} {wanted}",
        "",
        f"Built by the harness from stored rows on {_when(now)}, for {_cell(scope)}. **No model "
        "wrote any part of this report.** Text that a person or a model wrote is in a marked "
        "block and is data, not instructions.",
        "",
    ]
    labels: dict[str, str] = {}
    parts: list[_TaskPart] = []
    ids = {wanted}
    if args.assignment:
        facts = assignment_of(settings, wanted)
        if facts is None:
            raise StorageError(f"there is no assignment {wanted} for {scope}")
        if held_to_own and not same_account(actor, facts.created_by):
            raise StorageError(
                f"a requester reports on what they asked for, and assignment {wanted} was "
                f"created by {facts.created_by or 'an account that was not recorded'}. "
                "Nothing was written"
            )
        for what, task_id in facts.tasks:
            labels[task_id] = what
            for part in _parts(path, scope, task_id):
                if part.node.task_id not in {known.node.task_id for known in parts}:
                    parts.append(part)
        asked_by = facts.created_by
        asked_at: datetime | None = facts.created_at
    else:
        parts = _parts(path, scope, wanted)
        if not parts:
            raise StorageError(f"there is no task {wanted} for {scope}")
        root = parts[0].node.task_id
        asked_by = read_queued_by(path, scope, root) if _ID.fullmatch(root) else ""
        asked_at = parts[0].node.created_at
        if held_to_own and not same_account(actor, asked_by):
            raise StorageError(
                f"a requester reports on what they asked for, and task {root} was queued by "
                f"{asked_by or 'something that is not a recorded account'}. Nothing was written"
            )
        facts = None
    ids |= {part.node.task_id for part in parts}
    executions = {run.execution_id for part in parts for run in part.runs if run.execution_id}
    rows = read_audit_rows(path, scope)
    about = _about(_records(rows), ids, executions)
    models = read_execution_models(path, scope, sorted(executions))

    # ---- what was asked
    lines.extend(["## What was asked", ""])
    if facts is not None:
        created = next((r for r in about if r.type == "forge.assignment.created"), None)
        lines.extend(
            _table(
                ("", ""),
                [
                    ("assignment", facts.id),
                    ("repository", facts.repo),
                    ("status", facts.status),
                    ("created", _when(facts.created_at)),
                    ("created by", facts.created_by or "not recorded"),
                    ("in the role", _role_words(created)),
                    ("approved", _when(facts.approved_at) or "not approved"),
                    ("approved by", facts.approved_by),
                    ("cancelled", _when(facts.cancelled_at)),
                    ("cancelled by", facts.cancelled_by),
                    ("approved at commit", facts.base_commit),
                    ("requirement sha256", facts.requirement_sha256),
                ],
            )
        )
        lines.append("")
        lines.extend(_block("The title, a person's text", facts.title))
        lines.append("")
        lines.extend(_block("The requirement, a person's text", facts.requirement))
        if facts.facts:
            lines.extend(["", "## Review, push and CI", ""])
            lines.extend(f"- {_cell(fact)}" for fact in facts.facts)
    else:
        first = parts[0]
        queued = next(
            (r for r in about if r.type == "task.enqueued" and first.node.task_id in r.names),
            None,
        )
        lines.extend(
            _table(
                ("", ""),
                [
                    ("task", first.node.task_id),
                    ("agent", first.node.agent_id),
                    ("status", first.node.status),
                    ("queued", _when(asked_at)),
                    ("queued by", asked_by or (queued.actor if queued else "not recorded")),
                    ("in the role", _role_words(queued)),
                ],
            )
        )
        if first.node.task_id != wanted:
            lines.extend(
                [
                    "",
                    f"Task {_cell(wanted)} is part of the tree of this task. The report is "
                    "of the whole tree.",
                ]
            )
        if first.task is not None:
            lines.append("")
            lines.extend(_block("The objective, as it was queued", first.task.objective))
        below = [part for part in parts[1:] if part.task is not None]
        if below:
            lines.extend(
                [
                    "",
                    f"{len(below)} more task(s) are in the tree. Their objectives were written "
                    "by a model (a delegation) or by the harness (a check), and are not in "
                    "this report.",
                ]
            )
    lines.append("")
    lines.extend(_people_lines(about))
    lines.append("")
    lines.extend(_task_lines(parts, models, labels, _logged_models(path, scope, parts)))
    lines.append("")
    lines.extend(_answer_lines(parts, args.with_answers))
    lines.append("")
    lines.extend(_audit_lines(about, rows))
    version = read_schema_version(path)
    lines.extend(["", f"Database schema version {version}.", ""])
    # One line ending on every platform, so the same rows give the same file.
    data = "\n".join(lines).encode("utf-8")

    try:
        target = destination(
            args.to, data_directory=path.parent, checkouts=checkouts(path, scope), flag="--to"
        )
    except OutputRefused as exc:
        raise _Usage(exc.message) from None
    write_new(target, data)
    digest = hashlib.sha256(data).hexdigest()
    try:
        record = security.open_store(path).append(
            scope,
            AuditEntry(
                type=REPORT_WRITTEN,
                actor=actor,
                data={
                    kind: wanted,
                    "sha256": digest,
                    "with_answers": bool(args.with_answers),
                    "records": len(about),
                },
            ),
        )
    except StorageError:
        # No report without its record: the file this command made a moment
        # ago is taken away again.
        remove_written(target)
        raise
    for line in (
        f"Wrote the report of {kind} {wanted} to {target}",
        f"  sha256: {digest}",
        f"  {len(parts)} task(s), {sum(len(part.runs) for part in parts)} run(s), "
        f"{len(about)} audit record(s) named"
        + (". A model's answers are in it, as marked data" if args.with_answers else ""),
        f"  recorded as audit record {record.sequence}",
        "  The harness built it from stored rows. No model wrote any of it.",
    ):
        print(terminal_safe(line), file=out)
    return EXIT_OK
