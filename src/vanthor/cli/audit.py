"""``vanthor audit``: read this workspace's audit log and check its chain (ADR-0018).

There is no command that changes the log. ``list`` shows records and
``verify`` recomputes the hash chain.

What ``verify`` can tell you: whether any record was changed, removed from
the middle or reordered since it was written, by anyone who did not also
recompute every later hash. What it can't: whether the newest records were
cut off, or whether someone with write access to the file rewrote the whole
chain. Its output includes the head hash for that reason. Keep it somewhere
else and pass it back with ``--expect-head`` to notice a truncation.

``verify`` also compares the stored policy with the audit log. Every command
that changes the policy records the SHA-256 of the document it produced, so
the newest such record must name the policy that is stored now. If it does
not, the policy was changed by something that left no record (an edit of the
database file).

Neither command creates or migrates a database.

Since v0.8 (ADR-0024, section 9.3) three more, and still none that changes a
record:

``export --to FILE`` writes this workspace's records, with their chain
hashes, as JSON Lines, and a small manifest beside it (``FILE.manifest.json``).
It never overwrites, and writes nothing into the data directory or a
registered checkout. The export is itself an audit record. The log holds
tool names and hashes, never arguments or requirement text, so the file is
safer to hand on than the database is. It still holds the names of agents,
tools and accounts.

``verify FILE`` checks the chain inside such a file, **with no database**:
an auditor can run it on another machine. What it proves is what the log
always proved, that the records are consistent with each other.
Tamper-evident, not tamper-proof.

``retention`` states how long records are meant to be kept, and shows the
oldest record against it. **It is reported, not enforced: nothing in VANTHOR
deletes an audit record.**
"""

from __future__ import annotations

import argparse
import io
import json
import re
from collections.abc import Callable
from dataclasses import dataclass
from datetime import UTC, datetime, time, timedelta
from pathlib import Path
from typing import TextIO

from vanthor.cli import security
from vanthor.cli.approval import confirm
from vanthor.cli.outfile import OutputRefused, destination, remove_written, write_new
from vanthor.config.settings import Settings
from vanthor.core.errors import StorageError
from vanthor.memory import AuditRecord, ChainStatus, Scope
from vanthor.memory.audit import GENESIS_HASH, HASH_PATTERN
from vanthor.memory.audit_export import (
    MANIFEST_SUFFIX,
    MAX_EXPORT_BYTES,
    ExportUnreadable,
    Row,
    file_sha256,
    manifest,
    manifest_bytes,
    manifest_problems,
    parse,
    render,
    verify_run,
)
from vanthor.memory.members import MAX_KEEP_DAYS
from vanthor.memory.sqlite_members import read_membership, set_audit_keep_days
from vanthor.memory.sqlite_security import (
    has_security_tables,
    read_audit_rows,
    read_stored_policy,
)
from vanthor.observability.events import terminal_safe

EXIT_OK, EXIT_FAILED, EXIT_USAGE = 0, 1, 2
MAX_LIMIT = 10_000


def add_parser(sub: argparse._SubParsersAction[argparse.ArgumentParser]) -> None:
    audit = sub.add_parser("audit", help="list this workspace's audit records and verify them")
    actions = audit.add_subparsers(dest="action", required=True)

    listing = actions.add_parser("list", help="the newest audit records, oldest first")
    listing.add_argument("--limit", type=int, default=50, help="how many to show (default 50)")
    listing.add_argument(
        "--type", metavar="PREFIX", help="only types starting with this, e.g. 'plugin.'"
    )
    listing.add_argument("--json", action="store_true", help="print JSON")

    verify = actions.add_parser(
        "verify",
        help="recompute the hash chain of the whole log, or of an exported FILE with no database",
    )
    verify.add_argument(
        "file",
        nargs="?",
        metavar="FILE",
        help="an export written by `vanthor audit export`: checked by itself, and no "
        "database is opened",
    )
    verify.add_argument(
        "--manifest",
        metavar="PATH",
        help=f"the manifest to hold FILE against (default: FILE{MANIFEST_SUFFIX}, if it is there)",
    )
    verify.add_argument(
        "--expect-head",
        metavar="HASH",
        help="fail unless the newest record has this hash (one you noted earlier)",
    )
    verify.add_argument("--json", action="store_true", help="print JSON")

    export = actions.add_parser(
        "export",
        help="write this workspace's audit records to a new file, as JSON Lines with their "
        "chain hashes, and a manifest beside it. Deletes nothing",
    )
    export.add_argument(
        "--to", required=True, metavar="FILE", help="a file that does not exist yet"
    )
    export.add_argument(
        "--since",
        metavar="WHEN",
        help="from the first record at or after this (YYYY-MM-DD, or a full ISO time; UTC)",
    )
    export.add_argument(
        "--until",
        metavar="WHEN",
        help="to the last record at or before this (YYYY-MM-DD means the whole day; UTC)",
    )

    retention = actions.add_parser(
        "retention",
        help="state how long audit records are meant to be kept, and show the oldest record "
        "against it. Reported, not enforced: nothing deletes an audit record",
    )
    stated = retention.add_mutually_exclusive_group()
    stated.add_argument(
        "--days", type=int, metavar="N", help=f"keep records for N days (1 to {MAX_KEEP_DAYS})"
    )
    stated.add_argument("--clear", action="store_true", help="withdraw the statement")
    retention.add_argument(
        "--yes",
        action="store_true",
        help="with --days or --clear: confirm without being asked (needed when there is "
        "no terminal)",
    )
    retention.add_argument("--json", action="store_true", help="print JSON")


