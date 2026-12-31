"""An audit log as a file, checked with no database (ADR-0024, section 9.3).

The file is bytes that are the same on every platform, the chain inside it
is recomputed from the file alone, and every way of changing the file after
it was exported is noticed: by the chain, or by the manifest beside it.
"""

from __future__ import annotations

import json
from datetime import UTC, datetime, timedelta
from pathlib import Path, PureWindowsPath

import pytest

from vanthor.memory import Scope, SQLiteSecurityStore
from vanthor.memory.audit import GENESIS_HASH, AuditEntry, canonical_json, record_hash
from vanthor.memory.audit_export import (
    EXPORT_FORMAT,
    HEADER_DATES,
    MANIFEST_SUFFIX,
    ExportUnreadable,
    Row,
    file_sha256,
    manifest,
    manifest_bytes,
    manifest_problems,
    parse,
    render,
    select,
    verify_run,
)
from vanthor.memory.sqlite_security import read_audit_rows

SCOPE = Scope(user_id="local", workspace_id="acme")
START = datetime(2026, 12, 1, 9, 0, tzinfo=UTC)
AT = "2026-12-11T10:00:00+00:00"


def chain(count: int, *, scope: Scope = SCOPE, start: int = 1, follows: str = GENESIS_HASH):
    """``count`` rows that form a chain, one a day, built by hand so that no
    database is needed to make an export."""
    rows: list[Row] = []
    previous = follows
    for offset in range(count):
        sequence = start + offset
        timestamp = (START + timedelta(days=sequence - 1)).isoformat()
        data_json = canonical_json({"tool": f"tool_{sequence}", "n": sequence})
        digest = record_hash(
            scope,
            sequence=sequence,
            timestamp=timestamp,
            type_="policy.allowed",
            actor="os:colt",
            execution_id="",
            data_json=data_json,
            previous_hash=previous,
        )
        rows.append(
            (sequence, timestamp, "policy.allowed", "os:colt", "", data_json, previous, digest)
        )
        previous = digest
    return tuple(rows)


def exported(rows, **options) -> bytes:
    return render(SCOPE, rows, exported_at=AT, **options)


def beside(rows, data: bytes, *, log_records: int | None = None) -> dict:
    return manifest(
        SCOPE,
        rows,
        data,
        file_name="audit.jsonl",
        exported_at=AT,
        since=None,
        until=None,
        log_records=len(rows) if log_records is None else log_records,
        log_head=rows[-1][7],
    )


# ================================================================ the bytes
def test_an_export_is_ascii_lines_that_end_in_one_newline_on_every_platform():
    data = exported(chain(3))
    assert data.endswith(b"\n") and b"\r" not in data
    assert data.count(b"\n") == 4  # the header, and one line a record
    data.decode("ascii")
    header = json.loads(data.split(b"\n")[0])
    assert header == {
        "format": EXPORT_FORMAT,
        "version": 1,
        "chain_version": 1,
        "user_id": "local",
        "workspace_id": "acme",
        "exported_at": AT,
        "since": None,
        "until": None,
    }
    line = json.loads(data.split(b"\n")[1])
    assert list(line) == [
        "sequence", "timestamp", "type", "actor", "execution_id", "data",
        "previous_hash", "hash",
    ]  # fmt: skip
    assert line["data"] == {"n": 1, "tool": "tool_1"} and line["previous_hash"] == GENESIS_HASH


def test_the_same_rows_give_the_same_bytes_and_the_same_hash():
    assert exported(chain(5)) == exported(chain(5))
    assert file_sha256(exported(chain(5))) == file_sha256(exported(chain(5)))


def test_a_name_that_is_not_ascii_is_escaped_and_comes_back_as_it_was():
    scope = Scope(user_id="local", workspace_id="acme")
    data_json = canonical_json({"account": "Jörg", "note": "→ ok"})
    digest = record_hash(
        scope, sequence=1, timestamp=AT, type_="members.added", actor="os:Jörg",
        execution_id="", data_json=data_json, previous_hash=GENESIS_HASH,
    )  # fmt: skip
    rows = ((1, AT, "members.added", "os:Jörg", "", data_json, GENESIS_HASH, digest),)
    data = exported(rows)
    data.decode("ascii")
    parsed = parse(data)
    assert parsed.rows == rows and verify_run(parsed.scope, parsed.rows).ok


