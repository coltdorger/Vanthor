"""``vanthor status`` and ``vanthor inbox``: the operator view (ADR-0024,
section 7, and section 18 for what was built)."""

from __future__ import annotations

import io
import json
import os
import sqlite3
from datetime import UTC, datetime, timedelta
from decimal import Decimal
from pathlib import Path

import pytest

from tests.forge_helpers import approved_assignment, make_checkout
from tests.sqlite_crash import journal_of, leave_hot_journal, leave_unfinished_wal
from vanthor.cli import status as status_cli
from vanthor.cli.forge import _WAITING
from vanthor.cli.main import build_parser, main
from vanthor.config.settings import Settings
from vanthor.core.errors import StorageError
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


def test_nothing_a_model_or_a_provider_wrote_is_on_the_screen_or_in_the_inbox(db, tmp_path):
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
    # The JSON documents: not in any value, whatever the key, and no key
    # that a model's text would be under. json.dumps would write an escape
    # character as \\u001b, which is safe on a terminal and still the text.
    _store, draft = approved_assignment(
        db, make_checkout(tmp_path / "checkout"), scope=SCOPE, approve=False
    )
    raw(db, "UPDATE forge_assignments SET requirement = ?", HOSTILE)
    for argv in (
        ("status", "--json"),
        ("status", "--all-workspaces", "--json"),
        ("inbox", "--json"),
    ):
        code, printed, err = cli(*argv)
        assert code == 0, err
        assert "\x1b" not in printed and "\\u001b" not in printed and "pwned" not in printed
        keys, values = _walked(json.loads(printed))
        assert len(values) > 20, argv
        for value in values:
            assert "pwned" not in value and "all is well" not in value, value
            assert "\x1b" not in value and "\n" not in value, value
        assert not keys & {
            "objective",
            "result",
            "answer",
            "error_message",
            "message",
            "text",
            "requirement",
            "plan",
            "title",
            "reason",
        }, argv
    # The things the text belongs to are there: it was left out, not missed.
    items = json.loads(cli("inbox", "--json")[1])["items"]
    assert {"task.failed", "proposal", "forge.requirement"} <= {item["kind"] for item in items}
    assert draft.id in [item["id"] for item in items]


def _walked(document: object) -> tuple[set[str], list[str]]:
    """Every key and every string of a JSON document, at any depth."""
    keys: set[str] = set()
    values: list[str] = []
    if isinstance(document, dict):
        for key, value in document.items():
            keys.add(key)
            below = _walked(value)
            keys |= below[0]
            values += below[1]
    elif isinstance(document, list):
        for value in document:
            below = _walked(value)
            keys |= below[0]
            values += below[1]
    elif isinstance(document, str):
        values.append(document)
    return keys, values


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


def test_no_command_is_put_together_from_a_stored_id_that_is_not_a_name(db, tmp_path):
    """The ID of a row that can't be read is whatever the row holds, and a
    line that says "answer:" is one a person copies into a shell
    (decision 71)."""
    _store, _draft = approved_assignment(
        db, make_checkout(tmp_path / "checkout"), scope=SCOPE, approve=False
    )
    # Not an assignment's ID, and still a name: the command is offered.
    raw(db, "UPDATE forge_assignments SET id = 'fa_renamed'")
    out = cli("inbox")[1]
    assert "can't be read, and is never approved: fa_renamed" in out
    assert "    answer:  vanthor forge assign cancel fa_renamed" in out
    for hostile in ("fa_1; rm -rf ~", "$(reboot)", "fa_1\nanswer: vanthor stop --clear", ""):
        raw(db, "UPDATE forge_assignments SET id = ?", hostile)
        code, out, err = cli("inbox")
        assert code == 0, err
        assert "can't be read, and is never approved: (its stored ID is not a name" in out
        assert "answer:" not in out and "cancel" not in out
        assert "rm -rf" not in out and "reboot" not in out and "--clear" not in out
        (item,) = json.loads(cli("inbox", "--json")[1])["items"]
        assert item["kind"] == "forge.invalid" and item["answers"] == []
        assert item["id"] == "(its stored ID is not a name a command takes)"
        assert item["show"] == "vanthor forge assign list"
        assert "1 unreadable Forge assignment" in cli("status")[1]


