"""The stored event log of a background run (ADR-0020, slice 3): what is
kept of an event, the store, and the sink that fills it.

Nothing here waits. The clock is handed in, and a "storage that fails" is an
object that fails when the test says so.
"""

from __future__ import annotations

import json
import sqlite3
from datetime import UTC, datetime, timedelta
from pathlib import Path
from types import SimpleNamespace

import pytest
from pydantic import SecretStr, ValidationError

from vanthor.cli.runlog import (
    LOG_BUSY_TIMEOUT_SECONDS,
    MAX_WAITING,
    RETRY_PAUSES_SECONDS,
    RunLogSink,
    event_line,
    open_log,
)
from vanthor.cli.secrets import stored_text_secrets
from vanthor.core.errors import StorageError
from vanthor.memory import Scope
from vanthor.memory.agents import AgentConfig, Claim, TaskOutcome
from vanthor.memory.runlog import (
    LOG_CUT,
    MAX_DEPTH,
    MAX_EVENT_CHARS,
    MAX_KEY_CHARS,
    MAX_RUN_CHARS,
    MAX_RUN_EVENTS,
    MAX_VALUE_CHARS,
    WITHHELD_NUMBER,
    EventRow,
    InvalidEvent,
    RowsRefused,
    RunLog,
    StoredEvent,
    stored_data,
)
from vanthor.memory.sqlite_agents import SQLiteAgentStore
from vanthor.memory.sqlite_runlog import SQLiteRunLog, has_run_log_table
from vanthor.observability.events import Event, EventType
from vanthor.security.secrets import REDACTED, RESERVED_VARIABLES, redact, redactor

SCOPE = Scope(user_id="local", workspace_id="alpha")
OTHER = Scope(user_id="local", workspace_id="beta")
START = datetime(2026, 11, 26, 12, 7, tzinfo=UTC)
ACTOR = "os:test"
# Letters only: can't be part of an ID, a digest or a number.
SECRET = "ZQXsecretJKVcanaryWYP"
AWKWARD = 'pass"word\\with\nnew line & é'
DIGITS = "4815162342"
CLEAN = redactor((SECRET, AWKWARD, DIGITS))


def same(text: str) -> str:
    return text


class Clock:
    def __init__(self) -> None:
        self.now = START

    def __call__(self) -> datetime:
        return self.now

    def advance(self, **delta: float) -> None:
        self.now += timedelta(**delta)


@pytest.fixture
def db(tmp_path: Path) -> Path:
    return tmp_path / "data" / "vanthor.db"


@pytest.fixture
def clock() -> Clock:
    return Clock()


@pytest.fixture
def agents(db: Path, clock: Clock) -> SQLiteAgentStore:
    store = SQLiteAgentStore(db, clock=clock)
    for scope in (SCOPE, OTHER):
        store.create_agent(
            scope,
            "reporter",
            AgentConfig(tools=("calculator",), max_attempts=3),
            actor=ACTOR,
            confirmation="preapproved",
        )
    return store


@pytest.fixture
def log(db: Path, agents: SQLiteAgentStore) -> SQLiteRunLog:
    return SQLiteRunLog(db)


def claim(agents: SQLiteAgentStore, scope: Scope = SCOPE) -> Claim:
    task = agents.next_due(scope) or agents.enqueue(scope, "reporter", "work", actor=ACTOR)
    agent = agents.get_agent(scope, "reporter")
    assert agent is not None
    claimed = agents.claim(scope, task.id, worker="wrk_a", agent_revision=agent.revision)
    assert claimed is not None
    return claimed


def row(seq: int, data: dict | None = None, type_: str = "model.invoked") -> EventRow:
    text, cut = stored_data(data or {"n": seq}, same)
    return EventRow(seq=seq, at=START, type=type_, data=text, cut=cut)


def event(seq: int, type_: EventType = EventType.STATE_CHANGED, **data: object) -> Event:
    return Event(type=type_, execution_id="exe_x", sequence=seq, timestamp=START, data=data)


def raw(db: Path, sql: str, *values: object) -> list[tuple]:
    connection = sqlite3.connect(db)
    try:
        rows = connection.execute(sql, values).fetchall()
        connection.commit()
        return rows
    finally:
        connection.close()