# The registered checkouts of a workspace, from the command that owns that
# store (``cli/forge.py``): an export is never written into one.
Checkouts = Callable[[Path, Scope], tuple[str, ...]]


def run(
    args: argparse.Namespace,
    settings: Settings,
    out: TextIO,
    err: TextIO,
    stdin: TextIO | None = None,
    *,
    checkouts: Checkouts | None = None,
) -> int:
    path, scope = settings.database_path(), settings.scope()
    if args.action == "verify" and args.file:
        return _verify_file(args, out, err)
    if args.action == "verify" and args.manifest:
        print("error: --manifest goes with a FILE to verify", file=err)
        return EXIT_USAGE
    if args.action in {"export", "retention"}:
        try:
            if args.action == "export":
                return _export(args, settings, out, err, checkouts)
            return _retention(args, settings, out, err, stdin)
        except _Usage as exc:
            print(terminal_safe(f"error: {exc}"), file=err)
            return EXIT_USAGE
        except StorageError as exc:
            print(terminal_safe(f"error: {exc.message}"), file=err)
            return EXIT_FAILED
    if args.action == "list" and not 1 <= args.limit <= MAX_LIMIT:
        print(f"error: --limit must be between 1 and {MAX_LIMIT}", file=err)
        return EXIT_USAGE
    expected = getattr(args, "expect_head", None)
    if expected is not None:
        expected = expected.strip().lower()
        if re.fullmatch(HASH_PATTERN, expected) is None:
            print("error: --expect-head takes a 64-character hexadecimal hash", file=err)
            return EXIT_USAGE
    try:
        # A missing file, or one from before the audit log existed, holds no
        # records. Looking must not create or migrate it.
        store = security.open_store(path) if has_security_tables(path) else None
        if args.action == "list":
            records = (
                ()
                if store is None
                else store.list_records(scope, limit=args.limit, type_prefix=args.type)
            )
            _list(args, records, path, scope, out, err)
            return EXIT_OK
        status = (
            ChainStatus(ok=True, records=0, head=GENESIS_HASH)
            if store is None
            else store.verify(scope)
        )
        policy = PolicyCheck(state="not_checked")
        if store is not None and status.ok:
            # Only a log that verifies is worth comparing anything with.
            stored = read_stored_policy(path, scope)
            policy = check_policy(
                store.newest_with_field(scope, security.POLICY_HASH_FIELD),
                None if stored is None else stored.document,
            )
        return _verify(args, status, policy, expected, path, scope, out)
    except StorageError as exc:
        print(terminal_safe(f"error: {exc.message}"), file=err)
        return EXIT_FAILED


def _record_json(record: AuditRecord) -> dict[str, object]:
    return {
        "sequence": record.sequence,
        "timestamp": record.timestamp.isoformat(),
        "type": record.type,
        "actor": record.actor,
        "execution_id": record.execution_id or None,
        "data": record.data,
        "previous_hash": record.previous_hash,
        "hash": record.hash,
    }