def test_a_stop_is_said_when_it_is_set_and_where_the_file_is_is_not(db):
    """The view is handed the stop command's question and uses only whether
    there is an answer: the answer's words name the file's path, and the
    view never names that (AGENTS.md, decision 70)."""
    db.parent.mkdir(parents=True)
    (db.parent / "STOP").write_text("stop")
    code, out, err = cli("status")
    assert code == 0, err
    assert "stop file    SET: no run starts" in out
    assert "`vanthor stop --status` says why" in out and "`vanthor stop --clear`" in out
    printed = cli("status", "--json")[1]
    assert json.loads(printed)["stop_file"] == {"set": True}
    for text in (out, err, printed):
        assert "STOP" not in text.replace("SET", "") and str(db.parent / "STOP") not in text
    assert (db.parent / "STOP").read_text() == "stop"
    # The command that owns the file is the one that says where it is.
    assert str(db.parent / "STOP") in cli("stop", "--status")[1]


def test_a_stop_that_can_not_be_checked_is_a_stop_on_the_screen_too(db):
    code = status_cli.run(
        build_parser().parse_args(["status"]),
        Settings.from_env(),
        out := io.StringIO(),
        io.StringIO(),
        sources=(),
        stopped=lambda: "the stop file /secret/place/STOP can't be checked, which counts as a stop",
    )
    assert code == 0 and "stop file    SET: no run starts" in out.getvalue()
    assert "/secret/place" not in out.getvalue()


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
        "routes used: chat: 1 of 2 run(s) recorded today used more than one route; "
        "chat/fast 1 of 3 call(s) unmetered" in out
    )
    # Not "failover": the count is of runs with lines of two routes, which
    # misses some runs that moved on (decision 67).
    assert "failover" not in out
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


def test_what_is_held_is_said_per_budget_when_the_budgets_are_in_two_currencies(db):
    """One "held" after "month ... EUR" would be read as EUR when the
    reservation was counted in the day budget's USD (decision 68)."""
    budget(db, "day", "5.00")
    # Reserved while the budgets agreed: with two currencies nothing is admitted.
    usage_at(db, NOW - timedelta(seconds=5)).reserve(
        SCOPE, execution_id="exe_open", currency="USD", max_cost=D("0.25"), timeout_seconds=600.0
    )
    usage_at(db, NOW).set_budget(
        SCOPE,
        "month",
        D("40.00"),
        "EUR",
        expected=None,
        audit=AuditEntry(type=BUDGET_CHANGED, actor="os:test"),
    )
    status = read_status(db, SCOPE, now=NOW)
    day, month = (period for period in status.periods if period.period != "run")
    assert (day.currency, month.currency) == ("USD", "EUR")
    code, out, err = cli("status")
    assert code == 0, err
    (spending,) = [row for row in out.splitlines() if row.startswith("spending")]
    assert spending == (
        f"spending     today 0 of 5 USD (held {day.reserved.normalize():f} USD)   "
        f"month 0 of 40 EUR (held {month.reserved.normalize():f} EUR)"
    )
    assert (day.reserved, month.reserved) == (D("0.25"), D("0"))
    assert "today 0 of 5 USD (held 0.25 USD)   month 0 of 40 EUR (held 0 EUR)" in out
    assert "runs were counted in another currency: nothing is admitted" in out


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
    assert "by route" not in out and "routes used" not in out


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
def test_a_list_that_was_cut_at_its_limit_says_so(db, tmp_path, monkeypatch):
    """The view is handed at most a thousand proposals and a thousand
    assignments of each status. A count that stops there would read as the
    whole number, so one more line says that it is not (decision 66)."""
    register(db, "reporter")
    propose(db, "prp_one")
    propose(db, "prp_two")
    _store, draft = approved_assignment(
        db, make_checkout(tmp_path / "checkout"), scope=SCOPE, approve=False
    )
    out = cli("inbox")[1]
    assert "may wait than" not in out and "cut at" not in cli("status")[1]

    monkeypatch.setattr("vanthor.cli.proposals.WAITING_LIMIT", 2)
    monkeypatch.setattr("vanthor.cli.forge.WAITING_LIMIT", 1)
    code, out, err = cli("inbox")
    assert code == 0, err
    assert "More proposals may wait than the 2 listed, in status: pending" in out
    assert "    look:    vanthor knowledge proposals list --status pending --limit 2" in out
    assert "More assignments may wait than the 1 listed, in status: draft" in out
    assert "    look:    vanthor forge assign list --status draft --limit 1" in out
    assert draft.id in out and "prp_one" in out and "prp_two" in out
    status = cli("status")[1]
    assert "2 knowledge proposals   1 proposal list cut at its limit" in status
    assert "1 Forge requirement   1 Forge list cut at its limit" in status
    items = json.loads(cli("inbox", "--json")[1])["items"]
    cut = [item for item in items if item["kind"] in {"proposal.more", "forge.more"}]
    assert [item["id"] for item in cut] == ["draft", "pending"]
    for item in cut:
        # A look, parsed by the real parser, and nothing that decides.
        build_parser().parse_args(item["show"].split()[1:])
        assert item["answers"] == []
    # One below the limit is the whole list, and is not said to be cut.
    monkeypatch.setattr("vanthor.cli.proposals.WAITING_LIMIT", 3)
    monkeypatch.setattr("vanthor.cli.forge.WAITING_LIMIT", 2)
    assert "may wait than" not in cli("inbox")[1]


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