# ================================================================ what is kept of an event
def test_plain_data_is_stored_as_it_is():
    text, cut = stored_data({"b": 1, "a": ["x", None, True, 1.5], "c": {"d": "e"}}, CLEAN)
    assert json.loads(text) == {"a": ["x", None, True, 1.5], "b": 1, "c": {"d": "e"}}
    assert cut is False
    # One stable text: keys in order, no spaces.
    assert text == '{"a":["x",null,true,1.5],"b":1,"c":{"d":"e"}}'


def test_a_secret_is_removed_wherever_it_is():
    data = {
        "result": f"token={SECRET}",
        "nested": {"list": [f"a {SECRET} b", {"deep": SECRET}]},
        SECRET: "as a key",
        "tuple": (SECRET,),
    }
    text, cut = stored_data(data, CLEAN)
    assert SECRET not in text and text.count(REDACTED) == 5
    assert json.loads(text)[REDACTED] == "as a key"
    assert cut is False  # cleaned is not cut


def test_a_secret_is_removed_in_the_forms_json_writes_it():
    """A tool's result is JSON text inside the event's data, so a value with
    a quote or a newline is in there escaped, once or twice."""
    inner = json.dumps({"message": f"failed with {AWKWARD}"})
    data = {"plain": AWKWARD, "json": inner, "twice": json.dumps({"result": inner})}
    text, _cut = stored_data(data, CLEAN)
    assert text.count(REDACTED) == 3
    for form in (AWKWARD, json.dumps(AWKWARD)[1:-1], "word\\\\with", "new line"):
        assert form not in text


def test_a_secret_made_of_digits_is_removed_also_as_a_number():
    text, cut = stored_data({"pin": int(DIGITS), "other": 7, "text": f"pin {DIGITS}"}, CLEAN)
    loaded = json.loads(text)
    assert loaded == {"pin": WITHHELD_NUMBER, "other": 7, "text": f"pin {REDACTED}"}
    assert cut is True


def test_a_long_text_is_cut_after_it_was_cleaned_never_before():
    """The secret lies across the place where the text is cut. Cut first,
    its first half would be stored and nothing would recognise it."""
    half = len(SECRET) // 2
    lead = "x" * (MAX_VALUE_CHARS - half)
    text, cut = stored_data({"result": lead + SECRET + "y" * 500}, CLEAN)
    assert cut is True
    assert SECRET not in text and SECRET[:half] not in text and SECRET[:6] not in text
    stored = json.loads(text)["result"]
    assert stored.startswith(lead + REDACTED[:half])
    assert "more characters]" in stored
    # A short text with the secret is cleaned and not cut.
    assert stored_data({"result": SECRET}, CLEAN) == (f'{{"result":"{REDACTED}"}}', False)


def test_a_long_key_is_cut_and_a_deep_value_is_left_out():
    text, cut = stored_data({"k" * (MAX_KEY_CHARS + 50): 1}, same)
    (key,) = json.loads(text)
    assert cut is True and key.startswith("k" * MAX_KEY_CHARS + " [cut: 50 more")
    deep: object = "bottom"
    for _ in range(MAX_DEPTH + 2):
        deep = {"in": deep}
    text, cut = stored_data({"top": deep}, same)
    assert cut is True and "bottom" not in text and "nested too deep" in text


def test_an_event_that_is_still_too_large_is_stored_without_its_data():
    data = {f"k{number}": "v" * MAX_VALUE_CHARS for number in range(6)}
    text, cut = stored_data(data, same)
    assert cut is True and len(text) <= MAX_EVENT_CHARS
    assert list(json.loads(text)) == ["cut"] and "is not stored" in text
    # The largest text this function returns is a row the store takes.
    most = {f"k{number}": "v" * 1990 for number in range(3)} | {"last": "v" * 1900}
    text, cut = stored_data(most, same)
    assert cut is False and 7000 < len(text) <= MAX_EVENT_CHARS
    EventRow(seq=0, at=START, type="tool.completed", data=text)


def test_what_cleaning_still_changes_as_a_whole_is_not_stored():
    """A cleaner that knows a secret the walk over the values can't see:
    here one that lies across a key and its value."""

    def clean(text: str) -> str:
        return text.replace('user":"root', REDACTED)

    text, cut = stored_data({"user": "root", "other": "kept?"}, clean)
    assert cut is True and list(json.loads(text)) == ["withheld"]
    assert "root" not in text and "kept?" not in text