def test_what_is_exported_reads_back_as_the_stored_rows_and_verifies():
    rows = chain(6)
    parsed = parse(exported(rows))
    assert parsed.scope == SCOPE and parsed.rows == rows and not parsed.crlf
    status = verify_run(parsed.scope, parsed.rows)
    assert status.ok and (status.records, status.first, status.last) == (6, 1, 6)
    assert status.head == rows[-1][7] and status.from_the_start


def test_a_stored_text_that_is_not_canonical_is_exported_as_it_is_not_repaired():
    # A row somebody edited by hand: the data is JSON, but not spelled the
    # way VANTHOR writes it. Its hash was made over the text as it stands.
    odd = '{"b": 1, "a": 2}'
    digest = record_hash(
        SCOPE, sequence=1, timestamp=AT, type_="policy.changed", actor="os:colt",
        execution_id="", data_json=odd, previous_hash=GENESIS_HASH,
    )  # fmt: skip
    rows = ((1, AT, "policy.changed", "os:colt", "", odd, GENESIS_HASH, digest),)
    line = json.loads(exported(rows).split(b"\n")[1])
    assert "data" not in line and line["data_text"] == odd
    parsed = parse(exported(rows))
    assert parsed.rows == rows and verify_run(SCOPE, parsed.rows).ok
    # And one that is not JSON at all.
    broken = ((1, AT, "policy.changed", "os:colt", "", "{not json", GENESIS_HASH, "0" * 64),)
    assert json.loads(exported(broken).split(b"\n")[1])["data_text"] == "{not json"
    assert not verify_run(SCOPE, parse(exported(broken)).rows).ok


# ================================================================ a run of the chain
def test_since_and_until_choose_a_run_and_a_run_verifies_without_its_beginning():
    rows = chain(10)  # one a day from 2026-12-01
    chosen = select(rows, since=START + timedelta(days=3), until=START + timedelta(days=6))
    assert [row[0] for row in chosen] == [4, 5, 6, 7]
    assert select(rows, since=START + timedelta(days=8)) == rows[8:]
    assert select(rows, until=START + timedelta(days=1)) == rows[:2]
    assert select(rows) == rows
    assert select(rows, since=START + timedelta(days=30)) == ()
    assert select(rows, until=START - timedelta(days=1)) == ()
    status = verify_run(SCOPE, parse(exported(chosen)).rows)
    assert status.ok and (status.first, status.last) == (4, 7)
    assert status.follows == rows[2][7] and not status.from_the_start


def test_a_run_has_no_gap_even_where_a_clock_was_wrong():
    rows = list(chain(5))
    # Record 3 was written by a clock a year behind. It is still between
    # 2 and 4, and a file without it could not be verified.
    late = rows[2]
    rows[2] = (late[0], "2025-01-01T00:00:00+00:00", *late[2:])
    chosen = select(rows, since=START + timedelta(days=1), until=START + timedelta(days=3))
    assert [row[0] for row in chosen] == [2, 3, 4]
    # A timestamp that can't be read marks no end, and is carried along.
    rows[0] = (1, "not a time", *rows[0][2:])
    assert [row[0] for row in select(rows, since=START)] == [2, 3, 4, 5]


# ================================================================ what is noticed
def lines_of(data: bytes) -> list[bytes]:
    return data.split(b"\n")[:-1]


def rejoin(lines: list[bytes]) -> bytes:
    return b"\n".join(lines) + b"\n"


def test_a_changed_record_is_found_and_named():
    lines = lines_of(exported(chain(5)))
    record = json.loads(lines[3])
    record["data"]["tool"] = "something_else"
    lines[3] = json.dumps(record, separators=(",", ":")).encode()
    status = verify_run(SCOPE, parse(rejoin(lines)).rows)
    assert not status.ok and status.broken_at == 3
    assert "changed after it was written" in (status.problem or "")
    assert status.head == chain(2)[-1][7]  # the last record that still fits