def test_a_stored_workspace_name_that_is_no_name_is_counted_and_passed_over(db):
    """One row with a workspace name VANTHOR would not accept must not take
    the screen away from every other workspace (decision 65)."""
    register(db, "reporter")
    register(db, "elsewhere", scope=OTHER)
    budget(db, "day", "1", scope=Scope(user_id="local", workspace_id="third"))
    raw(db, "UPDATE agents SET workspace_id = ? WHERE workspace_id = 'beta'", "not a name!")
    raw(db, "UPDATE workspace_budgets SET workspace_id = ?", HOSTILE)
    assert len(read_workspaces(db, "local")) == 3
    code, out, err = cli("status", "--all-workspaces")
    assert code == 0, err
    assert [row for row in out.splitlines() if row.startswith("VANTHOR status")] == [
        "VANTHOR status: user=local, workspace=alpha, 2026-12-09 14:00:00 UTC"
    ]
    assert "reporter ok" in out
    assert out.rstrip().endswith(
        "note         2 stored workspace name(s) are not names VANTHOR accepts and are not "
        "shown: no command can be run in such a workspace"
    )
    assert "not a name!" not in out and "pwned" not in out and "\x1b" not in out
    code, printed, err = cli("status", "--all-workspaces", "--json")
    assert code == 0, err
    document = json.loads(printed)
    assert document["unreadable_workspaces"] == 2 and "pwned" not in printed
    assert [each["workspace_id"] for each in document["workspaces"]] == ["alpha"]
    # Without the flag the stored names are not read at all.
    assert cli("status")[0] == 0 and "unreadable_workspaces" not in cli("status", "--json")[1]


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


def watched(
    source: status_cli.Source, *, draws: int, out: io.StringIO | None = None
) -> tuple[int, str, str]:
    """``status --watch 7`` with ``source`` as its one gate, ended by
    Ctrl-C in the sleep after draw number ``draws``."""
    slept: list[float] = []

    def sleep(seconds: float) -> None:
        slept.append(seconds)
        if len(slept) == draws:
            raise KeyboardInterrupt

    out, err = out or _Screen(True), io.StringIO()
    code = status_cli.run(
        build_parser().parse_args(["status", "--watch", "7"]),
        Settings.from_env(),
        out,
        err,
        sources=(source,),
        stopped=lambda: None,
        sleep=sleep,
    )
    return code, ("" if out.closed else out.getvalue()), err.getvalue()


LOCKED = "the agent database at /data/vanthor.db failed: database is \x1b[2Jlocked"


def test_watch_says_an_error_of_one_draw_on_the_screen_and_draws_again(db):
    """A watch runs beside a worker. "database is locked" for one tick is
    that worker writing: said where the person looks, then tried again
    (decision 69)."""
    calls: list[int] = []

    def flaky(_path: Path, _scope: Scope) -> tuple[status_cli.Waiting, ...]:
        calls.append(1)
        if len(calls) in (2, 3):
            raise StorageError(LOCKED)
        return ()

    code, out, err = watched(flaky, draws=4)
    assert code == 0 and err == "" and len(calls) == 4
    first, second, third, fourth = out.split("\x1b[H\x1b[2J")[1:]
    for good in (first, fourth):
        assert good.startswith("VANTHOR status: user=local") and "error:" not in good
    for bad in (second, third):
        assert bad.startswith("VANTHOR status: not drawn at 2026-12-09 14:00:00 UTC\n")
        # The error's own text, made safe for the terminal it is drawn on.
        assert "error: the agent database at /data/vanthor.db failed: database is" in bad
        assert "locked" in bad and "\x1b" not in bad
        assert "It is tried again at the next draw." in bad
        assert "drawn again at 14:00:07 UTC. Ctrl-C ends." in bad
        assert "worker" not in bad and "queue" not in bad


