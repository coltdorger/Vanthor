"""An audit log as a file that can be handed on, and checked without a
database (ADR-0024, section 9.3, and decisions 117 and 118).

No SQL and no file is opened here: this module turns stored rows into bytes
and bytes back into rows, and recomputes the chain. ``cli/audit.py`` reads
and writes the files.

**The file.** JSON Lines, ASCII only, every line ended by one ``\\n`` on
every platform, so the same records give the same bytes and the same SHA-256
on Linux and on Windows. The first line is a header that names the format,
the user and the workspace (both are part of every record's hash). Every
other line is one record with its two chain hashes.

**What a record's line holds.** Everything the hash is computed over, as it
is stored. The data is written as a JSON object where writing it again in
canonical form gives the stored text back, which is every record VANTHOR
wrote. A stored text that does not do that (a row somebody edited) is
written as the text itself, under ``data_text``: an export never repairs
what it exports.

**A file is a run of the chain.** With ``--since`` or ``--until`` it does
not begin at the first record. Its first line then names the hash of a
record that is not in the file, and verification says so: the records in
the file are consistent with each other, and nothing is said about what
came before.

**What verification proves** is what the log always proved: that the
records are consistent with each other. Tamper-evident, not tamper-proof.
Whoever can rewrite the file can rewrite every hash in it. The head hash,
noted somewhere else, is what notices that.
"""

from __future__ import annotations

import hashlib
import json
from collections.abc import Sequence
from datetime import datetime
from typing import Any, Final

from pydantic import BaseModel, ConfigDict, Field

from vanthor.memory.audit import CHAIN_VERSION, GENESIS_HASH, canonical_json, record_hash
from vanthor.memory.store import Scope

EXPORT_FORMAT: Final = "vanthor-audit-export"
MANIFEST_FORMAT: Final = "vanthor-audit-manifest"
EXPORT_VERSION: Final = 1
# What the manifest of FILE is called, beside it.
MANIFEST_SUFFIX: Final = ".manifest.json"
# The most one file is read as. An export of a founder's log is kilobytes:
# this is the bound that keeps a wrong file name from filling memory.
MAX_EXPORT_BYTES: Final = 512 * 1024 * 1024

# Every key a line of an export may hold (decision 125). A key that is not
# in the set is under no hash, so a file that holds one is refused: what a
# reader sees in the file must be what was verified.
HEADER_KEYS: Final = frozenset(
    {
        "format",
        "version",
        "chain_version",
        "user_id",
        "workspace_id",
        "exported_at",
        "since",
        "until",
    }
)
RECORD_KEYS: Final = frozenset(
    {
        "sequence",
        "timestamp",
        "type",
        "actor",
        "execution_id",
        "data",
        "data_text",
        "previous_hash",
        "hash",
    }
)
# The header's keys that no hash covers: when the file was written and the
# range that was asked for. Verification says so.
HEADER_DATES: Final = ("exported_at", "since", "until")
# What some editors put before the first character of a file they save as
# UTF-8. An export never begins with it.
UTF8_BOM: Final = b"\xef\xbb\xbf"

# ``(sequence, timestamp, type, actor, execution_id, data_json,
# previous_hash, hash)``, each exactly as stored.
Row = tuple[int, str, str, str, str, str, str, str]


class ExportUnreadable(ValueError):
    """A file is not an audit export this code can read. The message names
    a line number and what is wrong with its form, never what it holds."""


class _Frozen(BaseModel):
    model_config = ConfigDict(frozen=True, extra="forbid")


class ExportStatus(_Frozen):
    """The result of checking the chain inside one export file."""

    ok: bool
    records: int = Field(ge=0)
    first: int | None = None
    last: int | None = None
    # The hash the first record in the file says it follows. GENESIS_HASH
    # with ``first == 1`` is a file that begins where the log began.
    follows: str = GENESIS_HASH
    # The hash of the last record that fits.
    head: str = GENESIS_HASH
    broken_at: int | None = None
    problem: str | None = None

    @property
    def from_the_start(self) -> bool:
        return self.first == 1 and self.follows == GENESIS_HASH