@pytest.mark.parametrize("field", ["actor", "type", "timestamp", "execution_id"])
def test_every_field_of_a_record_is_under_its_hash(field):
    lines = lines_of(exported(chain(3)))
    record = json.loads(lines[2])
    record[field] = record[field] + "x"
    lines[2] = json.dumps(record, separators=(",", ":")).encode()
    status = verify_run(SCOPE, parse(rejoin(lines)).rows)
    assert not status.ok and status.broken_at == 2


def test_a_record_removed_from_the_middle_or_moved_is_found():
    lines = lines_of(exported(chain(5)))
    gone = verify_run(SCOPE, parse(rejoin(lines[:3] + lines[4:])).rows)
    assert not gone.ok and gone.broken_at == 3 and "a record is missing" in (gone.problem or "")
    swapped = verify_run(SCOPE, parse(rejoin([lines[0], lines[2], lines[1], *lines[3:]])).rows)
    assert not swapped.ok and "a record is missing" in (swapped.problem or "")


def test_records_of_another_workspace_do_not_verify_under_this_header():
    lines = lines_of(exported(chain(3)))
    header = json.loads(lines[0])
    header["workspace_id"] = "home"
    lines[0] = json.dumps(header, separators=(",", ":")).encode()
    parsed = parse(rejoin(lines))
    assert parsed.scope.workspace_id == "home"
    assert not verify_run(parsed.scope, parsed.rows).ok


def test_the_end_cut_off_still_verifies_and_only_the_manifest_or_the_head_notices():
    rows = chain(5)
    data = exported(rows)
    document = beside(rows, data)
    cut = rejoin(lines_of(data)[:-2])
    parsed = parse(cut)
    status = verify_run(parsed.scope, parsed.rows)
    # This is the limit of a hash chain, said in the command's output.
    assert status.ok and status.records == 3 and status.head != rows[-1][7]
    problems = manifest_problems(document, cut, parsed, status)
    assert any("another SHA-256" in problem for problem in problems)
    assert any("counts another number" in problem for problem in problems)
    assert any("ends at another record" in problem for problem in problems)
    assert any("another head hash" in problem for problem in problems)


def test_a_manifest_that_matches_has_no_problem_and_names_only_the_file():
    rows = chain(4)
    data = exported(rows)
    document = beside(rows, data)
    assert document["file"] == "audit.jsonl" and document["whole_log"] is True
    assert (document["records"], document["first_sequence"], document["last_sequence"]) == (4, 1, 4)
    assert document["sha256"] == file_sha256(data) and document["bytes"] == len(data)
    parsed = parse(data)
    assert manifest_problems(document, data, parsed, verify_run(SCOPE, parsed.rows)) == ()
    text = manifest_bytes(document)
    assert text.endswith(b"\n") and b"\r" not in text and json.loads(text) == document
    # A part of a longer log says that it is a part.
    assert beside(rows[1:], exported(rows[1:]), log_records=4)["whole_log"] is False
    for wrong in (None, [], {"format": "something"}, "text"):
        assert manifest_problems(wrong, data, parsed, verify_run(SCOPE, parsed.rows)) == (
            "it is not the manifest of a VANTHOR audit export",
        )


# ================================================================ line endings and paths
def test_a_file_whose_line_endings_became_crlf_still_verifies_and_says_so(tmp_path: Path):
    rows = chain(4)
    data = exported(rows)
    document = beside(rows, data)
    # What an editor on Windows, or a transfer in text mode, does to it.
    path = tmp_path / "audit.jsonl"
    path.write_bytes(data.replace(b"\n", b"\r\n"))
    changed = path.read_bytes()
    assert changed.count(b"\r\n") == 5
    parsed = parse(changed)
    assert parsed.crlf and parsed.rows == rows
    status = verify_run(parsed.scope, parsed.rows)
    assert status.ok and status.head == rows[-1][7]
    (problem,) = manifest_problems(document, changed, parsed, status)
    assert "another SHA-256" in problem and "CRLF" in problem