def test_what_is_not_json_is_kept_as_its_cleaned_text():
    class Odd:
        def __str__(self) -> str:
            return f"odd {SECRET}"

    text, _cut = stored_data({"odd": Odd(), 5: "number as key"}, CLEAN)
    assert json.loads(text) == {"odd": f"odd {REDACTED}", "5": "number as key"}


def test_a_row_is_an_event_type_and_a_json_text():
    with pytest.raises(ValidationError):
        EventRow(seq=0, at=START, type="Not A Type", data="{}")
    with pytest.raises(ValidationError):
        EventRow(seq=-1, at=START, type="model.invoked", data="{}")
    with pytest.raises(ValidationError):
        EventRow(seq=0, at=START, type="model.invoked", data="x" * (MAX_EVENT_CHARS + 1))


# ================================================================ redaction, prepared once
def test_a_prepared_redactor_is_redact():
    text = f"a {SECRET} b {DIGITS} c"
    assert (
        redactor((SECRET, DIGITS))(text)
        == redact(text, (SECRET, DIGITS))
        == (f"a {REDACTED} b {REDACTED} c")
    )
    assert redactor(())(text) == text and redactor(("",))(text) == text
    # Longest first: a secret that contains another is removed whole.
    assert redactor(("abcdefgh", "abcdefghijkl"))("x abcdefghijkl y") == f"x {REDACTED} y"


def test_what_a_background_run_must_never_store(monkeypatch):
    # All of them, not the ones this test goes on to set: whichever is set
    # where the tests run (CLAUDE_CODE_OAUTH_TOKEN in an agent's own shell)
    # would be one more value in the sets below.
    for name in RESERVED_VARIABLES:
        monkeypatch.delenv(name, raising=False)
    broker = SimpleNamespace(known_values=lambda: frozenset({"broker-secret-value"}))
    settings = SimpleNamespace(
        anthropic_api_key=SecretStr("settings-key-value"), bedrock_api_key=None
    )
    values = stored_text_secrets(settings, broker)  # type: ignore[arg-type]
    assert values() == {"broker-secret-value", "settings-key-value"}
    # Asked each time: what is set later is known later, and a value too
    # short to be told from ordinary text is not looked for.
    monkeypatch.setenv("OPENAI_API_KEY", "openai-key-value")
    monkeypatch.setenv("ANTHROPIC_AUTH_TOKEN", "short")
    assert values() == {"broker-secret-value", "settings-key-value", "openai-key-value"}
    nothing = SimpleNamespace(anthropic_api_key=None, bedrock_api_key=None)
    bare = stored_text_secrets(nothing, None)  # type: ignore[arg-type]
    assert bare() == {"openai-key-value"}
    # The Bedrock key (ADR-0023), from the settings and from the environment.
    held = SimpleNamespace(anthropic_api_key=None, bedrock_api_key=SecretStr("bedrock-in-settings"))
    monkeypatch.setenv("AWS_BEARER_TOKEN_BEDROCK", "bedrock-in-environment")
    assert stored_text_secrets(held, None)() == {  # type: ignore[arg-type]
        "openai-key-value",
        "bedrock-in-settings",
        "bedrock-in-environment",
    }


# ================================================================ the store
def test_the_store_is_a_run_log(log, db):
    assert isinstance(log, RunLog) and log.path == db
    assert has_run_log_table(db) is True
    assert has_run_log_table(db.parent / "nothing.db") is False
    opened = open_log(db)
    assert isinstance(opened, SQLiteRunLog) and LOG_BUSY_TIMEOUT_SECONDS == 1.0


