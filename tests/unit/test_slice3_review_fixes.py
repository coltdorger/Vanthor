"""What the review of v0.5 slice 3 found, below the commands (ADR-0020, 11.7).

Each test names the finding it closes. The tests of the commands are in
``tests/integration/test_slice3_review_cli.py``, and the real processes in
``tests/security/test_slice3_review_security.py``.

Nothing here waits: the sink is handed the time it measures its pauses with.
"""

from __future__ import annotations

import json
import sqlite3
import unicodedata
from datetime import UTC, datetime, timedelta
from pathlib import Path

import pytest

from vanthor.cli.runlog import (
    LOG_BUSY_TIMEOUT_SECONDS,
    MAX_WAITING,
    RETRY_PAUSES_SECONDS,
    CleanedSink,
    RunLogSink,
    read_log,
)
from vanthor.cli.worker import MAX_SPACE_RUN, indented
from vanthor.core.errors import StorageError
from vanthor.memory import Scope
from vanthor.memory.agents import (
    HANDED_BACK_TOO_OFTEN,
    MAX_HAND_BACKS,
    AgentConfig,
    Claim,
    TaskOutcome,
)
from vanthor.memory.runlog import (
    LOG_CUT,
    MAX_EVENT_CHARS,
    MAX_RUN_CHARS,
    MAX_RUN_EVENTS,
    MAX_VALUE_CHARS,
    WITHHELD,
    WITHHELD_NUMBER,
    EventRow,
    RowsRefused,
    StoredEvent,
    cleaned_data,
    json_safe,
    stored_data,
)
from vanthor.memory.sqlite import LATEST_VERSION, MIGRATIONS
from vanthor.memory.sqlite_agents import (
    OLDEST_READABLE_VERSION,
    READABLE_VERSIONS,
    SQLiteAgentStore,
)
from vanthor.memory.sqlite_runlog import SQLiteRunLog
from vanthor.memory.sqlite_schedules import SQLiteScheduleStore
from vanthor.memory.sqlite_triggers import SQLiteTriggerStore
from vanthor.observability.events import (
    BLANK_CHARACTERS,
    Event,
    EventType,
    JsonlSink,
    MemorySink,
    terminal_safe,
)
from vanthor.security.secrets import REDACTED, redactor, secret_forms

SCOPE = Scope(user_id="local", workspace_id="alpha")
ACTOR = "os:tester"
START = datetime(2026, 11, 26, 12, 7, tzinfo=UTC)
SECRET = "ZQXsecretJKVcanaryWYP"
DIGITS = "4815162342"


class Clock:
    def __init__(self) -> None:
        self.now = START

    def __call__(self) -> datetime:
        return self.now


class Ticks:
    """The time a sink measures its pauses with: it passes when a test says so."""

    def __init__(self) -> None:
        self.now = 1000.0

    def __call__(self) -> float:
        return self.now


@pytest.fixture
def db(tmp_path: Path) -> Path:
    return tmp_path / "data" / "vanthor.db"


@pytest.fixture
def clock() -> Clock:
    return Clock()


@pytest.fixture
def agents(db: Path, clock: Clock) -> SQLiteAgentStore:
    store = SQLiteAgentStore(db, clock=clock)
    for name in ("a", "b"):
        store.create_agent(
            SCOPE,
            name,
            AgentConfig(tools=("calculator",), max_attempts=1),
            actor=ACTOR,
            confirmation="preapproved",
        )
    return store


def claim(agents: SQLiteAgentStore, agent_id: str = "a") -> Claim:
    task = agents.enqueue(SCOPE, agent_id, "Calculate 2 plus 2", actor=ACTOR)
    agent = agents.get_agent(SCOPE, agent_id)
    assert agent is not None
    held = agents.claim(SCOPE, task.id, worker="wrk_a", agent_revision=agent.revision)
    assert held is not None
    return held


@pytest.fixture
def held(agents: SQLiteAgentStore) -> Claim:
    return claim(agents)


def event(seq: int, type_: EventType = EventType.STATE_CHANGED, **data: object) -> Event:
    return Event(type=type_, execution_id="exe_x", sequence=seq, timestamp=START, data=data)


def row(seq: int, data: dict | None = None) -> EventRow:
    text, cut = stored_data(data or {"n": seq}, lambda text: text)
    return EventRow(seq=seq, at=START, type="model.invoked", data=text, cut=cut)


def raw(db: Path, sql: str, *values: object) -> list[tuple]:
    connection = sqlite3.connect(db)
    try:
        rows = connection.execute(sql, values).fetchall()
        connection.commit()
        return rows
    finally:
        connection.close()


class Recording:
    """A run log that keeps what it is given, and fails when told to."""

    def __init__(self) -> None:
        self.writes: list[list[EventRow]] = []
        self.failing = False
        self.accepting = True
        self.calls = 0

    def append(self, scope, task_id, run, lease_token, rows) -> bool:
        self.calls += 1
        if self.failing:
            raise StorageError("database is locked")
        if self.accepting:
            self.writes.append(list(rows))
        return self.accepting

    def list_events(self, scope, task_id, *, run=None):  # pragma: no cover - not read here
        return ()

    @property
    def rows(self) -> list[EventRow]:
        return [row_ for write in self.writes for row_ in write]


