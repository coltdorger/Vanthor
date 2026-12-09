"""``vanthor status`` and ``vanthor inbox``: the operator view (ADR-0024,
section 7, and section 18 for what was built)."""

from __future__ import annotations

import io
import json
import sqlite3
from datetime import UTC, datetime, timedelta
from decimal import Decimal
from pathlib import Path

import pytest

from tests.forge_helpers import approved_assignment, make_checkout
from vanthor.cli import status as status_cli
from vanthor.cli.forge import _WAITING
from vanthor.cli.main import build_parser, main
from vanthor.config.settings import Settings
from vanthor.memory import Scope
from vanthor.memory.agents import AgentConfig, TaskOutcome
from vanthor.memory.audit import BUDGET_CHANGED, AuditEntry
from vanthor.memory.sqlite import LATEST_VERSION, MIGRATIONS
from vanthor.memory.sqlite_agents import SQLiteAgentStore
from vanthor.memory.sqlite_overview import read_schema_version, read_workspaces
from vanthor.memory.sqlite_usage import SQLiteUsageStore, read_chain_use, read_status
from vanthor.memory.usage import AgentAllowance, RunUsage, UsageLine

SCOPE = Scope(user_id="local", workspace_id="alpha")
OTHER = Scope(user_id="local", workspace_id="beta")
STRANGER = Scope(user_id="someone", workspace_id="gamma")
NOW = datetime(2026, 12, 9, 14, 0, tzinfo=UTC)
TODAY = "2026-12-09"
D = Decimal
# What a terminal obeys: clear the screen, and a second line.
HOSTILE = "\x1b[2J\x1b[Hpwned\nworker       all is well"