def test_events_are_written_and_read_back_in_order(log, agents):
    held = claim(agents)
    rows = [row(2, {"b": 2}, "tool.completed"), row(0, {"a": "x"}), row(1)]
    assert log.append(SCOPE, held.task.id, held.run, held.lease_token, rows) is True
    events = log.list_events(SCOPE, held.task.id)
    assert [e.seq for e in events] == [0, 1, 2]
    first = events[0]
    assert isinstance(first, StoredEvent)
    assert (first.task_id, first.run, first.type, first.data) == (
        held.task.id,
        1,
        "model.invoked",
        {"a": "x"},
    )
    assert first.at == START and first.cut is False
    assert log.list_events(SCOPE, held.task.id, run=1) == events
    assert log.list_events(SCOPE, held.task.id, run=2) == ()
    assert log.list_events(SCOPE, "tsk_missing") == ()
    assert log.append(SCOPE, held.task.id, held.run, held.lease_token, []) is True


def test_only_the_worker_that_holds_the_task_writes_its_log(log, agents, clock):
    held = claim(agents)
    token = held.lease_token
    assert log.append(SCOPE, held.task.id, held.run, "x" * 32, [row(0)]) is False
    assert log.append(SCOPE, held.task.id, held.run + 1, token, [row(0)]) is False
    assert log.append(SCOPE, "tsk_missing", 1, token, [row(0)]) is False
    assert log.append(OTHER, held.task.id, held.run, token, [row(0)]) is False
    assert log.list_events(SCOPE, held.task.id) == ()
    assert log.append(SCOPE, held.task.id, held.run, token, [row(0)]) is True
    # The lease runs out, the task is recovered and claimed again: the first
    # worker writes nothing more, and the second run has a log of its own.
    clock.advance(hours=2)
    agents.recover_expired(SCOPE)
    assert log.append(SCOPE, held.task.id, held.run, token, [row(1)]) is False
    again = claim(agents)
    assert again.task.id == held.task.id and again.run == 2
    assert log.append(SCOPE, again.task.id, held.run, again.lease_token, [row(1)]) is False
    assert log.append(SCOPE, again.task.id, again.run, again.lease_token, [row(0)]) is True
    assert [(e.run, e.seq) for e in log.list_events(SCOPE, held.task.id)] == [(1, 0), (2, 0)]
    assert [e.seq for e in log.list_events(SCOPE, held.task.id, run=2)] == [0]
    # And when the run is over nothing is added to it.
    agents.finish(SCOPE, again.task.id, again.lease_token, TaskOutcome(state="completed"))
    assert log.append(SCOPE, again.task.id, again.run, again.lease_token, [row(1)]) is False


def test_logs_are_isolated_by_scope(log, agents):
    mine, other = claim(agents), claim(agents, OTHER)
    log.append(SCOPE, mine.task.id, 1, mine.lease_token, [row(0, {"who": "alpha"})])
    log.append(OTHER, other.task.id, 1, other.lease_token, [row(0, {"who": "beta"})])
    assert log.list_events(OTHER, mine.task.id) == ()
    (event_,) = log.list_events(OTHER, other.task.id)
    assert isinstance(event_, StoredEvent) and event_.data == {"who": "beta"}


def test_the_store_refuses_rows_past_the_end_of_one_runs_log(log, agents):
    held = claim(agents)
    full = [row(seq) for seq in range(MAX_RUN_EVENTS)]
    assert log.append(SCOPE, held.task.id, 1, held.lease_token, full) is True
    two = [row(MAX_RUN_EVENTS), row(MAX_RUN_EVENTS + 1)]
    with pytest.raises(StorageError, match="is full"):
        log.append(SCOPE, held.task.id, 1, held.lease_token, two)
    # Room for the log's own last row, and for nothing after it.
    assert log.append(SCOPE, held.task.id, 1, held.lease_token, two[:1]) is True
    with pytest.raises(StorageError, match="is full"):
        log.append(SCOPE, held.task.id, 1, held.lease_token, two[1:])
    assert len(log.list_events(SCOPE, held.task.id)) == MAX_RUN_EVENTS + 1