def _list(
    args: argparse.Namespace,
    records: tuple[AuditRecord, ...],
    path: Path,
    scope: Scope,
    out: TextIO,
    err: TextIO,
) -> None:
    if args.json:
        document = {
            "database": str(path),
            "user_id": scope.user_id,
            "workspace_id": scope.workspace_id,
            "records": [_record_json(record) for record in records],
        }
        print(json.dumps(document, indent=2), file=out)
        return
    print(terminal_safe(f"[AUDIT] Database: {path} ({scope})"), file=err)
    if not records:
        print("No audit records.", file=out)
        return
    for record in records:
        # Stored text on its way to a terminal: sanitized as one line, like
        # every other stored thing the CLI prints.
        line = (
            f"#{record.sequence:<5} {record.timestamp:%Y-%m-%d %H:%M:%S}  {record.type:<18} "
            f"{record.actor:<14} {_summary(record)}"
        )
        print(terminal_safe(line), file=out)


_BARE_VALUE = re.compile(r"^[A-Za-z0-9_.:+@/-]{1,200}$")


def _value(value: object) -> str:
    """One value of a record, so that it can't be read as anything else.

    A plain token is printed as it is. Everything else (text with a space, an
    ``=``, a quote, a bracket) is printed as a JSON string, in quotes and
    escaped. Stored text can therefore not add a field to the line: whatever
    it says stays inside its own quotes.
    """
    text = value if isinstance(value, str) else json.dumps(value, sort_keys=True)
    return text if _BARE_VALUE.fullmatch(text) else json.dumps(text, ensure_ascii=False)


def _summary(record: AuditRecord) -> str:
    data = record.data
    parts = []
    keys = (
        *("plugin", "tool", "period", "secret", "variable", "agent", "task", "run", "source"),
        *("from", "to", "version", "method", "confirmation", "code", "state", "status"),
        *("worker", "proposal", "document"),
        # Forge (ADR-0022): the repository, the assignment, the commit, the state it left.
        *("repo", "assignment", "base_commit", "was"),
        # Slice 2: what was refused (a command or a file tool), and which
        # write of the change set a record is about.
        *("what", "seq"),
    )
    for key in keys:
        value = data.get(key)
        if value is not None and not (key == "plugin" and "tool" in data):
            parts.append(f"{key}={_value(value)}")
    if "tool" in data and data.get("plugin"):
        parts.append(f"plugin={_value(data['plugin'])}")
    # v0.8 slice 8: the members list, a refused command, an export, the
    # retention statement, and the role a person acted in.
    for key in ("account", "role", "command", "needs", "four_eyes", "keep_days", "actor_role"):
        if key in data:
            parts.append(f"{key}={_value(data[key])}")
    if record.type in {"audit.exported", "report.written"}:
        parts.extend(f"{key}={_value(data[key])}" for key in ("first", "last") if key in data)
    if "reason" in data:
        parts.append(f"reason={_value(data['reason'])}")
    if record.execution_id:
        parts.append(f"execution={_value(record.execution_id)}")
    return " ".join(parts)


@dataclass(frozen=True)
class PolicyCheck:
    """Whether the stored policy is the one the audit log last recorded.

    ``state`` is ``match``, ``mismatch`` or ``not_checked`` (no record names a
    policy hash: nothing changed the policy yet, or the log is from before
    hashes were recorded).
    """

    state: str
    sequence: int | None = None
    recorded: str | None = None
    stored: str | None = None

    @property
    def ok(self) -> bool:
        return self.state != "mismatch"


def check_policy(record: AuditRecord | None, document: str | None) -> PolicyCheck:
    if record is None:
        return PolicyCheck(state="not_checked")
    recorded = str(record.data[security.POLICY_HASH_FIELD])
    stored = None if document is None else security.policy_hash(document)
    return PolicyCheck(
        state="match" if recorded == stored else "mismatch",
        sequence=record.sequence,
        recorded=recorded,
        stored=stored,
    )