def test_watch_ends_with_an_error_when_the_first_draw_can_not_be_made(db):
    """Nothing was ever on the screen: most likely nothing ever will be (a
    newer database, a file that is no database). As without ``--watch``."""

    def broken(_path: Path, _scope: Scope) -> tuple[status_cli.Waiting, ...]:
        raise StorageError(LOCKED)

    code, out, err = watched(broken, draws=3)
    assert code == 1 and out == ""
    assert err.startswith("error: the agent database") and "\x1b" not in err


class _Pipe(_Screen):
    """A pipe whose reader goes away after ``writes`` writes."""

    def __init__(self, writes: int) -> None:
        super().__init__(False)
        self._left = writes

    def write(self, text: str) -> int:
        self._left -= 1
        if self._left < 0:
            raise BrokenPipeError(32, "Broken pipe")
        return super().write(text)


def test_watch_ends_quietly_when_what_read_its_screens_went_away(db):
    for writes in (0, 1, 5, 40):
        out = _Pipe(writes)
        code, _out, err = watched(lambda _path, _scope: (), draws=50, out=out)
        assert code == 0 and err == "", writes
        # Closed, so that nothing tries to write what is left when the
        # interpreter exits.
        assert out.closed, writes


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


def test_every_schema_version_there_has_been_is_in_the_list_below():
    assert [migration.version for migration in MIGRATIONS] == EVERY_VERSION
    assert EVERY_VERSION[-1] == LATEST_VERSION


EVERY_VERSION = list(range(1, 26))


@pytest.mark.parametrize("version", EVERY_VERSION)
def test_a_database_of_any_version_is_read_as_it_is_and_not_upgraded(db, monkeypatch, version):
    """Every statement of both commands, run against the schema of every
    version there has been: none names a column that version lacks, nothing
    is migrated, and not a byte of the file changes."""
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
    if version == LATEST_VERSION:
        assert document["notes"] == [] and "it was read as it is" not in cli("status")[1]
        return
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
        older.setattr("vanthor.memory.sqlite_agents.LATEST_VERSION", 20)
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
    assert "today 0 of 5 USD   held 0.5" in out and "routes used" not in out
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


def test_a_newer_database_is_refused_whatever_tables_it_has(db):
    """The refusal is the view's own, asked once: it must not depend on the
    file having agents' tables for the agents' reader to refuse (decision
    64). Here: no table at all, and then only the ledger's."""
    db.parent.mkdir(parents=True)
    raw(db, f"PRAGMA user_version = {LATEST_VERSION + 1}")
    before = files(db.parent)
    for argv in LOOKS:
        code, out, err = cli(*argv)
        assert code == 1 and out == "", argv
        assert f"has schema version {LATEST_VERSION + 1}" in err and "upgrade VANTHOR" in err
    assert files(db.parent) == before

    db.unlink()
    budget(db, "day", "5.00")
    raw(db, "DROP TABLE agent_tasks")
    raw(db, f"PRAGMA user_version = {LATEST_VERSION + 7}")
    before = files(db.parent)
    for argv in LOOKS:
        code, out, err = cli(*argv)
        assert code == 1 and out == "" and "upgrade VANTHOR to use it" in err, argv
    assert files(db.parent) == before


# ================================================================ a writer that stopped
def test_a_look_does_not_roll_back_what_a_writer_that_stopped_left_and_says_so(db, tmp_path):
    """A read-write connection plays a hot journal back into the file, also
    with ``PRAGMA query_only`` set: that was a look that changed the
    database. Opened for reading only, SQLite refuses, the look says what
    happened and which command repairs it, and not a byte changes
    (decision 63)."""
    seed_inbox(db, tmp_path)
    leave_hot_journal(db)
    before = files(db.parent)
    assert set(before) == {db.name, journal_of(db).name}
    for argv in (*LOOKS, ("usage",), ("agents", "list"), ("forge", "assign", "list")):
        code, out, err = cli(*argv)
        assert code == 1, (argv, out)
        assert "a writer stopped mid-write" in err, (argv, err)
        assert "The next writing command recovers it: `vanthor agents run-due` does" in err
        assert "Traceback" not in err and "readonly" not in err
        assert files(db.parent) == before, argv

    # The journal was hot: the command the message names plays it back.
    code, _out, err = cli("agents", "run-due", "--quiet")
    assert "a writer stopped mid-write" not in err
    assert not journal_of(db).exists() and db.read_bytes() != before[db.name]
    repaired = files(db.parent)
    for argv in LOOKS:
        code, _out, err = cli(*argv)
        assert code == 0, (argv, err)
    assert files(db.parent) == repaired