def test_the_same_event_twice_is_a_storage_error_and_only_that_row_is_left_out(log, agents):
    """L2 of slice 3's review. It used to be: the whole write is undone. One
    row whose place is taken then cost a run every row written with it, and
    every later write too, because the row stayed in what was tried again."""
    held = claim(agents)
    log.append(SCOPE, held.task.id, 1, held.lease_token, [row(0, {"first": True})])
    with pytest.raises(StorageError) as refused:
        log.append(
            SCOPE,
            held.task.id,
            1,
            held.lease_token,
            [row(1), row(0, {"first": False}), row(2), row(1), row(3)],
        )
    # Still a storage error, and it says which rows: the two whose sequence
    # numbers were taken (one before this write, one by this write itself).
    assert isinstance(refused.value, RowsRefused) and refused.value.refused == (0, 1)
    assert refused.value.code == "run_log_rows_refused"
    assert "2 event(s) of run 1" in refused.value.message
    events = log.list_events(SCOPE, held.task.id)
    assert [e.seq for e in events] == [0, 1, 2, 3]
    # The row that was there first is the one that stays.
    assert events[0].data == {"first": True}  # type: ignore[union-attr]


def test_one_bad_row_does_not_keep_the_others_from_being_read(log, agents, db):
    held = claim(agents)
    log.append(SCOPE, held.task.id, 1, held.lease_token, [row(seq) for seq in range(4)])
    raw(db, "UPDATE agent_run_events SET data = 'not json' WHERE seq = 1")
    raw(db, "UPDATE agent_run_events SET data = '[1]' WHERE seq = 2")
    raw(db, "UPDATE agent_run_events SET at = 'yesterday' WHERE seq = 3")
    events = log.list_events(SCOPE, held.task.id)
    assert [type(e) for e in events] == [StoredEvent, InvalidEvent, InvalidEvent, InvalidEvent]
    assert [e.seq for e in events] == [0, 1, 2, 3]
    assert events[1] == InvalidEvent(task_id=held.task.id, run=1, seq=1)


def test_the_log_is_not_part_of_the_audit_log(log, agents, db):
    """A log line is not a decision. Writing one adds no audit record, and
    removing rows (as a later prune will) breaks no chain."""
    from vanthor.memory import SQLiteSecurityStore

    held = claim(agents)
    security = SQLiteSecurityStore(db)
    before = len(list(security.list_records(SCOPE, limit=200)))
    log.append(SCOPE, held.task.id, 1, held.lease_token, [row(0), row(1)])
    assert len(list(security.list_records(SCOPE, limit=200))) == before
    raw(db, "DELETE FROM agent_run_events")
    assert security.verify(SCOPE).ok


# ================================================================ the sink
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


@pytest.fixture
def held(agents: SQLiteAgentStore) -> Claim:
    return claim(agents)


class Ticks:
    """The time a sink measures its pauses with: it passes when a test says so."""

    def __init__(self) -> None:
        self.now = 1000.0

    def __call__(self) -> float:
        return self.now


def sink(log: RunLog, held: Claim, *secrets: str, **options) -> RunLogSink:
    return RunLogSink(log, SCOPE, held, lambda: frozenset(secrets), **options)


def test_the_sink_writes_before_a_long_step_after_a_result_and_at_the_end(held):
    recording = Recording()
    stored = sink(recording, held)
    stored.handle(event(0, EventType.EXECUTION_CREATED, objective="o"))
    stored.handle(event(1))
    assert recording.calls == 0  # waiting in memory
    stored.handle(event(2, EventType.MODEL_INVOKED))
    assert [r.seq for r in recording.writes[0]] == [0, 1, 2]
    stored.handle(event(3, EventType.MODEL_DELTA, text="piece"))
    stored.handle(event(4, EventType.MODEL_RESPONDED))
    stored.handle(event(5, EventType.TOOL_REQUESTED))
    assert len(recording.writes) == 1
    stored.handle(event(6, EventType.POLICY_ALLOWED))
    stored.handle(event(7, EventType.TOOL_COMPLETED))
    stored.handle(event(8, EventType.TOOL_FAILED))
    stored.handle(event(9))
    assert [[r.seq for r in write] for write in recording.writes[1:]] == [[4, 5, 6], [7], [8]]
    stored.handle(event(10, EventType.EXECUTION_COMPLETED))
    assert recording.writes[-1][-1].type == "execution.completed"
    assert stored.close() is None
    # The pieces of streamed text are not stored: the whole text is.
    assert [r.seq for r in recording.rows] == [0, 1, 2, 4, 5, 6, 7, 8, 9, 10]
    assert (stored.left_out, stored.lost) == (0, 0)
    # What ties the log to the audit records of the same run.
    assert json.loads(recording.rows[0].data) == {"execution_id": "exe_x", "objective": "o"}