def _verify(
    args: argparse.Namespace,
    status: ChainStatus,
    policy: PolicyCheck,
    expected: str | None,
    path: Path,
    scope: Scope,
    out: TextIO,
) -> int:
    head_matches = expected is None or expected == status.head
    ok = status.ok and head_matches and policy.ok
    if args.json:
        document = {
            "database": str(path),
            "user_id": scope.user_id,
            "workspace_id": scope.workspace_id,
            "ok": ok,
            "records": status.records,
            "head": status.head,
            "broken_at": status.broken_at,
            "problem": status.problem,
            "expected_head": expected,
            "policy": {
                "state": policy.state,
                "record": policy.sequence,
                "recorded_sha256": policy.recorded,
                "stored_sha256": policy.stored,
            },
        }
        print(json.dumps(document, indent=2), file=out)
        return EXIT_OK if ok else EXIT_FAILED
    if not status.ok:
        print(
            terminal_safe(
                f"BROKEN: audit record {status.broken_at} of {status.records} for {scope}: "
                f"{status.problem}."
            ),
            file=out,
        )
        print(
            "Records before it are consistent. It and everything after it can't be relied on.",
            file=out,
        )
        return EXIT_FAILED
    if not head_matches:
        print(
            terminal_safe(
                f"MISMATCH: the chain of {status.records} record(s) for {scope} is consistent, "
                f"but its newest record is not the one expected. Records were removed from "
                f"the end, or the log was rewritten."
            ),
            file=out,
        )
        print(f"  head:     {status.head}", file=out)
        print(f"  expected: {expected}", file=out)
        return EXIT_FAILED
    if not policy.ok:
        print(
            terminal_safe(
                f"MISMATCH: the chain of {status.records} record(s) for {scope} is consistent, "
                f"but the stored policy is not the one audit record {policy.sequence} "
                "produced. The policy was changed without a record (the database file was "
                "edited), or it was removed."
            ),
            file=out,
        )
        print(terminal_safe(f"  recorded: {policy.recorded}"), file=out)
        print(f"  stored:   {policy.stored or '(no stored policy)'}", file=out)
        print(
            "  Look at it with `vanthor policy show`. Any policy command stores it again "
            "and records it.",
            file=out,
        )
        return EXIT_FAILED
    print(
        terminal_safe(f"OK: {status.records} audit record(s) for {scope} form one chain."), file=out
    )
    print(f"  head: {status.head}", file=out)
    if policy.state == "match":
        print(
            f"  policy: the stored policy is the one audit record {policy.sequence} produced.",
            file=out,
        )
    else:
        print("  policy: not checked (no audit record names a policy hash).", file=out)
    print(
        "  This shows no record was edited, removed from the middle or reordered. It can't "
        "show\n  that the end wasn't cut off: note the head hash somewhere else and check it "
        "later with\n  --expect-head.",
        file=out,
    )
    return EXIT_OK


# ---------------------------------------------------------------- export
class _Usage(Exception):
    """A command line that can't be used as it was typed."""


_DAY = re.compile(r"^[0-9]{4}-[0-9]{2}-[0-9]{2}$")
# A full time: the day, a ``T``, hours and minutes at least, and optionally
# seconds, a fraction and an offset. Nothing shorter and no other spelling
# (decision 131): ``20261211`` is also ISO 8601, Python reads it as midnight,
# and "until midnight" silently leaves out the day a person meant.
_TIME = re.compile(
    r"^[0-9]{4}-[0-9]{2}-[0-9]{2}T[0-9]{2}:[0-9]{2}"
    r"(:[0-9]{2}(\.[0-9]{1,6})?)?(Z|[+-][0-9]{2}:[0-9]{2})?$"
)


def _when(text: str, flag: str, *, end: bool) -> datetime:
    """A moment a person typed: a day (all of it) or a full ISO time. UTC
    unless the time says otherwise."""
    cleaned = text.strip()
    try:
        if _DAY.fullmatch(cleaned):
            day = datetime.fromisoformat(cleaned).date()
            start = datetime.combine(day, time.min, tzinfo=UTC)
            # The last moment of the day, so that "until 2026-12-11" holds
            # everything recorded on the 11th.
            return start + timedelta(days=1) - timedelta(microseconds=1) if end else start
        if _TIME.fullmatch(cleaned) is None:
            raise ValueError
        moment = datetime.fromisoformat(cleaned)
    except ValueError:
        raise _Usage(
            f"{flag} takes a day (YYYY-MM-DD) or a full ISO time (2026-12-11T09:30:00+00:00)"
        ) from None
    return moment if moment.tzinfo is not None else moment.replace(tzinfo=UTC)