class ParsedExport(_Frozen):
    scope: Scope
    rows: tuple[Row, ...]
    header: dict[str, Any]
    # Whether a line ended in ``\\r\\n``: the file went through something
    # that changed its line endings, so its SHA-256 is not the exported one.
    crlf: bool = False
    # Whether the file began with a UTF-8 byte order mark, which an editor
    # added: it was read without it, and its SHA-256 is not the exported one.
    bom: bool = False


def _moment(text: str) -> datetime | None:
    try:
        return datetime.fromisoformat(text)
    except ValueError:
        return None


def select(
    rows: Sequence[Row], *, since: datetime | None = None, until: datetime | None = None
) -> tuple[Row, ...]:
    """The run of ``rows`` from the first record at or after ``since`` to
    the last record at or before ``until``.

    A run, not a filter: every record between the two ends is in it, also
    one whose clock was wrong, because a file with a gap could not be
    verified. A record whose timestamp can't be read marks no end.
    """
    first, last = 0, len(rows) - 1
    if since is not None:
        first = next(
            (
                index
                for index, row in enumerate(rows)
                if (moment := _moment(row[1])) is not None and moment >= since
            ),
            len(rows),
        )
    if until is not None:
        last = next(
            (
                index
                for index in range(len(rows) - 1, -1, -1)
                if (moment := _moment(rows[index][1])) is not None and moment <= until
            ),
            -1,
        )
    return tuple(rows[first : last + 1])


def _line(value: dict[str, Any]) -> bytes:
    return json.dumps(value, ensure_ascii=True, separators=(",", ":")).encode("ascii") + b"\n"


def _data_field(data_json: str) -> tuple[str, Any]:
    try:
        value = json.loads(data_json)
        if isinstance(value, dict) and canonical_json(value) == data_json:
            return "data", value
    except (ValueError, TypeError, RecursionError):
        pass
    return "data_text", data_json


def render(
    scope: Scope,
    rows: Sequence[Row],
    *,
    exported_at: str,
    since: str | None = None,
    until: str | None = None,
) -> bytes:
    """The bytes of an export file for ``rows`` (in sequence order)."""
    parts = [
        _line(
            {
                "format": EXPORT_FORMAT,
                "version": EXPORT_VERSION,
                "chain_version": CHAIN_VERSION,
                "user_id": scope.user_id,
                "workspace_id": scope.workspace_id,
                "exported_at": exported_at,
                "since": since,
                "until": until,
            }
        )
    ]
    for sequence, timestamp, type_, actor, execution_id, data_json, previous_hash, digest in rows:
        name, data = _data_field(data_json)
        parts.append(
            _line(
                {
                    "sequence": sequence,
                    "timestamp": timestamp,
                    "type": type_,
                    "actor": actor,
                    "execution_id": execution_id,
                    name: data,
                    "previous_hash": previous_hash,
                    "hash": digest,
                }
            )
        )
    return b"".join(parts)


def file_sha256(data: bytes) -> str:
    return hashlib.sha256(data).hexdigest()


def manifest(
    scope: Scope,
    rows: Sequence[Row],
    data: bytes,
    *,
    file_name: str,
    exported_at: str,
    since: str | None,
    until: str | None,
    log_records: int,
    log_head: str,
) -> dict[str, Any]:
    """The small document that goes beside an export file: enough to notice
    that the file is not the one that was exported, or not all of it."""
    return {
        "format": MANIFEST_FORMAT,
        "version": EXPORT_VERSION,
        "file": file_name,
        "sha256": file_sha256(data),
        "bytes": len(data),
        "user_id": scope.user_id,
        "workspace_id": scope.workspace_id,
        "records": len(rows),
        "first_sequence": rows[0][0] if rows else None,
        "last_sequence": rows[-1][0] if rows else None,
        "follows": rows[0][6] if rows else GENESIS_HASH,
        "head": rows[-1][7] if rows else GENESIS_HASH,
        "exported_at": exported_at,
        "since": since,
        "until": until,
        # The log the run was taken from, at that moment.
        "log_records": log_records,
        "log_head": log_head,
        "whole_log": bool(rows) and rows[0][0] == 1 and len(rows) == log_records,
    }