def test_what_is_waiting_at_the_end_is_written_by_close(held):
    recording = Recording()
    stored = sink(recording, held)
    stored.handle(event(0))
    stored.handle(event(1))
    assert stored.close() is None
    assert [r.seq for r in recording.rows] == [0, 1]
    assert stored.close() is None and len(recording.writes) == 1


def test_the_sink_cleans_with_the_secrets_of_the_moment(held):
    recording = Recording()
    known: set[str] = set()
    stored = RunLogSink(recording, SCOPE, held, lambda: frozenset(known))
    stored.handle(event(0, text=f"before {SECRET}"))
    known.add(SECRET)
    stored.handle(event(1, text=f"after {SECRET}", n=5))
    known.add(AWKWARD)
    stored.handle(event(2, EventType.TOOL_COMPLETED, result=json.dumps({"x": AWKWARD})))
    texts = [r.data for r in recording.rows]
    assert SECRET in texts[0]  # not a secret yet when it was stored
    assert SECRET not in texts[1] and REDACTED in texts[1]
    assert "new line" not in texts[2] and REDACTED in texts[2]


def test_a_write_the_database_refuses_is_tried_again_later(held):
    """It used to be tried again at the very next write point. Since L1 of
    slice 3's review that is after a pause: here the pause has passed each
    time (the next test is about the pause itself)."""
    recording, time_ = Recording(), Ticks()
    stored = sink(recording, held, monotonic=time_)
    recording.failing = True
    stored.handle(event(0, EventType.MODEL_INVOKED))
    time_.now += RETRY_PAUSES_SECONDS[0]
    stored.handle(event(1, EventType.MODEL_INVOKED))
    assert recording.calls == 2 and recording.writes == []
    recording.failing = False
    time_.now += RETRY_PAUSES_SECONDS[1]
    stored.handle(event(2, EventType.MODEL_INVOKED))
    assert [r.seq for r in recording.rows] == [0, 1, 2]
    assert stored.close() is None and stored.lost == 0


def test_what_could_not_be_written_by_the_end_is_counted_and_said(held):
    recording = Recording()
    stored = sink(recording, held)
    stored.handle(event(0, EventType.MODEL_INVOKED))
    recording.failing = True
    stored.handle(event(1, EventType.MODEL_INVOKED))
    stored.handle(event(2))
    said = stored.close()
    assert said is not None and stored.lost == 2
    assert f"run {held.run} of task {held.task.id}" in said
    assert "2 event(s) could not be written (database is locked)" in said
    assert [r.seq for r in recording.rows] == [0]


def test_only_so_many_events_wait_for_a_write_that_keeps_failing(held):
    recording = Recording()
    stored = sink(recording, held)
    recording.failing = True
    for seq in range(MAX_WAITING + 30):
        stored.handle(event(seq, EventType.MODEL_INVOKED))
    assert stored.lost == 30
    recording.failing = False
    said = stored.close()
    # The newest are kept, and the log's own last row says what is missing.
    assert [r.seq for r in recording.writes[0]] == list(range(30, MAX_WAITING + 30))
    (last,) = recording.writes[1]
    assert last.type == LOG_CUT and last.seq == MAX_WAITING + 30 and last.cut is True
    assert json.loads(last.data) == {"left_out": 0, "lost": 30}
    assert said is not None and "30 event(s)" in said


def test_a_run_with_more_events_than_one_log_holds_is_cut_and_says_so(held):
    """Since L8 of slice 3's review the last place of a log is kept for the
    event that ends the run, so one event fewer of the others is stored than
    before: 8 of these are left out where it used to be 7."""
    recording = Recording()
    stored = sink(recording, held)
    for seq in range(MAX_RUN_EVENTS + 7):
        stored.handle(event(seq))
    assert stored.left_out == 8
    stored.handle(event(MAX_RUN_EVENTS + 7, EventType.EXECUTION_COMPLETED, iterations=3))
    assert stored.left_out == 8
    # Not a failure of storing: nothing is reported, the log itself says it.
    assert stored.close() is None
    rows = recording.rows
    assert len(rows) == MAX_RUN_EVENTS + 1
    # The log still says how its run ended, and then that it is not whole.
    assert rows[-2].type == "execution.completed" and rows[-2].seq == MAX_RUN_EVENTS + 7
    assert rows[-1].type == LOG_CUT and rows[-1].seq == MAX_RUN_EVENTS + 8
    assert json.loads(rows[-1].data) == {"left_out": 8, "lost": 0}