def _export(
    args: argparse.Namespace,
    settings: Settings,
    out: TextIO,
    err: TextIO,
    checkouts: Checkouts | None,
) -> int:
    path, scope = settings.database_path(), settings.scope()
    since = None if args.since is None else _when(args.since, "--since", end=False)
    until = None if args.until is None else _when(args.until, "--until", end=True)
    if since is not None and until is not None and since > until:
        raise _Usage("--since is after --until")
    if not has_security_tables(path):
        raise StorageError(f"there are no audit records for {scope}: nothing was exported")
    try:
        target = destination(
            args.to,
            data_directory=path.parent,
            checkouts=() if checkouts is None else checkouts(path, scope),
            flag="--to",
        )
    except OutputRefused as exc:
        raise _Usage(exc.message) from None
    beside = target.with_name(target.name + MANIFEST_SUFFIX)
    exported_at = datetime.now(UTC).isoformat()
    said = (
        None if since is None else since.isoformat(),
        None if until is None else until.isoformat(),
    )
    written: dict[str, object] = {}

    def write(rows: tuple[Row, ...], log_records: int, log_head: str) -> str:
        data = render(scope, rows, exported_at=exported_at, since=said[0], until=said[1])
        document = manifest(
            scope,
            rows,
            data,
            file_name=target.name,
            exported_at=exported_at,
            since=said[0],
            until=said[1],
            log_records=log_records,
            log_head=log_head,
        )
        if beside.exists() or beside.is_symlink():
            # Asked before the first byte, so that a manifest in the way
            # leaves no export without one.
            raise OutputRefused(f"{beside} exists already: name a new file. Nothing was written")
        write_new(target, data)
        try:
            write_new(beside, manifest_bytes(document))
        except OutputRefused:
            remove_written(target)
            raise
        written.update(document)
        return file_sha256(data)

    # The file and the record are one step of the store: no record of an
    # export that wrote nothing.
    try:
        rows, record = security.open_store(path).export_records(
            scope, since=since, until=until, actor=security.actor(), write=write
        )
    except StorageError:
        if written:
            # Both files were written and the record of them was not (the
            # append or the commit failed): no export without its record,
            # as a report has none (decision 128). Only what this command
            # made a moment ago is taken away.
            remove_written(target)
            remove_written(beside)
        raise
    whole = "the whole log" if written.get("whole_log") else "a part of the log"
    for line in (
        f"Exported {len(rows)} audit record(s) of {scope}, #{rows[0][0]} to #{rows[-1][0]} "
        f"({whole}), to {target}",
        f"  manifest:    {beside}",
        f"  file sha256: {written.get('sha256')}",
        f"  head:        {rows[-1][7]}",
        f"  recorded as audit record {record.sequence} (which is not in the file: it is "
        "about the file)",
        "  Nothing was deleted. The file holds names of agents, tools and accounts, and no "
        "tool arguments, no requirement text and no answer.",
        f"  Check it anywhere, with no database: vanthor audit verify {target.name}",
    ):
        print(terminal_safe(line), file=out)
    return EXIT_OK


# ---------------------------------------------------------------- verify FILE
def _read_bytes(path: Path, what: str) -> bytes:
    try:
        with path.open("rb") as handle:
            data = handle.read(MAX_EXPORT_BYTES + 1)
    except OSError as exc:
        raise ExportUnreadable(f"{what} can't be read: {exc.strerror or exc}") from None
    if len(data) > MAX_EXPORT_BYTES:
        raise ExportUnreadable(f"{what} is larger than {MAX_EXPORT_BYTES} bytes")
    return data


