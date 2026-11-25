"""``vanthor audit``: read this workspace's audit log and check its chain (ADR-0018).

There is no command that changes the log. ``list`` shows records and
``verify`` recomputes the hash chain.

What ``verify`` can tell you: whether any record was changed, removed from
the middle or reordered since it was written, by anyone who did not also
recompute every later hash. What it can't: whether the newest records were
cut off, or whether someone with write access to the file rewrote the whole
chain. Its output includes the head hash for that reason. Keep it somewhere
else and pass it back with ``--expect-head`` to notice a truncation.

Neither command creates or migrates a database.
"""

from __future__ import annotations

import argparse
import json
import re
from pathlib import Path
from typing import TextIO

from vanthor.cli import security
from vanthor.config.settings import Settings
from vanthor.core.errors import StorageError
from vanthor.memory import AuditRecord, ChainStatus, Scope
from vanthor.memory.audit import GENESIS_HASH, HASH_PATTERN
from vanthor.memory.sqlite_security import has_security_tables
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

    verify = actions.add_parser("verify", help="recompute the hash chain of the whole log")
    verify.add_argument(
        "--expect-head",
        metavar="HASH",
        help="fail unless the newest record has this hash (one you noted earlier)",
    )
    verify.add_argument("--json", action="store_true", help="print JSON")


def run(args: argparse.Namespace, settings: Settings, out: TextIO, err: TextIO) -> int:
    path, scope = settings.database_path(), settings.scope()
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
        return _verify(args, status, expected, path, scope, out)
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


def _summary(record: AuditRecord) -> str:
    data = record.data
    parts = []
    for key in ("plugin", "tool", "from", "to", "version", "method", "confirmation", "code"):
        value = data.get(key)
        if value is not None and not (key == "plugin" and "tool" in data):
            parts.append(f"{key}={value}")
    if "tool" in data and data.get("plugin"):
        parts.append(f"plugin={data['plugin']}")
    if "reason" in data:
        parts.append(f"reason: {data['reason']}")
    if record.execution_id:
        parts.append(f"({record.execution_id})")
    return " ".join(parts)


def _verify(
    args: argparse.Namespace,
    status: ChainStatus,
    expected: str | None,
    path: Path,
    scope: Scope,
    out: TextIO,
) -> int:
    head_matches = expected is None or expected == status.head
    ok = status.ok and head_matches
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
    print(
        terminal_safe(f"OK: {status.records} audit record(s) for {scope} form one chain."), file=out
    )
    print(f"  head: {status.head}", file=out)
    print(
        "  This shows no record was edited, removed from the middle or reordered. It can't "
        "show\n  that the end wasn't cut off: note the head hash somewhere else and check it "
        "later with\n  --expect-head.",
        file=out,
    )
    return EXIT_OK