def test_a_run_with_more_text_than_one_log_holds_is_cut(held):
    recording = Recording()
    stored = sink(recording, held)
    big = "v" * 1900
    needed = MAX_RUN_CHARS // 7600 + 2
    for seq in range(needed + 5):
        stored.handle(event(seq, a=big, b=big, c=big, d=big))
    assert stored.left_out > 0 and stored.close() is None
    rows = recording.rows
    assert rows[-1].type == LOG_CUT
    assert sum(len(r.data) for r in rows[:-1]) < MAX_RUN_CHARS + MAX_EVENT_CHARS


def test_a_worker_that_lost_its_task_stores_nothing_more(held):
    recording = Recording()
    stored = sink(recording, held)
    stored.handle(event(0, EventType.MODEL_INVOKED))
    recording.accepting = False
    stored.handle(event(1, EventType.MODEL_INVOKED))
    calls = recording.calls
    stored.handle(event(2, EventType.MODEL_INVOKED))
    stored.handle(event(3))
    # Not asked again, and not a problem to report: another worker has it.
    assert recording.calls == calls and stored.close() is None
    assert [r.seq for r in recording.rows] == [0] and stored.lost == 0


def test_a_sink_never_breaks_a_run(held):
    class Broken(Recording):
        def append(self, scope, task_id, run, lease_token, rows) -> bool:
            raise RuntimeError("not a storage error at all")

    def no_secrets() -> frozenset[str]:
        raise OSError("the environment is gone")

    stored = RunLogSink(Recording(), SCOPE, held, no_secrets)
    stored.handle(event(0))
    assert stored.lost == 1
    assert "1 event(s) could not be written (OSError)" in (stored.close() or "")
    stored = sink(Broken(), held)
    stored.handle(event(0, EventType.MODEL_INVOKED))
    assert stored.lost == 1
    said = stored.close()
    assert said is not None and "RuntimeError" in said


def test_the_sink_and_the_store_together(log, agents, held):
    stored = sink(log, held, SECRET)
    stored.handle(event(0, EventType.EXECUTION_CREATED, objective="o"))
    stored.handle(event(1, EventType.TOOL_COMPLETED, result=f"it said {SECRET}"))
    stored.handle(event(2, EventType.EXECUTION_COMPLETED, state="completed"))
    assert stored.close() is None
    events = log.list_events(SCOPE, held.task.id)
    assert [e.type for e in events] == [  # type: ignore[union-attr]
        "execution.created",
        "tool.completed",
        "execution.completed",
    ]
    assert events[1].data == {"result": f"it said {REDACTED}"}  # type: ignore[union-attr]


# ================================================================ one line for an event
def stored_event(type_: str, data: dict, cut: bool = False) -> StoredEvent:
    return StoredEvent(task_id="tsk_x", run=1, seq=3, at=START, type=type_, data=data, cut=cut)


def test_a_stored_event_reads_like_the_console_line_of_the_same_event():
    from vanthor.observability.events import render

    data = {"tool": "calculator", "content": "425", "tool_call_id": "c1"}
    live = render(event(3, EventType.TOOL_COMPLETED, **data))
    assert live is not None and event_line(stored_event("tool.completed", data)) == live
    assert event_line(stored_event("tool.completed", data, cut=True)) == f"{live}  [cut]"


def test_an_event_that_can_not_be_rendered_is_shown_as_it_is_stored():
    line = event_line(stored_event("future.thing", {"b": 2, "a": 1}))
    assert line == '[future.thing] {"a": 1, "b": 2}'
    cut = event_line(stored_event("tool.completed", {"cut": "this event's data"}, cut=True))
    assert cut.endswith("[cut]")


def test_the_logs_own_last_row_says_what_is_missing():
    line = event_line(stored_event(LOG_CUT, {"left_out": 7, "lost": 2}, cut=True))
    assert "7 further event(s) were not stored" in line and "2 could not be written" in line
    assert str(MAX_RUN_EVENTS) in line