def _verify_file(args: argparse.Namespace, out: TextIO, err: TextIO) -> int:
    """``audit verify FILE``: the chain inside an export, and the manifest
    beside it. Opens no database and reads no setting of a workspace: it
    runs on a machine that has nothing but the two files.

    Everything in the file is text somebody else may have written. Nothing
    of a record's data is printed, and what is printed goes through
    ``terminal_safe``."""
    expected = args.expect_head
    if expected is not None:
        expected = expected.strip().lower()
        if re.fullmatch(HASH_PATTERN, expected) is None:
            print("error: --expect-head takes a 64-character hexadecimal hash", file=err)
            return EXIT_USAGE
    target = Path(args.file).expanduser()
    try:
        data = _read_bytes(target, "the file")
        parsed = parse(data)
    except ExportUnreadable as exc:
        print(terminal_safe(f"error: {target}: {exc}. Nothing was verified."), file=err)
        return EXIT_FAILED
    status = verify_run(parsed.scope, parsed.rows)
    # An export always holds a record (`audit export` writes no file for an
    # empty range), so a header alone is a file whose records were removed.
    empty = status.records == 0
    beside = (
        Path(args.manifest).expanduser()
        if args.manifest
        else target.with_name(target.name + MANIFEST_SUFFIX)
    )
    manifest_state = "absent"
    problems: tuple[str, ...] = ()
    if args.manifest or beside.is_file():
        try:
            document = json.loads(_read_bytes(beside, "the manifest").decode("utf-8"))
            problems = manifest_problems(document, data, parsed, status)
        except (ExportUnreadable, ValueError, RecursionError):
            problems = ("the manifest can't be read as JSON",)
        manifest_state = "mismatch" if problems else "match"
    head_matches = expected is None or expected == status.head
    ok = status.ok and head_matches and not problems and not empty
    if args.json:
        print(
            json.dumps(
                {
                    "file": str(target),
                    "database": None,
                    "user_id": parsed.scope.user_id,
                    "workspace_id": parsed.scope.workspace_id,
                    "ok": ok,
                    "records": status.records,
                    "first": status.first,
                    "last": status.last,
                    "follows": status.follows,
                    "from_the_start": status.from_the_start,
                    "head": status.head,
                    "broken_at": status.broken_at,
                    "problem": "the file holds no audit record" if empty else status.problem,
                    "expected_head": expected,
                    "crlf": parsed.crlf,
                    "bom": parsed.bom,
                    # exported_at, since and until: under no hash.
                    "header_dates_covered": False,
                    "manifest": {"state": manifest_state, "problems": list(problems)},
                },
                indent=2,
            ),
            file=out,
        )
        return EXIT_OK if ok else EXIT_FAILED
    scope = parsed.scope
    if empty:
        print(
            terminal_safe(
                f"EMPTY: {target} holds the header of an export of {scope} and no audit "
                "record. An export always holds at least one, so the records were removed. "
                "Nothing was verified."
            ),
            file=out,
        )
        return EXIT_FAILED
    if not status.ok:
        print(
            terminal_safe(
                f"BROKEN: audit record {status.broken_at} in {target} (records "
                f"#{status.first} to #{status.last} of {scope}): {status.problem}."
            ),
            file=out,
        )
        print(
            "Records before it are consistent. It and everything after it can't be relied on.",
            file=out,
        )
        return EXIT_FAILED
    if not head_matches:
        print(
            terminal_safe(
                f"MISMATCH: the {status.records} record(s) in {target} are consistent, but "
                "the newest is not the one expected. Records were removed from the end, or "
                "the file was rewritten."
            ),
            file=out,
        )
        print(f"  head:     {status.head}", file=out)
        print(f"  expected: {expected}", file=out)
        return EXIT_FAILED
    if problems:
        print(
            terminal_safe(
                f"MISMATCH: the {status.records} record(s) in {target} are consistent with "
                f"each other, but not with the manifest {beside}:"
            ),
            file=out,
        )
        for problem in problems:
            print(f"  - {problem}", file=out)
        return EXIT_FAILED
    print(
        terminal_safe(
            f"OK: {status.records} audit record(s) of {scope} in {target}, "
            f"#{status.first} to #{status.last}, form one chain."
        ),
        file=out,
    )
    print(f"  head: {status.head}", file=out)
    if status.records and not status.from_the_start:
        print(
            f"  The file begins at record {status.first}. What came before it is not in the "
            "file and was not checked.",
            file=out,
        )
    if manifest_state == "match":
        print(terminal_safe(f"  manifest: {beside} matches (SHA-256, count, ends)."), file=out)
    else:
        print(
            terminal_safe(
                f"  manifest: none at {beside}, so the file was held against nothing but itself."
            ),
            file=out,
        )
    if parsed.crlf:
        print("  note: the file's lines end in CRLF. The records were read all the same.", file=out)
    if parsed.bom:
        print(
            "  note: the file begins with a UTF-8 byte order mark, which an editor added. "
            "The records were read all the same.",
            file=out,
        )
    print(
        "  The dates in the file's first line (when it was exported, and the range asked "
        "for) are under\n  no hash: the chain does not cover them.",
        file=out,
    )
    print(
        "  No database was opened. This shows that the records in the file are consistent "
        "with\n  each other. It can't show that the end wasn't cut off, or that the whole "
        "file wasn't\n  rewritten: compare the head with one noted elsewhere (--expect-head).",
        file=out,
    )
    return EXIT_OK