def test_a_fixture_written_as_text_with_unix_newlines_is_the_exported_file(tmp_path: Path):
    rows = chain(3)
    data = exported(rows)
    path = tmp_path / "fixture.jsonl"
    # newline="\n": without it, Python on Windows would write \r\n here.
    with path.open("w", encoding="ascii", newline="\n") as handle:
        handle.write(data.decode("ascii"))
    assert path.read_bytes() == data
    assert manifest_problems(beside(rows, data), path.read_bytes(), parse(data),
                             verify_run(SCOPE, parse(data).rows)) == ()  # fmt: skip


def test_the_manifest_holds_a_file_name_never_a_path_of_either_platform():
    rows = chain(2)
    for typed in (PureWindowsPath(r"C:\Users\Colt\audit export\audit.jsonl"),
                  Path("/home/colt/audit.jsonl")):  # fmt: skip
        document = manifest(
            SCOPE, rows, exported(rows), file_name=typed.name, exported_at=AT, since=None,
            until=None, log_records=2, log_head=rows[-1][7],
        )  # fmt: skip
        assert document["file"] == "audit.jsonl"
        assert "Users" not in json.dumps(document) and "home" not in json.dumps(document)
    assert MANIFEST_SUFFIX == ".manifest.json"


# ================================================================ a file that is not one
@pytest.mark.parametrize(
    ("data", "word"),
    [
        (b"", "empty"),
        (b"\n", "line 1 is not JSON"),
        (b"not json\n", "line 1 is not JSON"),
        (b"[1,2]\n", "line 1 is not a JSON object"),
        (b'{"format":"something else"}\n', "not the header"),
        (b"\xff\xfe\x00\n", "line 1 is not JSON"),
    ],
)
def test_a_file_that_is_not_an_export_is_said_to_be_none(data, word):
    with pytest.raises(ExportUnreadable, match=word):
        parse(data)


def test_a_line_that_is_not_a_record_is_named_by_its_number_and_never_quoted():
    good = lines_of(exported(chain(2)))
    cases = {
        b'{"sequence":"1"}': "line 4: sequence",
        b'{"sequence":true}': "line 4: sequence",
        b'{"sequence":0}': "line 4: sequence",
        b'{"sequence":3,"data":{},"data_text":"{}"}': "exactly one of data and data_text",
        b'{"sequence":3}': "exactly one of data and data_text",
        b'{"sequence":3,"data":[]}': "data is not a JSON object",
        b'{"sequence":3,"data":{},"timestamp":5}': "timestamp is not text",
        b'"SECRET-LOOKING-TEXT"': "line 4 is not a JSON object",
    }
    for line, word in cases.items():
        with pytest.raises(ExportUnreadable) as caught:
            parse(rejoin([*good, line]))
        assert word in str(caught.value) and "SECRET" not in str(caught.value)
    header = json.loads(good[0])
    for change in ({"version": 2}, {"chain_version": 2}, {"user_id": 7}, {"workspace_id": "a b"}):
        with pytest.raises(ExportUnreadable):
            parse(rejoin([json.dumps({**header, **change}).encode(), *good[1:]]))


def test_an_empty_run_is_consistent_and_says_nothing():
    status = verify_run(SCOPE, ())
    assert status.ok and status.records == 0 and status.first is None


# ================================================================ with a real log
def test_the_rows_of_a_real_log_export_verify_and_the_store_writes_the_record(tmp_path: Path):
    db = tmp_path / "data" / "vanthor.db"
    assert read_audit_rows(db, SCOPE) == () and not db.exists()
    store = SQLiteSecurityStore(db)
    for index in range(4):
        store.append(SCOPE, AuditEntry(type="policy.changed", actor="os:colt", data={"n": index}))
    rows = read_audit_rows(db, SCOPE)
    assert [row[0] for row in rows] == [1, 2, 3, 4]
    seen: dict[str, object] = {}

    def write(chosen, log_records, log_head):
        seen.update(rows=chosen, log_records=log_records, log_head=log_head)
        return file_sha256(render(SCOPE, chosen, exported_at=AT))

    chosen, record = store.export_records(
        SCOPE, since=None, until=None, actor="os:auditor", write=write
    )
    assert chosen == rows == seen["rows"] and seen["log_records"] == 4
    assert seen["log_head"] == rows[-1][7]
    assert (record.type, record.sequence, record.actor) == ("audit.exported", 5, "os:auditor")
    assert record.data == {
        "first": 1,
        "last": 4,
        "records": 4,
        "head": rows[-1][7],
        "sha256": file_sha256(render(SCOPE, rows, exported_at=AT)),
        "whole_log": True,
    }
    assert store.verify(SCOPE).records == 5 and store.verify(SCOPE).ok