def sink(log, held: Claim, *secrets: str, **options) -> RunLogSink:
    return RunLogSink(log, SCOPE, held, lambda: frozenset(secrets), **options)


WRITE_POINT = EventType.MODEL_INVOKED


# ================================================================ L1: the pause after a failed write
def test_l1_after_a_failed_write_the_next_write_points_are_left_out(held):
    """A locked database cost a run one second at every write point. Now the
    first failure is the only one that waits, until the pause has passed."""
    recording, time_ = Recording(), Ticks()
    stored = sink(recording, held, monotonic=time_)
    recording.failing = True
    stored.handle(event(0, WRITE_POINT))
    assert recording.calls == 1
    for seq in range(1, 40):
        stored.handle(event(seq, WRITE_POINT))
    assert recording.calls == 1  # 39 write points, and the database was not asked once
    time_.now += RETRY_PAUSES_SECONDS[0] - 0.001
    stored.handle(event(40, WRITE_POINT))
    assert recording.calls == 1
    time_.now += 0.001
    recording.failing = False
    stored.handle(event(41, WRITE_POINT))
    # Tried again, and nothing that waited is missing.
    assert recording.calls == 2
    assert [r.seq for r in recording.rows] == list(range(42))
    assert stored.close() is None and stored.lost == 0


def test_l1_the_pause_grows_with_each_failure_in_a_row_and_starts_over_after_a_write(held):
    recording, time_ = Recording(), Ticks()
    stored = sink(recording, held, monotonic=time_)
    recording.failing = True
    seq = 0
    stored.handle(event(seq, WRITE_POINT))
    # Each pause is tried at its very end: one moment earlier nothing is asked.
    for number, pause in enumerate((*RETRY_PAUSES_SECONDS, RETRY_PAUSES_SECONDS[-1]), start=1):
        assert recording.calls == number
        time_.now += pause - 0.5
        seq += 1
        stored.handle(event(seq, WRITE_POINT))
        assert recording.calls == number
        time_.now += 0.5
        seq += 1
        stored.handle(event(seq, WRITE_POINT))
    assert recording.calls == len(RETRY_PAUSES_SECONDS) + 2
    assert list(RETRY_PAUSES_SECONDS) == sorted(RETRY_PAUSES_SECONDS)
    assert RETRY_PAUSES_SECONDS[0] > LOG_BUSY_TIMEOUT_SECONDS
    # A write that works ends it: the next failure waits the first pause again.
    recording.failing = False
    time_.now += RETRY_PAUSES_SECONDS[-1]
    seq += 1
    stored.handle(event(seq, WRITE_POINT))
    assert len(recording.rows) == seq + 1
    recording.failing = True
    calls = recording.calls
    stored.handle(event(seq + 1, WRITE_POINT))
    time_.now += RETRY_PAUSES_SECONDS[0]
    stored.handle(event(seq + 2, WRITE_POINT))
    assert recording.calls == calls + 2


def test_l1_close_always_tries_whatever_failed_before(held):
    recording, time_ = Recording(), Ticks()
    stored = sink(recording, held, monotonic=time_)
    recording.failing = True
    stored.handle(event(0, WRITE_POINT))
    stored.handle(event(1, WRITE_POINT))
    stored.handle(event(2))
    assert recording.calls == 1
    # No time has passed at all: the pause is still on. The end of the run
    # is the last chance, so it is taken.
    recording.failing = False
    assert stored.close() is None
    assert recording.calls == 2 and [r.seq for r in recording.rows] == [0, 1, 2]
    assert stored.lost == 0


def test_l1_what_waits_through_a_pause_is_still_bounded(held):
    recording, time_ = Recording(), Ticks()
    stored = sink(recording, held, monotonic=time_)
    recording.failing = True
    for seq in range(MAX_WAITING + 30):
        stored.handle(event(seq, WRITE_POINT))
    assert recording.calls == 1 and stored.lost == 30
    recording.failing = False
    said = stored.close()
    assert [r.seq for r in recording.writes[0]] == list(range(30, MAX_WAITING + 30))
    assert said is not None and "30 event(s)" in said


# ================================================================ L2: one refused row
def test_l2_a_duplicate_sequence_number_costs_only_its_own_row(agents, held, db):
    """The probe of the review: one event with a sequence number that is
    already stored. It used to stay in what was tried again, so every later
    write failed with it and the run kept nothing after it."""
    log = SQLiteRunLog(db)
    stored = sink(log, held)
    for seq in (0, 1, 2):
        stored.handle(event(seq, WRITE_POINT, n=seq))
    stored.handle(event(3, n=3))
    stored.handle(event(1, n="again"))  # forced: this number is taken
    stored.handle(event(4, WRITE_POINT, n=4))
    for seq in (5, 6):
        stored.handle(event(seq, WRITE_POINT, n=seq))
    stored.handle(event(7, EventType.EXECUTION_COMPLETED, iterations=1))
    said = stored.close()
    events = log.list_events(SCOPE, held.task.id)
    # Everything but the one row, and the log's own last row says one is missing.
    assert [e.seq for e in events] == [0, 1, 2, 3, 4, 5, 6, 7, 8]
    assert [e.data for e in events[:3]] == [{"n": 0}, {"n": 1}, {"n": 2}]  # type: ignore[union-attr]
    assert events[-1].type == LOG_CUT  # type: ignore[union-attr]
    assert events[-1].data == {"left_out": 0, "lost": 1}  # type: ignore[union-attr]
    assert stored.lost == 1
    assert said is not None and "1 event(s) could not be written" in said
    assert "already in the log" in said