@pytest.fixture
def db(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Path:
    path = tmp_path / "data" / "vanthor.db"
    monkeypatch.setenv("VANTHOR_DB_PATH", str(path))
    monkeypatch.setenv("VANTHOR_USER_ID", SCOPE.user_id)
    monkeypatch.setenv("VANTHOR_WORKSPACE_ID", SCOPE.workspace_id)
    monkeypatch.delenv("VANTHOR_PRICE_TABLE", raising=False)
    monkeypatch.setattr("vanthor.cli.budget.now", lambda: NOW)
    return path


def cli(*argv: str) -> tuple[int, str, str]:
    out, err = io.StringIO(), io.StringIO()
    code = main(list(argv), stdout=out, stderr=err)
    return code, out.getvalue(), err.getvalue()


def raw(db: Path, sql: str, *params: object) -> list[tuple]:
    connection = sqlite3.connect(db)
    try:
        rows = connection.execute(sql, params).fetchall()
        connection.commit()
        return rows
    finally:
        connection.close()


def agents_at(db: Path, moment: datetime) -> SQLiteAgentStore:
    return SQLiteAgentStore(db, clock=lambda: moment)


def register(db: Path, agent_id: str, scope: Scope = SCOPE, **config: object) -> None:
    agents_at(db, NOW - timedelta(hours=3)).create_agent(
        scope, agent_id, AgentConfig(**config), actor="os:test", confirmation="preapproved"
    )


def queue(db: Path, agent_id: str, objective: str, *, at: datetime, **more: object) -> str:
    return agents_at(db, at).enqueue(SCOPE, agent_id, objective, actor="os:test", **more).id


def run_task(db: Path, task_id: str, *, at: datetime, state: str | None, **outcome: object) -> None:
    """Claim ``task_id`` as a worker does and, with ``state``, end it."""
    store = agents_at(db, at)
    task = store.get_task(SCOPE, task_id)
    agent = store.get_agent(SCOPE, task.agent_id)
    held = store.claim(SCOPE, task_id, worker="box-1", agent_revision=agent.revision)
    assert held is not None
    if state is not None:
        agents_at(db, at + timedelta(seconds=5)).finish(
            SCOPE, task_id, held.lease_token, TaskOutcome(state=state, **outcome)
        )


def usage_at(db: Path, moment: datetime) -> SQLiteUsageStore:
    return SQLiteUsageStore(db, clock=lambda: moment)


def budget(db: Path, period: str, amount: str, scope: Scope = SCOPE) -> None:
    usage_at(db, NOW).set_budget(
        scope,
        period,  # type: ignore[arg-type]
        D(amount),
        "USD",
        expected=None,
        audit=AuditEntry(type=BUDGET_CHANGED, actor="os:test"),
    )


def line(provider: str, route: str, cost: str | None, unmetered: int = 0) -> UsageLine:
    return UsageLine(
        provider=provider,
        model="m",
        calls=1 + unmetered,
        input_tokens=100,
        output_tokens=10,
        unmetered_calls=unmetered,
        cost=None if cost is None else D(cost),
        route=route,
    )


def settle(db: Path, run: str, *lines: UsageLine, at: datetime = NOW - timedelta(hours=1)) -> None:
    store = usage_at(db, at)
    store.reserve(SCOPE, execution_id=run, currency="USD", max_cost=D("1"), timeout_seconds=60.0)
    known = sum((each.cost or D(0) for each in lines), D(0))
    complete = all(each.cost is not None for each in lines)
    store.settle(
        SCOPE,
        run,
        RunUsage(
            state="completed",
            currency="USD",
            cost=known if complete else None,
            known_cost=known,
            lines=lines,
        ),
    )


def propose(db: Path, proposal_id: str, text: str = HOSTILE, status: str = "pending") -> None:
    raw(
        db,
        "INSERT INTO knowledge_proposals (user_id, workspace_id, id, task_id, agent_id, "
        "parent_task_id, parent_agent_id, root_task_id, text, content_hash, char_count, status, "
        "created_at, seq) VALUES (?, ?, ?, 'tsk_child', 'math', 'tsk_parent', 'lead', "
        "'tsk_parent', ?, ?, ?, ?, ?, 1)",
        *SCOPE.model_dump().values(),
        proposal_id,
        text,
        "0" * 64,
        len(text),
        status,
        (NOW - timedelta(hours=2)).isoformat(timespec="microseconds"),
    )


def seed_queue(db: Path) -> dict[str, str]:
    """Three agents and a queue in every state the screen counts."""
    register(db, "reporter")
    register(db, "coder")
    register(db, "idle")
    raw(db, "UPDATE agents SET status = 'disabled' WHERE id = 'idle'")
    tasks = {
        "old": queue(db, "reporter", "yesterday's", at=NOW - timedelta(days=2), max_attempts=1),
        "failed": queue(db, "reporter", HOSTILE, at=NOW - timedelta(hours=2), max_attempts=1),
        "done": queue(db, "reporter", "done", at=NOW - timedelta(hours=2)),
        "stuck": queue(db, "coder", "stuck", at=NOW - timedelta(hours=2)),
        "due": queue(db, "coder", "due", at=NOW - timedelta(minutes=5)),
        "later": queue(
            db,
            "coder",
            "later",
            at=NOW - timedelta(minutes=5),
            available_at=NOW + timedelta(hours=1),
        ),
    }
    run_task(db, tasks["old"], at=NOW - timedelta(days=2), state="failed", error_code="boom")
    run_task(
        db,
        tasks["failed"],
        at=NOW - timedelta(minutes=90),
        state="failed",
        error_code="provider_error",
        error_message=HOSTILE,
    )
    run_task(db, tasks["done"], at=NOW - timedelta(minutes=80), state="completed", result=HOSTILE)
    # Claimed more than a lease ago and never ended: a worker that died.
    run_task(db, tasks["stuck"], at=NOW - timedelta(minutes=70), state=None)
    return tasks


# ================================================================ an empty box
def test_with_no_database_both_commands_say_so_and_create_nothing(db):
    code, out, err = cli("status")
    assert code == 0, err
    assert "no task has run" in out and "no agents and no tasks" in out
    assert f"database     none at {db}" in out and "stop file    not set" in out
    assert "waiting      nothing\n" in out
    code, out, err = cli("inbox")
    assert code == 0 and "Nothing waits for you." in out
    document = json.loads(cli("status", "--json")[1])
    assert document["database"]["schema_version"] is None and document["queue"] is None
    assert json.loads(cli("inbox", "--json")[1])["count"] == 0
    # Not the file, and not the directory it would be in.
    assert not db.exists() and not db.parent.exists()


def test_what_is_not_built_yet_is_said_on_the_screen_and_in_the_document(db):
    out = cli("status")[1]
    assert "slice 7" in out and "last-seen mark (slice 5)" in out and "last backup" in out
    document = json.loads(cli("status", "--json")[1])
    assert set(document["not_built"]) == {"approvals", "worker_last_seen", "last_backup"}
    assert "slice 7" in cli("inbox")[1]
    assert set(json.loads(cli("inbox", "--json")[1])["not_built"]) == {"approvals"}


# ================================================================ the screen
def test_the_screen_counts_the_queue_and_names_the_last_run(db):
    seed_queue(db)
    code, out, err = cli("status")
    assert code == 0, err
    assert "VANTHOR status: user=local, workspace=alpha, 2026-12-09 14:00:00 UTC" in out
    # The run that started last is the stuck one, 70 minutes ago.
    assert (
        "worker       last task run started 2026-12-09 12:50:00 UTC (70 min ago) by box-1: "
        "still running" in out
    )
    assert (
        "queue        2 queued (1 due now, 1 waiting for their time), 1 running (1 past their "
        "lease: the next worker takes them back), 1 failed today" in out
    )
    assert "waiting      2 failed tasks   (`vanthor inbox` lists them)" in out
    assert "agents       coder ok   idle disabled   reporter ok" in out
    assert f"schema version {LATEST_VERSION}, oldest stored run 2026-12-07" in out

    document = json.loads(cli("status", "--json")[1])
    assert document["queue"] == {
        "tasks": {"queued": 2, "running": 1, "completed": 1, "failed": 2},
        "due": 1,
        "lease_expired": 1,
        "failed_today": 1,
    }
    assert document["worker"]["last_run"]["worker"] == "box-1"
    assert document["worker"]["last_run"]["outcome"] == "running"
    assert document["waiting"]["counts"] == {"task.failed": 2}
    assert document["agents"][1] == {"id": "idle", "state": "disabled"}
    assert document["database"]["size_bytes"] == db.stat().st_size


def test_nothing_a_model_or_a_provider_wrote_is_on_the_screen_or_in_the_inbox(db):
    """An objective can be a model's (a delegated task), and an answer, an
    error's message and a proposal's text always are. None is printed, and
    no control character reaches the terminal."""
    seed_queue(db)
    propose(db, "prp_one")
    for command in ("status", "inbox"):
        code, out, err = cli(command)
        assert code == 0, err
        assert "pwned" not in out + err and "all is well" not in out + err
        assert "\x1b" not in out + err
    for command in ("status", "inbox"):
        assert "pwned" not in cli(command, "--json")[1]


def test_a_title_a_person_typed_is_cut_and_a_row_somebody_edited_is_not_trusted(db, tmp_path):
    _store, draft = approved_assignment(
        db, make_checkout(tmp_path / "checkout"), scope=SCOPE, approve=False
    )
    raw(db, "UPDATE forge_assignments SET title = ?", "t" + "x" * 59)
    code, out, err = cli("inbox")
    assert code == 0, err
    (shown,) = [row for row in out.splitlines() if draft.id in row and "requirement" in row]
    assert shown.endswith("...)  since 2026-11-26 12:07 UTC") and len(shown) < 160
    # A title is a person's text and may have been pasted from anywhere:
    # what a terminal would obey is made a space, and it stays one line.
    raw(db, "UPDATE forge_assignments SET title = ?", HOSTILE)
    code, out, err = cli("inbox")
    assert code == 0, err
    assert "\x1b" not in out and "\nworker" not in out
    assert f"{draft.id}  (sandbox: [2J [Hpwned worker all is well)" in out
    # A row no command would have stored is one that can't be read: it is
    # listed as that, without its title, and is never approved.
    raw(db, "UPDATE forge_assignments SET title = ?", "x" * 61)
    code, out, err = cli("inbox")
    assert code == 0, err
    assert f"Forge assignment that can't be read, and is never approved: {draft.id}" in out
    assert f"    answer:  vanthor forge assign cancel {draft.id}" in out
    assert "1 unreadable Forge assignment" in cli("status")[1]


def test_the_stop_file_is_named_when_it_is_set(db):
    db.parent.mkdir(parents=True)
    (db.parent / "STOP").write_text("stop")
    out = cli("status")[1]
    assert "stop file    SET: the stop file" in out
    assert json.loads(cli("status", "--json")[1])["stop_file"]["set"] is True
    assert (db.parent / "STOP").read_text() == "stop"


# ================================================================ spending
def test_spending_is_shown_against_the_budgets_by_model_and_by_route(db):
    budget(db, "day", "5.00")
    budget(db, "month", "40.00")
    budget(db, "run", "1.00")
    # One run that stayed on the first route, and one that moved on: its
    # first route never answered (an unmetered call).
    settle(db, "exe_1", line("hosta", "chat/fast", "0.30"))
    settle(db, "exe_2", line("hosta", "chat/fast", None, 1), line("hostb", "chat/slow", "0.08"))
    settle(db, "exe_3", line("mock", "", "0.02"))
    # Yesterday's run is in the month and not in today.
    settle(db, "exe_0", line("hosta", "chat/fast", "1.00"), at=NOW - timedelta(days=1))
    # A run that is still open holds its reservation.
    usage_at(db, NOW - timedelta(seconds=5)).reserve(
        SCOPE, execution_id="exe_open", currency="USD", max_cost=D("0.25"), timeout_seconds=600.0
    )
    status = read_status(db, SCOPE, now=NOW)
    assert status == SQLiteUsageStore(db, clock=lambda: NOW).status(SCOPE)

    code, out, err = cli("status")
    assert code == 0, err
    day, month = (period for period in status.periods if period.period != "run")
    assert f"spending     today {day.spent.normalize():f} of 5 USD   month " in out
    assert f"{month.spent.normalize():f} of 40 USD   held 0.25" in out
    assert "by model: hosta/m at least 0.3 USD (1 with unknown cost), hostb/m 0.08 USD" in out
    assert "by route: - 0.02 USD, chat/fast at least 0.3 USD" in out
    assert (
        "failover: chat: 1 of 2 run(s) today used more than one route; "
        "chat/fast 1 of 3 call(s) unmetered" in out
    )
    document = json.loads(cli("status", "--json")[1])["spending"]
    assert [each["period"] for each in document["budgets"]] == ["run", "day", "month"]
    assert document["chains"] == [
        {
            "chain": "chat",
            "runs": 2,
            "moved_on": 1,
            "routes": [
                {"route": "chat/fast", "runs": 2, "calls": 3, "unmetered": 1},
                {"route": "chat/slow", "runs": 1, "calls": 1, "unmetered": 0},
            ],
        }
    ]
    assert [row["route"] for row in document["by_route"]] == ["", "chat/fast", "chat/slow"]


def test_the_failover_count_is_of_runs_per_chain_and_of_this_workspace(db):
    settle(db, "exe_1", line("a", "chat/fast", "0.1"), line("b", "chat/slow", "0.1"))
    settle(db, "exe_2", line("a", "work/one", "0.1"), line("b", "chat/slow", "0.1"))
    chat, work = read_chain_use(db, SCOPE, since_day=TODAY)
    # exe_2 used one route of each chain: neither moved on.
    assert (chat.chain, chat.runs, chat.moved_on) == ("chat", 2, 1)
    assert (work.chain, work.runs, work.moved_on) == ("work", 1, 0)
    assert read_chain_use(db, OTHER, since_day=TODAY) == ()
    assert read_chain_use(db, SCOPE, since_day="2026-12-10") == ()
    assert read_chain_use(db.parent / "none.db", SCOPE, since_day=TODAY) == ()


def test_without_a_budget_the_screen_says_so_and_still_shows_what_was_recorded(db):
    settle(db, "exe_1", line("mock", "", "0.02"))
    out = cli("status")[1]
    assert "spending     no day or month budget (`vanthor budget set`)" in out
    assert "recorded today: 1 run(s), 0.02 USD" in out
    assert "by route" not in out and "failover" not in out


def test_an_agent_whose_own_budget_is_used_up_is_said_to_wait(db):
    register(db, "spender", budget_day=D("0.10"))
    register(db, "saver", budget_day=D("9"))
    store = usage_at(db, NOW - timedelta(minutes=5))
    store.for_agent(AgentAllowance(agent_id="spender", day=D("0.10"), month=None)).reserve(
        SCOPE, execution_id="exe_a", currency="USD", max_cost=None, timeout_seconds=600.0
    )
    out = cli("status")[1]
    assert "agents       saver ok   spender day budget used up (waits)" in out


# ================================================================ the inbox
def seed_inbox(db: Path, tmp_path: Path) -> dict[str, str]:
    tasks = seed_queue(db)
    _store, draft = approved_assignment(
        db, make_checkout(tmp_path / "checkout"), scope=SCOPE, approve=False
    )
    propose(db, "prp_one")
    propose(db, "prp_done", status="rejected")
    budget(db, "day", "5.00")
    # A reservation whose run is past its time limit, and a settled run of
    # unknown cost: the two things `budget show` says may be released.
    usage_at(db, NOW - timedelta(hours=5)).reserve(
        SCOPE, execution_id="exe_dead", currency="USD", max_cost=D("0.50"), timeout_seconds=60.0
    )
    settle(db, "exe_lost", line("hosta", "", None, 1))
    return {**tasks, "draft": draft.id}


def test_the_inbox_lists_each_thing_that_waits_with_its_own_commands(db, tmp_path):
    ids = seed_inbox(db, tmp_path)
    code, out, err = cli("inbox")
    assert code == 0, err
    assert "[INBOX] Database:" in err
    for expected in (
        f"Forge requirement to approve: {ids['draft']}  (sandbox: Add add())",
        f"    look:    vanthor forge assign show {ids['draft']}",
        f"    answer:  vanthor forge assign approve {ids['draft']}",
        "Knowledge proposal to accept or reject: prp_one  (agent math, task tsk_child, ",
        "    look:    vanthor knowledge proposals show prp_one",
        "    answer:  vanthor knowledge proposals accept prp_one",
        "    answer:  vanthor knowledge proposals reject prp_one",
        f"Failed task that can be retried: {ids['failed']}  (agent reporter, provider_error)",
        f"    answer:  vanthor agents retry {ids['failed']}",
        f"    look:    vanthor agents task {ids['old']}",
        "Reservation of a run past its time limit: exe_dead  (0.5 USD counted)",
        "    answer:  vanthor budget release exe_dead",
        "Run of unknown cost, counted by an estimate: exe_lost",
        "Nothing is decided here",
    ):
        assert expected in out, expected
    # What was decided, completed or only queued does not wait.
    for absent in ("prp_done", ids["done"], ids["due"], ids["stuck"]):
        assert absent not in out

    document = json.loads(cli("inbox", "--json")[1])
    kinds = [item["kind"] for item in document["items"]]
    assert kinds == [
        "forge.requirement",
        "proposal",
        "task.failed",
        "task.failed",
        "budget.release",
        "budget.release",
    ]
    assert document["count"] == 6 and document["failed_tasks_not_listed"] == 0
    status = json.loads(cli("status", "--json")[1])["waiting"]
    assert status["counts"] == {
        "forge.requirement": 1,
        "proposal": 1,
        "task.failed": 2,
        "budget.release": 2,
    }
    assert status["items"] == document["items"]
    assert (
        "waiting      1 Forge requirement   1 knowledge proposal   2 failed tasks   "
        "2 reservations to release   (`vanthor inbox` lists them)" in cli("status")[1]
    )


def test_every_command_the_inbox_names_is_one_the_parser_knows(db, tmp_path):
    seed_inbox(db, tmp_path)
    parser = build_parser()
    commands = [
        command
        for item in json.loads(cli("inbox", "--json")[1])["items"]
        for command in (item["show"], *item["answers"])
    ]
    assert len(commands) >= 12
    for command in commands:
        assert command.startswith("vanthor ")
        parser.parse_args(command.split()[1:])
    # And for the gates of Forge that this test's database is not in.
    assert [state for state, *_rest in _WAITING] == [
        "draft",
        "plan_ready",
        "ready",
        "checks_failed",
        "failed",
    ]
    for _state, _kind, _what, show, answers in _WAITING:
        for command in (show, *answers):
            parser.parse_args(command.format(id="asg_1").split()[1:])


def test_the_inbox_cuts_the_failed_tasks_at_its_limit_and_says_how_many_more(db, tmp_path):
    ids = seed_inbox(db, tmp_path)
    code, out, err = cli("inbox", "--limit", "1")
    assert code == 0, err
    # Newest first: today's is listed, yesterday's is counted.
    assert ids["failed"] in out and ids["old"] not in out
    assert "And 1 more failed task(s): `vanthor agents tasks --status failed`" in out
    document = json.loads(cli("inbox", "--limit", "1", "--json")[1])
    assert document["count"] == 6 and document["failed_tasks_not_listed"] == 1
    for bad in ("0", "1001"):
        code, out, err = cli("inbox", "--limit", bad)
        assert code == 2 and "--limit must be between 1 and 1000" in err


def test_a_proposal_that_can_not_be_read_is_counted_and_not_hidden(db):
    register(db, "math")
    propose(db, "prp_one")
    raw(db, "UPDATE knowledge_proposals SET content_hash = 'not a hash'")
    code, out, err = cli("inbox")
    assert code == 0, err
    assert "Stored proposals that can't be read: 1 row(s)" in out
    assert "vanthor knowledge proposals list" in out


# ================================================================ workspaces
def test_one_workspace_is_shown_unless_all_of_this_user_are_asked_for(db):
    register(db, "reporter")
    register(db, "elsewhere", scope=OTHER)
    register(db, "theirs", scope=STRANGER)
    budget(db, "day", "1", scope=Scope(user_id="local", workspace_id="budget-only"))
    assert read_workspaces(db, "local") == ("alpha", "beta", "budget-only")
    assert read_workspaces(db, "someone") == ("gamma",)
    assert read_workspaces(db.parent / "none.db", "local") == ()

    out = cli("status")[1]
    assert "reporter ok" in out and "elsewhere" not in out and "theirs" not in out
    code, out, err = cli("status", "--all-workspaces")
    assert code == 0, err
    assert [row for row in out.splitlines() if row.startswith("VANTHOR status")] == [
        f"VANTHOR status: user=local, workspace={name}, 2026-12-09 14:00:00 UTC"
        for name in ("alpha", "beta", "budget-only")
    ]
    assert "elsewhere ok" in out and "theirs" not in out and "gamma" not in out
    document = json.loads(cli("status", "--all-workspaces", "--json")[1])
    assert [each["workspace_id"] for each in document["workspaces"]] == [
        "alpha",
        "beta",
        "budget-only",
    ]


def test_all_workspaces_shows_the_one_it_was_started_in_also_when_it_is_empty(db):
    register(db, "elsewhere", scope=OTHER)
    out = cli("status", "--all-workspaces")[1]
    assert "workspace=alpha" in out and "workspace=beta" in out


# ================================================================ watching
class _Screen(io.StringIO):
    def __init__(self, terminal: bool) -> None:
        super().__init__()
        self._terminal = terminal

    def isatty(self) -> bool:
        return self._terminal


def watch(monkeypatch: pytest.MonkeyPatch, *, terminal: bool, draws: int) -> tuple[int, str, list]:
    slept: list[float] = []

    def sleep(seconds: float) -> None:
        slept.append(seconds)
        if len(slept) == draws:
            raise KeyboardInterrupt

    monkeypatch.setattr("vanthor.cli.status.time.sleep", sleep)
    out, err = _Screen(terminal), io.StringIO()
    code = status_cli.run(
        build_parser().parse_args(["status", "--watch", "7"]),
        Settings.from_env(),
        out,
        err,
        sources=(),
        stopped=lambda: None,
        sleep=sleep,
    )
    assert err.getvalue() == ""
    return code, out.getvalue(), slept


def test_watch_draws_again_until_ctrl_c_and_ends_without_an_error(db, monkeypatch):
    code, out, slept = watch(monkeypatch, terminal=True, draws=3)
    assert code == 0 and slept == [7, 7, 7]
    assert out.count("VANTHOR status:") == 3
    # A terminal is cleared before each draw, with the two sequences a
    # redraw needs and nothing else.
    assert out.count("\x1b") == 6 and out.count("\x1b[H\x1b[2J") == 3
    assert "every 7 s, drawn again at 14:00:07 UTC. Ctrl-C ends." in out


def test_watch_writes_no_escape_sequence_into_a_file_or_a_pipe(db, monkeypatch):
    code, out, _slept = watch(monkeypatch, terminal=False, draws=2)
    assert code == 0 and out.count("VANTHOR status:") == 2 and "\x1b" not in out


def test_watch_has_bounds_and_does_not_go_with_json(db):
    for bad in ("0", "3601"):
        code, out, err = cli("status", "--watch", bad)
        assert code == 2 and "--watch must be between 1 and 3600" in err and out == ""
    code, out, err = cli("status", "--watch", "5", "--json")
    assert code == 2 and "does not go with --json" in err and out == ""


# ================================================================ only looking
def files(directory: Path) -> dict[str, bytes]:
    return {path.name: path.read_bytes() for path in sorted(directory.iterdir())}


LOOKS = (
    ("status",),
    ("status", "--json"),
    ("status", "--all-workspaces"),
    ("inbox",),
    ("inbox", "--json"),
)


def test_the_commands_leave_a_current_database_byte_for_byte_as_it_was(db, tmp_path):
    seed_inbox(db, tmp_path)
    settle(db, "exe_r", line("a", "chat/fast", "0.1"), line("b", "chat/slow", "0.1"))
    before = files(db.parent)
    for argv in LOOKS:
        code, _out, err = cli(*argv)
        assert code == 0, err
    assert files(db.parent) == before


def at_version(monkeypatch: pytest.MonkeyPatch, db: Path, version: int) -> None:
    """A database as VANTHOR left it at schema ``version``, and no further."""
    with monkeypatch.context() as older:
        older.setattr("vanthor.memory.sqlite.MIGRATIONS", MIGRATIONS[:version])
        older.setattr("vanthor.memory.sqlite.LATEST_VERSION", version)
        SQLiteUsageStore(db, clock=lambda: NOW)
    assert raw(db, "PRAGMA user_version") == [(version,)]


@pytest.mark.parametrize("version", [1, 5, 6, 7, 8, 10, 11, 12, 13, 14, 15, 17, 18, 19, 20])
def test_an_older_database_is_read_as_it_is_and_not_upgraded(db, monkeypatch, version):
    """Every statement of both commands, run against the schema of an
    older version: none names a column that version lacks, nothing is
    migrated, and not a byte of the file changes."""
    at_version(monkeypatch, db, version)
    before = files(db.parent)
    for argv in LOOKS:
        code, _out, err = cli(*argv)
        assert code == 0, (argv, err)
    assert files(db.parent) == before
    assert read_schema_version(db) == version
    document = json.loads(cli("status", "--json")[1])
    assert document["database"]["schema_version"] == version
    assert document["database"]["latest_schema_version"] == LATEST_VERSION
    assert (
        f"schema version {version} and this VANTHOR writes {LATEST_VERSION}"
        in (document["notes"][0])
    )
    assert "it was read as it is" in cli("status")[1]


def test_a_version_20_database_with_things_in_it_is_read_and_left_alone(db, tmp_path, monkeypatch):
    """The same with rows: a queue, a failed task, a budget, a dead
    reservation, a draft and a proposal, in a file from before migration 21."""
    with monkeypatch.context() as older:
        older.setattr("vanthor.memory.sqlite.MIGRATIONS", MIGRATIONS[:20])
        older.setattr("vanthor.memory.sqlite.LATEST_VERSION", 20)
        ids = seed_queue(db)
        _store, draft = approved_assignment(
            db, make_checkout(tmp_path / "checkout"), scope=SCOPE, approve=False
        )
        propose(db, "prp_one")
        budget(db, "day", "5.00")
        usage_at(db, NOW - timedelta(hours=5)).reserve(
            SCOPE, execution_id="exe_dead", currency="USD", max_cost=D("0.50"), timeout_seconds=60.0
        )
    assert raw(db, "PRAGMA user_version") == [(20,)]
    before = files(db.parent)

    code, out, err = cli("status")
    assert code == 0, err
    assert "2 queued (1 due now, 1 waiting for their time), 1 running" in out
    assert "1 Forge requirement   1 knowledge proposal   2 failed tasks   1 reservation" in out
    assert "today 0 of 5 USD   held 0.5" in out and "failover" not in out
    code, out, err = cli("inbox")
    assert code == 0, err
    for expected in (draft.id, "prp_one", ids["failed"], "exe_dead"):
        assert expected in out
    for argv in LOOKS:
        assert cli(*argv)[0] == 0

    assert files(db.parent) == before
    assert raw(db, "PRAGMA user_version") == [(20,)]
    assert "route" not in [column[1] for column in raw(db, "PRAGMA table_info('usage_models')")]


def test_a_database_of_a_newer_vanthor_is_refused_and_left_alone(db):
    register(db, "reporter")
    raw(db, f"PRAGMA user_version = {LATEST_VERSION + 1}")
    before = files(db.parent)
    for argv in LOOKS:
        code, _out, err = cli(*argv)
        assert code == 1 and "upgrade VANTHOR to use it" in err, argv
    assert files(db.parent) == before