def test_an_export_that_wrote_nothing_leaves_no_record(tmp_path: Path):
    from vanthor.core.errors import StorageError

    store = SQLiteSecurityStore(tmp_path / "vanthor.db")
    store.append(SCOPE, AuditEntry(type="policy.changed", actor="os:colt", data={}))

    def fails(chosen, log_records, log_head):
        raise StorageError("the disk is full")

    with pytest.raises(StorageError, match="disk is full"):
        store.export_records(SCOPE, since=None, until=None, actor="os:colt", write=fails)
    with pytest.raises(StorageError, match=r"no audit record .* in that range"):
        store.export_records(
            SCOPE, since=datetime(2099, 1, 1, tzinfo=UTC), until=None, actor="os:colt",
            write=lambda *_: "0" * 64,
        )  # fmt: skip
    assert store.verify(SCOPE).records == 1


# ================================================================ review fixes (decision 125)
def test_a_key_twice_or_a_key_no_export_has_is_no_export_at_any_depth():
    rows = chain(2)
    data = exported(rows)
    header, first, second = lines_of(data)
    assert parse(data).rows == tuple(rows)
    record = json.loads(first)
    cases = {
        "names a key twice": [
            rejoin([header, first[:-1] + b',"type":"x"}', second]),
            rejoin([header[:-1] + b',"user_id":"other"}', first, second]),
            rejoin([header, first.replace(b'"data":{', b'"data":{"n":{"a":1,"a":2},', 1), second]),
        ],
        "holds a key that a record of an export has not": [
            rejoin([header, json.dumps({**record, "comment": "x"}).encode(), second]),
            rejoin([header, first, header]),  # a second header among the records
        ],
        "holds a key that the header of an export has not": [
            rejoin([json.dumps({**json.loads(header), "sequence": 1}).encode(), first, second]),
        ],
    }
    for words, files in cases.items():
        for changed in files:
            with pytest.raises(ExportUnreadable, match=words) as caught:
                parse(changed)
            assert str(caught.value).startswith("line ")


def test_a_byte_order_mark_is_read_past_and_named_by_the_manifest_check():
    rows = chain(2)
    data = exported(rows)
    document = beside(rows, data)
    marked = b"\xef\xbb\xbf" + data
    parsed = parse(marked)
    assert parsed.bom is True and parsed.rows == tuple(rows) and parse(data).bom is False
    status = verify_run(parsed.scope, parsed.rows)
    assert status.ok
    (problem,) = manifest_problems(document, marked, parsed, status)
    assert "byte order mark" in problem and "CRLF" not in problem
    # Only at the very start: anywhere else it is not JSON.
    with pytest.raises(ExportUnreadable, match="line 2 is not JSON"):
        parse(rejoin([lines_of(data)[0], b"\xef\xbb\xbf" + lines_of(data)[1]]))


def test_the_headers_dates_are_under_no_hash_and_only_the_manifest_holds_them():
    rows = chain(2)
    data = exported(rows)
    document = beside(rows, data)
    header, *records = lines_of(data)
    edited = json.loads(header)
    for key in HEADER_DATES:
        changed = rejoin(
            [json.dumps({**edited, key: "2020-01-01"}, separators=(",", ":")).encode(), *records]
        )
        parsed = parse(changed)
        status = verify_run(parsed.scope, parsed.rows)
        assert status.ok  # the chain does not notice
        problems = manifest_problems(document, changed, parsed, status)
        assert any("another time of export or another range" in p for p in problems), key