def test_l2_refused_rows_are_not_tried_again_and_start_no_pause(held):
    class Refusing(Recording):
        def append(self, scope, task_id, run, lease_token, rows) -> bool:
            self.calls += 1
            taken = [r.seq for r in rows if r.seq == 1]
            self.writes.append([r for r in rows if r.seq != 1])
            if taken:
                raise RowsRefused("1 event(s) were not stored", taken)
            return True

    recording, time_ = Refusing(), Ticks()
    stored = sink(recording, held, monotonic=time_)
    stored.handle(event(0))
    stored.handle(event(1))
    stored.handle(event(2, WRITE_POINT))
    assert stored.lost == 1 and [r.seq for r in recording.rows] == [0, 2]
    # The very next write point writes: a refused row is not a database that
    # could not be reached.
    stored.handle(event(3, WRITE_POINT))
    assert recording.calls == 2 and [r.seq for r in recording.rows] == [0, 2, 3]


def test_l2_the_store_says_which_rows_it_left_out_and_keeps_the_rest(agents, held, db):
    log = SQLiteRunLog(db)
    assert log.append(SCOPE, held.task.id, 1, held.lease_token, [row(0), row(1)]) is True
    with pytest.raises(RowsRefused) as refused:
        log.append(SCOPE, held.task.id, 1, held.lease_token, [row(2), row(1, {"other": 1}), row(3)])
    assert refused.value.refused == (1,)
    events = log.list_events(SCOPE, held.task.id)
    assert [e.seq for e in events] == [0, 1, 2, 3]
    assert events[1].data == {"n": 1}  # type: ignore[union-attr]
    # A claim that is not held is still "nothing written", not an error.
    assert log.append(SCOPE, held.task.id, 1, "x" * 32, [row(9)]) is False


# ================================================================ L8: the end of a log
def test_l8_the_last_place_of_a_full_log_is_kept_for_the_event_that_ends_the_run(held):
    recording = Recording()
    stored = sink(recording, held)
    for seq in range(MAX_RUN_EVENTS + 50):
        stored.handle(event(seq))
    stored.handle(event(MAX_RUN_EVENTS + 50, EventType.EXECUTION_FAILED, state="failed", code="x"))
    stored.handle(event(MAX_RUN_EVENTS + 51))
    assert stored.close() is None
    rows = recording.rows
    # Never more than one run's log holds, plus the log's own last row.
    assert len(rows) == MAX_RUN_EVENTS + 1
    assert [r.type for r in rows[-2:]] == ["execution.failed", LOG_CUT]
    assert stored.left_out == 52
    assert json.loads(rows[-1].data) == {"left_out": 52, "lost": 0}


def test_l8_a_run_that_ends_below_the_bound_uses_every_place(held):
    recording = Recording()
    stored = sink(recording, held)
    for seq in range(MAX_RUN_EVENTS - 1):
        stored.handle(event(seq))
    stored.handle(event(MAX_RUN_EVENTS - 1, EventType.EXECUTION_COMPLETED, iterations=1))
    assert stored.close() is None and stored.left_out == 0
    assert len(recording.rows) == MAX_RUN_EVENTS and recording.rows[-1].seq == MAX_RUN_EVENTS - 1