def test_the_worker_repairs_a_file_a_writer_left_also_when_it_has_no_agent(db):
    """The worker is the command that runs with nobody there. If its first
    look failed on a hot journal, a box that lost power would stay stopped
    until a person came by."""
    usage_at(db, NOW)
    leave_hot_journal(db)
    assert cli("status")[0] == 1
    code, out, err = cli("agents", "run-due")
    assert code == 0, err
    assert "Nothing is due" in out and not journal_of(db).exists()
    assert cli("status")[0] == 0
    # With --agent the name is looked up before anything else: repaired first.
    register(db, "reporter")
    leave_hot_journal(db)
    code, out, err = cli("agents", "run-due", "--agent", "reporter")
    assert code == 0, err
    assert not journal_of(db).exists()


def test_a_look_does_not_checkpoint_a_write_ahead_log(db, tmp_path, monkeypatch):
    """VANTHOR never turns the write-ahead log on, and a file somebody
    switched to it is still only looked at. A read-write connection that
    closes last copies the log into the main file and deletes it. Opened for
    reading only, the main file and the log stay byte for byte, and what is
    only in the log is still read."""
    register(db, "reporter")
    crashed = leave_unfinished_wal(
        db, tmp_path / "crashed", "UPDATE agents SET id = 'renamed' WHERE id = 'reporter'"
    )
    monkeypatch.setenv("VANTHOR_DB_PATH", str(crashed))
    before = files(crashed.parent)
    assert set(before) == {"vanthor.db", "vanthor.db-shm", "vanthor.db-wal"}
    for argv in (*LOOKS, ("usage",), ("agents", "list")):
        code, _out, err = cli(*argv)
        assert code == 0, (argv, err)
        after = files(crashed.parent)
        # The main file and the log. The third file, -shm, is the index
        # that connections share to find their way in the log: it holds
        # no data, SQLite rebuilds it from the log, and a reader marks its
        # place in it. It is not compared, and decision 63 says so.
        assert set(after) == set(before), argv
        assert after["vanthor.db"] == before["vanthor.db"], argv
        assert after["vanthor.db-wal"] == before["vanthor.db-wal"], argv
    assert "renamed ok" in cli("status")[1] and "reporter" not in cli("status")[1]


def test_a_file_that_goes_away_between_the_check_and_the_open_is_not_created(db, monkeypatch):
    """Every reader asks ``is_file`` and then opens. A read-write open in
    between created an empty database where the file had been."""
    register(db, "reporter")
    gone = db.with_name("gone.db")
    db.rename(gone)
    monkeypatch.setattr(Path, "is_file", lambda self: True)
    for argv in LOOKS:
        code, out, err = cli(*argv)
        assert code == 1 and out == "", argv
        assert "unable to open database file" in err, err
    monkeypatch.undo()
    assert sorted(path.name for path in gone.parent.iterdir()) == ["gone.db"]


def test_both_commands_read_a_database_whose_path_a_uri_would_misread(tmp_path, monkeypatch):
    """A read-only open goes through a URI, where ``?`` begins the options,
    ``#`` ends the path and ``%41`` is an A. The path is encoded, so the
    file that is opened is the one that was named. Windows forbids ``?`` in
    a file name, so there the test keeps every other character a URI reads."""
    question = "" if os.name == "nt" else "?"
    directory = tmp_path / f"what{question} #3 100%41 mode=rw &ré"
    path = directory / f"van thor{question}mode=rwc#.db"
    monkeypatch.setenv("VANTHOR_DB_PATH", str(path))
    monkeypatch.setenv("VANTHOR_USER_ID", SCOPE.user_id)
    monkeypatch.setenv("VANTHOR_WORKSPACE_ID", SCOPE.workspace_id)
    monkeypatch.setattr("vanthor.cli.budget.now", lambda: NOW)
    register(path, "reporter")
    before = files(directory)
    for argv in LOOKS:
        code, _out, err = cli(*argv)
        assert code == 0, (argv, err)
    assert "agents       reporter ok" in cli("status")[1]
    assert files(directory) == before
    assert sorted(each.name for each in tmp_path.iterdir()) == [directory.name]