def manifest_bytes(document: dict[str, Any]) -> bytes:
    return (json.dumps(document, ensure_ascii=True, indent=2) + "\n").encode("ascii")


def _text(value: object, where: str, name: str) -> str:
    if not isinstance(value, str):
        raise ExportUnreadable(f"{where}: {name} is not text")
    return value


class _KeyTwice(ValueError):
    """A JSON object in a line names one key twice."""


def _object(pairs: list[tuple[str, Any]]) -> dict[str, Any]:
    """Build one JSON object of a line, at any depth. A key that is there
    twice is refused: a JSON reader keeps one of the two values and shows
    the other to nobody, so a hash could be right for a value a person
    never reads."""
    found = dict(pairs)
    if len(found) != len(pairs):
        raise _KeyTwice
    return found


def parse(data: bytes) -> ParsedExport:
    """Read the bytes of an export file. Raises :class:`ExportUnreadable`.

    A line is refused when it names a key twice (at any depth) or holds a
    key an export does not have: every character of a record's line is
    either under the record's hash or refused. The header's dates are the
    exception, and :data:`HEADER_DATES` names them.
    """
    if len(data) > MAX_EXPORT_BYTES:
        raise ExportUnreadable(f"the file is larger than {MAX_EXPORT_BYTES} bytes")
    bom = data.startswith(UTF8_BOM)
    if bom:
        data = data[len(UTF8_BOM) :]
    raw = data.split(b"\n")
    if raw and raw[-1] == b"":
        raw.pop()
    crlf = any(line.endswith(b"\r") for line in raw)
    lines = [line.removesuffix(b"\r") for line in raw]
    if not lines:
        raise ExportUnreadable("the file is empty")
    documents: list[dict[str, Any]] = []
    for number, line in enumerate(lines, start=1):
        try:
            value = json.loads(line.decode("utf-8"), object_pairs_hook=_object)
        except _KeyTwice:
            raise ExportUnreadable(f"line {number} names a key twice") from None
        except (ValueError, RecursionError):
            raise ExportUnreadable(f"line {number} is not JSON") from None
        if not isinstance(value, dict):
            raise ExportUnreadable(f"line {number} is not a JSON object")
        known = HEADER_KEYS if number == 1 else RECORD_KEYS
        if not known.issuperset(value):
            # Not quoted: the key is text somebody else wrote.
            what = "the header" if number == 1 else "a record"
            raise ExportUnreadable(f"line {number} holds a key that {what} of an export has not")
        documents.append(value)
    header = documents[0]
    if header.get("format") != EXPORT_FORMAT:
        raise ExportUnreadable("line 1 is not the header of a VANTHOR audit export")
    if header.get("version") != EXPORT_VERSION or header.get("chain_version") != CHAIN_VERSION:
        raise ExportUnreadable(
            "the file was written in a format or chain version this VANTHOR does not know"
        )
    try:
        scope = Scope(
            user_id=_text(header.get("user_id"), "line 1", "user_id"),
            workspace_id=_text(header.get("workspace_id"), "line 1", "workspace_id"),
        )
    except ValueError as exc:
        if isinstance(exc, ExportUnreadable):
            raise
        raise ExportUnreadable("line 1 does not name a user and a workspace") from None
    rows: list[Row] = []
    for number, document in enumerate(documents[1:], start=2):
        where = f"line {number}"
        sequence = document.get("sequence")
        if not isinstance(sequence, int) or isinstance(sequence, bool) or sequence < 1:
            raise ExportUnreadable(f"{where}: sequence is not a positive whole number")
        if ("data" in document) == ("data_text" in document):
            raise ExportUnreadable(f"{where}: needs exactly one of data and data_text")
        if "data" in document:
            if not isinstance(document["data"], dict):
                raise ExportUnreadable(f"{where}: data is not a JSON object")
            try:
                data_json = canonical_json(document["data"])
            except (TypeError, ValueError):
                raise ExportUnreadable(f"{where}: data has no canonical form") from None
        else:
            data_json = _text(document["data_text"], where, "data_text")
        rows.append(
            (
                sequence,
                _text(document.get("timestamp"), where, "timestamp"),
                _text(document.get("type"), where, "type"),
                _text(document.get("actor"), where, "actor"),
                _text(document.get("execution_id"), where, "execution_id"),
                data_json,
                _text(document.get("previous_hash"), where, "previous_hash"),
                _text(document.get("hash"), where, "hash"),
            )
        )
    return ParsedExport(scope=scope, rows=tuple(rows), header=header, crlf=crlf, bom=bom)


