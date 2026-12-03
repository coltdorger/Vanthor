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
"""

from __future__ import annotations

import argparse
import json
import re
from dataclasses import dataclass
from pathlib import Path
from typing import TextIO

from vanthor.cli import security
from vanthor.config.settings import Settings
from vanthor.core.errors import StorageError
from vanthor.memory import AuditRecord, ChainStatus, Scope
from vanthor.memory.audit import GENESIS_HASH, HASH_PATTERN
from vanthor.memory.sqlite_security import has_security_tables, read_stored_policy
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