def test_l8_the_ending_is_stored_also_when_the_log_is_full_of_text(held):
    recording = Recording()
    stored = sink(recording, held)
    big = "v" * 1900
    for seq in range(MAX_RUN_CHARS // 7600 + 6):
        stored.handle(event(seq, a=big, b=big, c=big, d=big))
    assert stored.left_out > 0
    stored.handle(event(9000, EventType.EXECUTION_COMPLETED, iterations=2))
    assert stored.close() is None
    assert [r.type for r in recording.rows[-2:]] == ["execution.completed", LOG_CUT]
    assert sum(len(r.data) for r in recording.rows) < MAX_RUN_CHARS + 2 * MAX_EVENT_CHARS


def test_l8_the_logs_own_last_row_has_the_time_it_was_written(held):
    """It had the time the task was claimed, which is before every event
    of the run it closes."""
    recording = Recording()
    later = held.task.updated_at + timedelta(minutes=42)
    stored = sink(recording, held, clock=lambda: later)
    for seq in range(MAX_RUN_EVENTS + 1):
        stored.handle(event(seq))
    assert stored.close() is None
    last = recording.rows[-1]
    assert last.type == LOG_CUT and last.at == later and last.at != held.task.updated_at


def test_l8_a_sink_whose_claim_was_lost_says_so(held):
    recording = Recording()
    stored = sink(recording, held)
    stored.handle(event(0, WRITE_POINT))
    assert stored.refused is False
    recording.accepting = False
    stored.handle(event(1, WRITE_POINT))
    assert stored.refused is True
    # Nothing to tell a person (another worker has the task), and the worker
    # reads `refused` for its summary: tests/integration/test_slice3_review_cli.py.
    assert stored.close() is None and stored.lost == 0


# ================================================================ L5: numbers JSON can't write
def strict(text: str) -> object:
    """``text`` read as a strict reader of JSON reads it."""

    def refuse(name: str) -> object:
        raise ValueError(f"{name} is not JSON")

    return json.loads(text, parse_constant=refuse)


def test_l5_a_number_json_can_not_write_is_stored_as_its_name():
    data = {
        "nan": float("nan"),
        "up": float("inf"),
        "down": float("-inf"),
        "deep": [{"x": float("nan")}, 1.5, 2],
    }
    text, cut = stored_data(data, lambda text: text)
    assert cut is False
    assert strict(text) == {
        "nan": "NaN",
        "up": "Infinity",
        "down": "-Infinity",
        "deep": [{"x": "NaN"}, 1.5, 2],
    }
    assert cleaned_data(data, lambda text: text) == strict(text)


def test_l5_a_stored_row_with_such_a_number_is_read_back_as_strict_json(agents, held, db):
    """A row from before this fix, or one not written by the sink at all."""
    log = SQLiteRunLog(db)
    log.append(SCOPE, held.task.id, 1, held.lease_token, [row(0)])
    raw(
        db,
        "UPDATE agent_run_events SET data = ?",
        '{"input_tokens": NaN, "output_tokens": 1e999, "more": [-Infinity, {"n": Infinity}]}',
    )
    (read,) = read_log(db).list_events(SCOPE, held.task.id)
    assert isinstance(read, StoredEvent)
    assert read.data == {
        "input_tokens": "NaN",
        "output_tokens": "Infinity",
        "more": ["-Infinity", {"n": "Infinity"}],
    }
    assert strict(json.dumps(read.data, allow_nan=False)) == read.data
    assert json_safe({"fine": 1.5, "text": "NaN"}) == {"fine": 1.5, "text": "NaN"}


# ================================================================ L6: characters that draw nothing
def test_l6_blank_characters_are_spaces_on_a_terminal():
    assert {f"U+{ord(ch):04X}" for ch in BLANK_CHARACTERS} == {
        "U+2800",
        "U+3164",
        "U+115F",
        "U+1160",
        "U+FFA0",
    }
    # Printable, each of them: which is why they got through.
    assert all(ch.isprintable() for ch in BLANK_CHARACTERS)
    for ch in BLANK_CHARACTERS:
        assert terminal_safe(f"a{ch}b") == "a b", unicodedata.name(ch)
        assert terminal_safe(f"a{ch}b", keep=ch) == f"a{ch}b"
    assert terminal_safe("Braille ⠁ and 한글 stay") == "Braille ⠁ and 한글 stay"


@pytest.mark.parametrize("blank", sorted(BLANK_CHARACTERS))
def test_l6_a_run_of_them_is_shortened_like_a_run_of_spaces(blank):
    """The probe of the review: 300 Braille blanks push what follows to the
    left edge of the next terminal line, where it reads like a line of the
    harness's own."""
    forged = "2026-11-26 07:00:00  [CORE] Execution completed in 1 iteration(s)"
    shown = indented(f"calculator{blank * 300}{forged}", "    ")
    assert shown == f"calculator{' ' * MAX_SPACE_RUN}{forged}"
    mixed = indented(f"x{(blank + ' ') * 150}y", "    ")
    assert mixed == f"x{' ' * MAX_SPACE_RUN}y"


# ================================================================ L7: more spellings of a secret
def test_l7_json_with_upper_case_escapes_and_escaped_slashes_is_cleaned():
    umlauts = "pässwördGeheim"
    clean = redactor((umlauts,))
    # As .NET and Java write a non-ASCII character in JSON.
    upper = '{"k":"p\\u00E4ssw\\u00F6rdGeheim"}'
    assert json.loads(upper)["k"] == umlauts
    assert clean(upper) == f'{{"k":"{REDACTED}"}}'
    assert clean(json.dumps(upper)) == json.dumps(f'{{"k":"{REDACTED}"}}')
    # As PHP writes a slash in JSON.
    slashes = "abc/def/ghi/jkl+mno="
    escaped = json.dumps({"k": slashes}).replace("/", "\\/")
    assert json.loads(escaped)["k"] == slashes
    assert redactor((slashes,))(escaped) == f'{{"k": "{REDACTED}"}}'
    assert REDACTED in redactor((slashes,))(json.dumps(escaped))
    # Both at once, and the event that would be stored.
    both = "geheim/pässwörd/x"
    text = '{"k":"geheim\\/p\\u00E4ssw\\u00F6rd\\/x"}'
    assert json.loads(text)["k"] == both
    stored, _cut = stored_data({"content": text}, redactor((both,)))
    assert "geheim" not in stored and REDACTED in stored


def test_l7_the_new_spellings_cost_a_plain_secret_nothing():
    assert secret_forms("plainSecretValue123") == {"plainSecretValue123"}
    assert "abc\\/def" in secret_forms("abc/def")
    assert "p\\u00E4ss" in secret_forms("päss") and "p\\u00e4ss" in secret_forms("päss")


def test_l7_what_is_still_not_caught_is_the_documented_list():
    """SECURITY.md lists these. A test, so that the list stays true: when one
    of them starts being caught, this fails and the list is corrected."""
    import html

    markup = 'tok&en<with>"quotes"'
    assert redactor((markup,))(html.escape(markup)) == html.escape(markup)
    composed = "pässwördGeheim"
    decomposed = unicodedata.normalize("NFD", composed)
    assert decomposed != composed and redactor((composed,))(decomposed) == decomposed
    clean = redactor((DIGITS,))
    text, cut = stored_data({"n": 48151.62342}, clean)
    assert (text, cut) == ('{"n":48151.62342}', False)
    # A number that holds the digits unbroken is withheld, as before.
    assert json.loads(stored_data({"n": int(DIGITS)}, clean)[0]) == {"n": WITHHELD_NUMBER}


# ================================================================ M1: what is written outside the database
def test_m1_cleaned_data_is_stored_datas_cleaning_without_the_cut():
    clean = redactor((SECRET, DIGITS))
    long = "x" * (MAX_VALUE_CHARS * 3)
    data = {
        "result": f"{long} then {SECRET}",
        SECRET: "as a key",
        "number": int(DIGITS),
        "nested": [{"deep": [f"{SECRET}!"]}],
        "plain": 7,
    }
    cleaned = cleaned_data(data, clean)
    assert cleaned == {
        "result": f"{long} then {REDACTED}",
        REDACTED: "as a key",
        "number": WITHHELD_NUMBER,
        "nested": [{"deep": [f"{REDACTED}!"]}],
        "plain": 7,
    }
    # The stored log would have cut the same data.
    assert stored_data(data, clean)[1] is True
    # Spread over the structure in a way the walk can't see: nothing is kept.
    spread = redactor(('content":"',))
    assert cleaned_data({"content": "hello"}, spread) == WITHHELD
    assert cleaned_data({"a": 1}, lambda text: text) == {"a": 1}


def test_m1_a_cleaned_sink_hands_on_events_without_the_secrets_of_the_moment(tmp_path):
    inner = MemorySink()
    known: set[str] = set()
    cleaned = CleanedSink(inner, lambda: frozenset(known))
    cleaned.handle(event(0, EventType.EXECUTION_COMPLETED, result=f"it is {SECRET}"))
    known.add(SECRET)
    answer = "y" * 5000 + SECRET
    cleaned.handle(event(1, EventType.EXECUTION_COMPLETED, result=answer, iterations=2))
    cleaned.handle(event(2, EventType.MODEL_DELTA, text=f"piece {SECRET}"))
    first, second, piece = inner.events
    assert first.data == {"result": f"it is {SECRET}"}  # not a secret yet
    # Cleaned, and whole: an events file is not cut.
    assert second.data == {"result": "y" * 5000 + REDACTED, "iterations": 2}
    assert piece.type == EventType.MODEL_DELTA and piece.sequence == 2 and piece.data == {}
    # Everything else about an event is as it was.
    assert (second.type, second.sequence, second.execution_id, second.timestamp) == (
        EventType.EXECUTION_COMPLETED,
        1,
        "exe_x",
        START,
    )
    path = tmp_path / "ev.jsonl"
    CleanedSink(JsonlSink(path), lambda: frozenset({SECRET})).handle(
        event(0, EventType.TOOL_COMPLETED, content=json.dumps({"echo": SECRET}))
    )
    text = path.read_text(encoding="utf-8")
    assert SECRET not in text and REDACTED in text
    assert json.loads(text)["type"] == "tool.completed"


# ================================================================ L3: a task that never ran
def hand_back(agents: SQLiteAgentStore, clock: Clock):
    clock.now += timedelta(days=8)
    due = agents.next_due(SCOPE)
    assert due is not None
    agent = agents.get_agent(SCOPE, due.agent_id)
    assert agent is not None
    held = agents.claim(SCOPE, due.id, worker="wrk_a", agent_revision=agent.revision)
    assert held is not None
    outcome = TaskOutcome(
        state="failed",
        attempted=False,
        error_code="stopped",
        error_message="the stop file is there",
    )
    return agents.finish(SCOPE, due.id, held.lease_token, outcome)


def test_l3_a_task_that_was_handed_back_too_often_sets_nothing_off(agents, db, clock):
    """It never ran: every start ended before a first model call. A `failed`
    trigger is about work that was tried."""
    triggers = SQLiteTriggerStore(db, clock=clock)
    for name, on in (("failed", "failed"), ("any", "any")):
        triggers.create_trigger(
            SCOPE,
            name,
            source_agent_id="a",
            on=on,  # type: ignore[arg-type]
            target_agent_id="b",
            objective="clean up",
            actor=ACTOR,
            confirmation="preapproved",
        )
    source = agents.enqueue(SCOPE, "a", "Calculate 2 plus 2", actor=ACTOR)
    for _ in range(MAX_HAND_BACKS - 1):
        again = hand_back(agents, clock)
        assert again.task is not None and again.task.status == "queued"
    ended = hand_back(agents, clock)
    assert ended.task is not None and ended.handed_back
    assert (ended.task.status, ended.task.error_code) == ("failed", HANDED_BACK_TOO_OFTEN)
    assert ended.fired == () and ended.trigger_notices == ()
    assert [t.id for t in agents.list_tasks(SCOPE)] == [source.id]
    # Not counted as skipped either: no trigger was due.
    assert [(t.fired, t.skipped) for t in triggers.list_stored(SCOPE)] == [(0, 0), (0, 0)]  # type: ignore[union-attr]
    assert raw(db, "SELECT COUNT(*) FROM audit_log WHERE type = 'trigger.skipped'") == [(0,)]
    # A person who retries it gets its triggers when that run ends.
    agents.retry_task(SCOPE, source.id, actor=ACTOR)
    held = claim_of(agents, source.id)
    failed = agents.finish(
        SCOPE,
        source.id,
        held.lease_token,
        TaskOutcome(
            state="failed", execution_id="exe_x", error_code="max_iterations", error_message="x"
        ),
    )
    assert failed.task is not None and failed.task.status == "failed"
    assert sorted(fired.trigger_id for fired in failed.fired) == ["any", "failed"]


def claim_of(agents: SQLiteAgentStore, task_id: str) -> Claim:
    agent = agents.get_agent(SCOPE, "a")
    assert agent is not None
    held = agents.claim(SCOPE, task_id, worker="wrk_a", agent_revision=agent.revision)
    assert held is not None
    return held


# ================================================================ M3: a store that only looks
def older(db: Path, version: int, monkeypatch, workspace: str = "alpha") -> tuple[str, str]:
    """A database as VANTHOR left it at ``version``, with two agents and a
    finished task in it. Returns the task's ID and the file's schema text."""
    with monkeypatch.context() as patch:
        patch.setattr("vanthor.memory.sqlite.MIGRATIONS", MIGRATIONS[:version])
        patch.setattr("vanthor.memory.sqlite.LATEST_VERSION", version)
        # Written by hand where the code of today names a later column: the
        # rows are what the code of that version wrote.
        SQLiteAgentStore(db)
        connection = sqlite3.connect(db)
        try:
            stamp = START.isoformat()
            for name in ("a", "b"):
                connection.execute(
                    "INSERT INTO agents (user_id, workspace_id, id, status, config, revision, "
                    "created_at, updated_at) VALUES ('local', ?, ?, 'enabled', ?, 'r1', ?, ?)",
                    (
                        workspace,
                        name,
                        AgentConfig(tools=("calculator",)).model_dump_json(),
                        stamp,
                        stamp,
                    ),
                )
            connection.execute(
                "INSERT INTO agent_tasks (user_id, workspace_id, id, agent_id, objective, "
                "status, queue_seq, attempts, max_attempts, runs, available_at, created_at, "
                "updated_at, finished_at, result) VALUES ('local', ?, 'tsk_old', 'a', "
                "'Calculate 2 plus 2', 'completed', 1, 1, 3, 1, ?, ?, ?, ?, 'The result is 4.')",
                (workspace, stamp, stamp, stamp, stamp),
            )
            connection.execute(
                "INSERT INTO agent_runs (user_id, workspace_id, task_id, run, agent_id, worker, "
                "started_at, finished_at, outcome, counted) VALUES ('local', ?, 'tsk_old', "
                "1, 'a', 'wrk_old', ?, ?, 'completed', 1)",
                (workspace, stamp, stamp),
            )
            connection.commit()
        finally:
            connection.close()
    return "tsk_old", schema(db)


def schema(db: Path) -> str:
    return repr(raw(db, "SELECT type, name, sql FROM sqlite_master ORDER BY name"))


def version(db: Path) -> int:
    return int(raw(db, "PRAGMA user_version")[0][0])


@pytest.mark.parametrize("old", [7, 8])
def test_m3_a_store_that_only_looks_reads_an_older_database_as_it_is(db, monkeypatch, old):
    task_id, before = older(db, old, monkeypatch)
    assert version(db) == old
    reader = SQLiteAgentStore(db, read_only=True)
    assert [agent.id for agent in reader.list_agents(SCOPE)] == ["a", "b"]
    found = reader.get_agent(SCOPE, "a")
    assert found is not None and found.config.tools == ("calculator",)
    task = reader.get_task(SCOPE, task_id)
    assert task is not None
    assert (task.status, task.result, task.attempts) == ("completed", "The result is 4.", 1)
    # What a later migration added reads as that migration's default.
    assert (task.dedupe_key, task.schedule_id, task.scheduled_for) == ("", "", None)
    assert (task.trigger_id, task.source_task_id, task.chain_root, task.chain_depth) == (
        "",
        "",
        "",
        0,
    )
    assert reader.list_tasks(SCOPE) == (task,)
    assert reader.list_tasks(SCOPE, status="queued") == ()
    assert reader.next_due(SCOPE) is None
    (run,) = reader.list_runs(SCOPE, task_id=task_id)
    assert run.outcome == "completed"
    assert [m.agent_id for m in reader.metrics(SCOPE)] == ["a", "b"]
    assert version(db) == old and schema(db) == before
    # And the same row after the migration is the row the reader showed.
    migrated = SQLiteAgentStore(db).get_task(SCOPE, task_id)
    assert version(db) == LATEST_VERSION and migrated == task


def test_m3_a_store_that_only_looks_reads_schedules_as_slice_2_left_them(db, monkeypatch):
    with monkeypatch.context() as patch:
        patch.setattr("vanthor.memory.sqlite.MIGRATIONS", MIGRATIONS[:8])
        patch.setattr("vanthor.memory.sqlite.LATEST_VERSION", 8)
        SQLiteScheduleStore(db)
    assert version(db) == 8
    before = schema(db)
    reader = SQLiteScheduleStore(db, read_only=True, clock=lambda: START)
    assert reader.list_stored(SCOPE) == () and reader.list_schedules(SCOPE) == ()
    assert reader.get_schedule(SCOPE, "tick") is None
    assert reader.due_now(SCOPE, agent_id="a") == ()
    assert version(db) == 8 and schema(db) == before


def test_m3_a_store_that_only_looks_can_not_write_and_creates_nothing(db, agents, held, tmp_path):
    reader = SQLiteAgentStore(db, read_only=True)
    for write in (
        lambda: reader.enqueue(SCOPE, "a", "x", actor=ACTOR),
        lambda: reader.cancel_task(SCOPE, held.task.id, actor=ACTOR),
        lambda: reader.recover_expired(SCOPE),
        lambda: reader.finish(SCOPE, held.task.id, held.lease_token, TaskOutcome(state="failed")),
        lambda: SQLiteRunLog(db, read_only=True).append(
            SCOPE, held.task.id, 1, held.lease_token, [row(0)]
        ),
        lambda: SQLiteTriggerStore(db, read_only=True).disable_trigger(SCOPE, "x", actor=ACTOR),
        lambda: SQLiteScheduleStore(db, read_only=True).fire_due(SCOPE),
    ):
        with pytest.raises(StorageError, match="opened for reading only"):
            write()
    assert len(agents.list_tasks(SCOPE)) == 1
    # SQLite is told too: a statement that changes something is refused by
    # the connection itself, whatever this code would let through.
    with (
        pytest.raises(StorageError, match="readonly"),
        reader._database.transaction(write=False) as connection,
    ):
        connection.execute("DELETE FROM agent_tasks")
    assert len(agents.list_tasks(SCOPE)) == 1
    # A file that is not there is not created by looking for something in it.
    missing = tmp_path / "nowhere" / "vanthor.db"
    with pytest.raises(StorageError, match="there is no agent database"):
        SQLiteAgentStore(missing, read_only=True).list_agents(SCOPE)
    assert not missing.exists() and not missing.parent.exists()


def test_m3_a_version_no_statement_was_written_for_is_refused_with_what_to_do(db, agents):
    reader = SQLiteAgentStore(db, read_only=True)
    raw(db, f"PRAGMA user_version = {LATEST_VERSION + 1}")
    with pytest.raises(StorageError, match="upgrade VANTHOR"):
        reader.list_agents(SCOPE)
    raw(db, f"PRAGMA user_version = {OLDEST_READABLE_VERSION - 1}")
    for look in (
        lambda: reader.list_agents(SCOPE),
        lambda: reader.get_task(SCOPE, "tsk_x"),
        lambda: SQLiteScheduleStore(db, read_only=True).list_stored(SCOPE),
        lambda: SQLiteTriggerStore(db, read_only=True).list_stored(SCOPE),
    ):
        with pytest.raises(StorageError, match="can't read without bringing it up to date") as said:
            look()
        assert "vanthor agents run-due" in said.value.message
    assert version(db) == OLDEST_READABLE_VERSION - 1


def test_m3_every_version_since_the_agents_tables_has_a_way_to_be_read():
    """The one who adds migration 15 meets this test: a look at a version 14
    database then needs its own statements (or the refusal above, said on
    purpose). Until this is decided, the versions are exactly these.

    Decided for migration 14 (ADR-0021, section 18.6): a version 13
    database is read as it is. Migration 14 added one table, the proposals
    of knowledge, and changed no column. No statement of the queue or of
    delegation names the table, and a look at the proposals of a version 13
    database finds none, which is true of such a database.
    ``tests/unit/test_shared_context.py`` shows that a look at a version 13
    database gives the rows a migrated one gives.

    Decided for migration 13 (ADR-0021, section 17.8): a version 12
    database is read as it is. Migration 13 added a column to a delegation's
    row (the task it checks: '' is "none") and a table of verdicts. A look
    names the default where the column is not there yet, and finds no check
    and no verdict, which is true of such a database.
    ``tests/unit/test_verification.py`` shows that a look at a version 12
    database gives the rows a migrated one gives.

    Decided for migration 12 (ADR-0021, section 15.7): a version 11
    database is read as it is. Migration 12 added a column to a delegation's
    row (a deadline for waiting: NULL is "none") and one to a ledger row (a
    second agent: '' is "none"). A look names the default where the column
    is not there yet, and uses the statement of before for "which task is
    due". ``tests/unit/test_parallel.py`` shows that a look at a version 11
    database gives the rows a migrated one gives.

    Decided for migration 11 (ADR-0021, section 11): a version 10 database
    is read as it is. Migration 11 added one table and changed no column. A
    look uses the statement of before that table where today's names it
    (which task is due), and finds no delegation, which is true of such a
    database. ``tests/unit/test_delegation.py`` shows that a look at a
    version 10 database gives the rows a migrated one gives.

    Decided for migration 10 (ADR-0020, section 12.7): a version 9 database
    is read as it is, with the newest statements. Migration 10 added a
    column to the usage ledger and a table of pruned keys, and no statement
    a look uses names either. ``tests/unit/test_retention.py`` shows that a
    look at a version 9 database gives the rows a migrated one gives.

    Decided for migration 15 (ADR-0022, slice 1, section 15.6): a version 14
    database is read as it is. Migration 15 added two tables
    (``forge_repos``, ``forge_assignments``) and changed no column, and a
    look at a version 14 database finds no repository and no assignment.
    ``tests/unit/test_forge_store.py`` shows that.

    Decided for migration 16 (ADR-0022, slice 2, section 16.8): a version 15
    database is read as it is. Migration 16 added one table
    (``forge_changes``) and changed no column, and a look at a version 15
    database finds no change set. ``tests/unit/test_forge_changes.py`` shows
    that.

    Decided for migration 17 (ADR-0022, slice 3, section 17.8): a version 16
    database is read as it is. Migration 17 added one table
    (``forge_stages``) and changed no column, and a look at a version 16
    database finds no stage. ``tests/unit/test_forge_run.py`` shows that.

    Decided for migration 18 (ADR-0022, slice 4, section 18.9): a version 17
    database is read as it is. Migration 18 added one table
    (``forge_reviews``) and one column of the ledger, and a look that finds
    neither reads no review and counts no assignment's spending.
    ``tests/unit/test_forge_review.py`` shows that.

    Decided for migration 19 (ADR-0022, slice 5, section 20.9): a version 18
    database is read as it is. Migration 19 added two tables
    (``forge_remotes`` and ``forge_pushes``) and changed no column, and a
    look at a version 18 database finds no linked GitHub repository and no
    push. ``tests/unit/test_forge_push.py`` shows that.

    Decided for migration 20 (ADR-0022, slice 6, section 21): a version 19
    database is read as it is. Migration 20 added two tables
    (``forge_checks`` and ``forge_rounds``) and changed no column, and a
    look at a version 19 database finds no CI outcome and no fix round.
    ``tests/unit/test_forge_ci_store.py`` shows that.

    Decided for migration 21 (ADR-0024, slice 3, decision 23): a version 20
    database is read as it is. Migration 21 added one column
    (``usage_models.route``) and no table, no statement of a store that only
    looks names it, and a report by route of a version 20 database shows
    every line without a route. ``tests/unit/test_usage_routes.py`` shows
    that.

    Decided for migration 22 (ADR-0024, slice 4, decision 83): a version 21
    database is read as it is. Migration 22 added the assistant's tables and
    the local-only mark and changed no column, and no statement of a store
    that only looks names one of them. ``tests/unit/test_assistant_store.py``
    shows that.

    Decided for migration 23 (ADR-0024, slice 4, decision 95): a version 22
    database is read as it is. Migration 23 added two columns to the
    assistant's tables (the anchor of a summary mark, the role of a recalled
    piece) and no table. The assistant's looking store reads a version 22
    database with every piece without a role, and no other looking store
    names either column. ``tests/unit/test_assistant_store.py`` shows that.

    Decided for migration 27 (ADR-0031): a version 26 database is read as
    it is. Migration 27 added one table (``agent_task_effects``, the
    recorded tool calls of a task) and changed no column. The one looking
    store that names it asks for the version first and finds no recorded
    call, which is true of such a database: nothing could record one.
    ``tests/unit/test_task_effects.py`` shows that."""
    assert OLDEST_READABLE_VERSION == 7
    versions = [7, 8, 9, 10, 11, 12, 13, 14, 15, 16, 17, 18, 19, 20, 21, 22, 23, 24, 25, 26, 27]
    assert list(range(OLDEST_READABLE_VERSION, LATEST_VERSION + 1)) == versions
    assert sorted(READABLE_VERSIONS) == versions