def verify_run(scope: Scope, rows: Sequence[Row]) -> ExportStatus:
    """Check ``rows`` as one unbroken run of ``scope``'s chain.

    Like :func:`vanthor.memory.audit.verify_chain`, except that the run may
    begin anywhere: the first record's number and the hash it says it
    follows are taken as given, and everything after is held to them.
    """
    if not rows:
        return ExportStatus(ok=True, records=0)
    first, follows = rows[0][0], rows[0][6]
    previous = follows
    for offset, row in enumerate(rows):
        sequence, timestamp, type_, actor, execution_id, data_json, previous_hash, stored = row
        expected = first + offset
        problem: str | None = None
        if sequence != expected:
            problem = f"expected record {expected} and found record {sequence}: a record is missing"
        elif previous_hash != previous:
            problem = "it does not follow the record before it"
        elif stored != record_hash(
            scope,
            sequence=sequence,
            timestamp=timestamp,
            type_=type_,
            actor=actor,
            execution_id=execution_id,
            data_json=data_json,
            previous_hash=previous_hash,
        ):
            problem = "its content does not match its hash: it was changed after it was written"
        if problem is not None:
            return ExportStatus(
                ok=False,
                records=len(rows),
                first=first,
                last=rows[-1][0],
                follows=follows,
                head=previous,
                broken_at=expected,
                problem=problem,
            )
        previous = stored
    return ExportStatus(
        ok=True, records=len(rows), first=first, last=rows[-1][0], follows=follows, head=previous
    )


def manifest_problems(
    document: object, data: bytes, parsed: ParsedExport, status: ExportStatus
) -> tuple[str, ...]:
    """What a manifest says that the file beside it does not bear out. In
    the harness's words: no value of the manifest is quoted."""
    if not isinstance(document, dict) or document.get("format") != MANIFEST_FORMAT:
        return ("it is not the manifest of a VANTHOR audit export",)
    problems: list[str] = []
    if document.get("sha256") != file_sha256(data):
        problems.append(
            "the file is not byte for byte the file that was exported (another SHA-256)"
            + (
                ": its line endings were changed to CRLF, by an editor or a transfer in text mode"
                if parsed.crlf
                else ""
            )
            + (
                ": a UTF-8 byte order mark was put before its first character, by an editor"
                if parsed.bom
                else ""
            )
        )
    checks = (
        ("user_id", parsed.scope.user_id, "names another user"),
        ("workspace_id", parsed.scope.workspace_id, "names another workspace"),
        ("records", status.records, "counts another number of records"),
        ("first_sequence", status.first, "begins at another record"),
        ("last_sequence", status.last, "ends at another record"),
        ("follows", status.follows, "follows another record"),
    )
    problems.extend(
        f"the manifest {words}" for key, value, words in checks if document.get(key) != value
    )
    # The header's dates are under no hash. The manifest is the only other
    # place that names them, so the two are at least held against each other.
    if any(document.get(key) != parsed.header.get(key) for key in HEADER_DATES):
        problems.append(
            "the manifest names another time of export or another range than the file's header"
        )
    if status.ok and document.get("head") != status.head:
        problems.append("the manifest names another head hash: records were cut off or added")
    return tuple(problems)