# ---------------------------------------------------------------- retention
@dataclass(frozen=True)
class Retention:
    """A workspace's statement about its audit records, and how the log
    stands against it. A statement: nothing reads it to delete anything."""

    keep_days: int | None
    records: int
    oldest: datetime | None
    # Records older than the statement allows, or 0 with no statement.
    older: int


def read_retention(path: Path, scope: Scope, now: datetime) -> Retention:
    """Read-only: no file is created and nothing migrates."""
    keep = read_membership(path, scope).rules.audit_keep_days
    moments = []
    for row in read_audit_rows(path, scope):
        try:
            moments.append(datetime.fromisoformat(row[1]))
        except ValueError:
            continue
    cut = None if keep is None else now - timedelta(days=keep)
    aware = [m if m.tzinfo is not None else m.replace(tzinfo=UTC) for m in moments]
    return Retention(
        keep_days=keep,
        records=len(aware),
        oldest=min(aware, default=None),
        older=0 if cut is None else sum(moment < cut for moment in aware),
    )


def _retention_words(found: Retention, now: datetime) -> str:
    if found.oldest is None:
        age = "there is no audit record yet"
    else:
        days = max(0, (now - found.oldest).days)
        age = (
            f"the oldest of {found.records} record(s) is from {found.oldest:%Y-%m-%d} "
            f"({days} day(s))"
        )
    if found.keep_days is None:
        return f"audit records: no retention statement; {age}. Nothing deletes an audit record"
    return (
        f"audit records: stated to be kept for {found.keep_days} day(s); {age}; "
        f"{found.older} are older than that. Reported, not enforced: nothing deletes an "
        "audit record"
    )


def retention_note(path: Path, scope: Scope) -> tuple[str, ...]:
    """For ``vanthor status``: the oldest record against the workspace's
    statement. No line for a workspace that states nothing."""
    now = datetime.now(UTC)
    found = read_retention(path, scope, now)
    return () if found.keep_days is None else (_retention_words(found, now),)


def _retention(
    args: argparse.Namespace,
    settings: Settings,
    out: TextIO,
    err: TextIO,
    stdin: TextIO | None,
) -> int:
    path, scope = settings.database_path(), settings.scope()
    if args.days is not None and not 1 <= args.days <= MAX_KEEP_DAYS:
        raise _Usage(f"--days must be between 1 and {MAX_KEEP_DAYS}")
    record = None
    changing = args.days is not None or args.clear
    if changing and read_membership(path, scope).rules.audit_keep_days != args.days:
        # Stating and withdrawing both ask, as every change to a workspace's
        # rules does (section 9.2: "confirmed"; decision 137).
        question = (
            f"Withdraw the statement of how long audit records of {scope} are kept?"
            if args.days is None
            else f"State that audit records of {scope} are meant to be kept for {args.days} "
            "day(s)? It is a statement: nothing deletes an audit record."
        )
        approved, method = confirm(
            question, stdin=stdin or io.StringIO(), err=err, assume_yes=args.yes
        )
        if not approved:
            reason = (
                "there is no terminal to ask on: use --yes to confirm"
                if method == "non_interactive"
                else "not confirmed"
            )
            print(f"Nothing was changed ({reason}).", file=err)
            return EXIT_FAILED
        record = set_audit_keep_days(
            path, scope, args.days, actor=security.actor(), confirmation=method
        )
    now = datetime.now(UTC)
    found = read_retention(path, scope, now)
    if args.json:
        print(
            json.dumps(
                {
                    "database": str(path),
                    "user_id": scope.user_id,
                    "workspace_id": scope.workspace_id,
                    "keep_days": found.keep_days,
                    "enforced": False,
                    "records": found.records,
                    "oldest": None if found.oldest is None else found.oldest.isoformat(),
                    "older_than_stated": found.older,
                    "audit_record": None if record is None else record.sequence,
                },
                indent=2,
            ),
            file=out,
        )
        return EXIT_OK
    words = _retention_words(found, now)
    print(terminal_safe(f"{scope}: {words}."), file=out)
    if record is not None:
        print(f"  recorded as audit record {record.sequence}", file=out)
    elif changing:
        print("  Nothing to change: it said so already.", file=out)
    return EXIT_OK
