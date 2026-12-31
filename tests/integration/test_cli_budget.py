"""``vanthor budget``, ``vanthor usage`` and what a budget does to ``vanthor run`` (ADR-0018)."""

from __future__ import annotations

import io
import json
import os
import re
from datetime import UTC, datetime, timedelta
from pathlib import Path

import pytest

from tests.plugin_helpers import Tty
from vanthor.cli.main import EXIT_EXECUTION_FAILED, EXIT_OK, EXIT_USAGE, main
from vanthor.memory import Scope
from vanthor.memory.sqlite_usage import SQLiteUsageStore

RUN = ("run", "Calculate 6 times 7")
# What the arithmetic mock's two calls use for that objective. With a price
# of one unit per token, it is also what the run costs.
RUN_TOKENS = 203


def cli(*argv: str, stdin: io.StringIO | None = None):
    out, err = io.StringIO(), io.StringIO()
    code = main(list(argv), stdout=out, stderr=err, stdin=stdin or io.StringIO())
    return code, out.getvalue(), err.getvalue()


def tty(*argv: str, answer: str):
    """The command on a terminal, with ``answer`` typed at its question."""
    out, err = io.StringIO(), Tty()
    code = main(list(argv), stdout=out, stderr=err, stdin=Tty(answer))
    return code, out.getvalue(), err.getvalue()


def prices(tmp_path: Path, per_million: str = "1000000", *, model: str = "mock-arithmetic-1"):
    tmp_path.mkdir(parents=True, exist_ok=True)
    entry = {
        "provider": "mock",
        "model": model,
        "input_per_million": per_million,
        "output_per_million": per_million,
    }
    path = tmp_path / "prices.json"
    path.write_text(json.dumps({"currency": "USD", "prices": [entry]}), encoding="utf-8")
    return str(path)


@pytest.fixture(autouse=True)
def db(monkeypatch, tmp_path: Path) -> Path:
    for key in list(os.environ):
        if key.startswith("VANTHOR_") or key == "ANTHROPIC_API_KEY":
            monkeypatch.delenv(key)
    path = tmp_path / "data" / "vanthor.db"
    monkeypatch.setenv("VANTHOR_DB_PATH", str(path))
    monkeypatch.setenv("VANTHOR_PRICE_TABLE", prices(tmp_path))
    return path


def set_budget(period: str, amount: str) -> None:
    code, _out, err = cli("budget", "set", period, amount, "--yes")
    assert code == EXIT_OK, err


def audit() -> list[dict]:
    code, out, _ = cli("audit", "list", "--json")
    assert code == EXIT_OK
    return json.loads(out)["records"]


def shown() -> dict:
    code, out, _ = cli("budget", "show", "--json")
    assert code == EXIT_OK
    return json.loads(out)


def summary(*extra: str) -> tuple[int, dict]:
    code, out, _ = cli(*RUN, "--json", *extra)
    return code, json.loads(out)


# ---------------------------------------------------------------- looking
def test_looking_at_budgets_and_usage_creates_no_database(db):
    code, out, _ = cli("budget", "show")
    assert code == EXIT_OK
    assert "Budgets for user=local, workspace=personal (days and months are UTC):" in out
    assert "(none: only each run's own limits apply)" in out
    assert shown()["budgets"] == [] and shown()["time_zone"] == "UTC"

    code, out, err = cli("usage")
    assert code == EXIT_OK and "No recorded runs." in out and "VANTHOR_RECORD_USAGE" in out
    assert "[USAGE] user=local, workspace=personal" in err
    assert json.loads(cli("usage", "--json")[1])["rows"] == []
    assert not db.exists()


def test_a_plain_run_still_writes_nothing(db):
    code, _, err = cli(*RUN)
    assert code == EXIT_OK and "[BUDGET]" not in err
    assert not db.exists()


# ---------------------------------------------------------------- setting
def test_a_new_budget_needs_a_person_and_is_audited(db):
    code, out, err = cli("budget", "set", "day", "5")
    assert code == EXIT_EXECUTION_FAILED and out == ""
    assert "Nothing was changed (there is no terminal to ask on: use --yes to confirm)." in err
    assert not db.exists()

    code, out, err = tty("budget", "set", "day", "5", answer="n\n")
    assert code == EXIT_EXECUTION_FAILED and "Nothing was changed (not confirmed)." in err
    assert not db.exists()

    code, out, _ = tty("budget", "set", "day", "5", answer="y\n")
    assert code == EXIT_OK
    assert "day budget for user=local, workspace=personal: none -> 5 USD." in out
    assert "recorded as audit record 1" in out

    (record,) = audit()
    assert record["type"] == "budget.changed" and record["actor"].startswith("os:")
    assert record["data"] == {
        "period": "day",
        "from": None,
        "to": "5 USD",
        "confirmation": "interactive",
    }
    (budget,) = shown()["budgets"]
    assert (budget["period"], budget["amount"], budget["currency"]) == ("day", "5", "USD")
    assert budget["key"] == datetime.now(UTC).strftime("%Y-%m-%d")
    assert cli("audit", "verify")[0] == EXIT_OK


def test_the_question_names_the_change(db):
    code, _, err = tty("budget", "set", "month", "20", answer="\n")
    assert code == EXIT_EXECUTION_FAILED
    assert "Set the month budget for user=local, workspace=personal to 20 USD? [y/N]" in err
    set_budget("month", "20")
    _, _, err = tty("budget", "set", "month", "30", answer="\n")
    assert (
        "Change the month budget for user=local, workspace=personal from 20 USD to 30 USD?" in err
    )
    assert shown()["budgets"][0]["amount"] == "20"


def test_raising_asks_and_lowering_does_not(db):
    set_budget("day", "5")
    code, _, err = cli("budget", "set", "day", "6")
    assert code == EXIT_EXECUTION_FAILED and "use --yes" in err
    assert shown()["budgets"][0]["amount"] == "5"

    # Lowering only narrows what may be spent: no question, on a terminal or not.
    code, out, _ = cli("budget", "set", "day", "2.50")
    assert code == EXIT_OK and "day budget for user=local, workspace=personal: 5 USD -> 2.5" in out
    assert shown()["budgets"][0]["amount"] in {"2.5", "2.50"}

    code, out, _ = cli("budget", "set", "day", "2.5")
    assert code == EXIT_OK and "Nothing to change" in out

    assert [(r["data"]["from"], r["data"]["confirmation"]) for r in audit()] == [
        (None, "preapproved"),
        ("5 USD", "not_required"),
    ]


@pytest.mark.parametrize("amount", ["-1", "abc", "nan", "inf", "1e400", "0.0000000000001", ""])
def test_an_amount_that_is_not_a_plain_number_is_a_usage_error(db, amount):
    code, _, err = cli("budget", "set", "day", "--yes", "--", amount)
    assert code == EXIT_USAGE and "the amount must be a number" in err
    assert not db.exists()


def test_a_budget_needs_a_price_table_to_be_in_a_currency(db, monkeypatch):
    monkeypatch.delenv("VANTHOR_PRICE_TABLE")
    code, _, err = cli("budget", "set", "day", "5", "--yes")
    assert code == EXIT_USAGE and "VANTHOR_PRICE_TABLE is not set" in err
    assert not db.exists()


def test_an_unknown_period_is_refused_by_the_parser(db, capsys):
    with pytest.raises(SystemExit) as stopped:
        cli("budget", "set", "week", "5", "--yes")
    assert stopped.value.code == EXIT_USAGE
    capsys.readouterr()


# ---------------------------------------------------------------- clearing
def test_clearing_a_budget_is_a_widening_change(db):
    code, out, _ = cli("budget", "clear", "day")
    assert code == EXIT_OK and "Nothing to change" in out and not db.exists()

    set_budget("day", "5")
    set_budget("run", "1")
    code, _, err = cli("budget", "clear", "day")
    assert code == EXIT_EXECUTION_FAILED and "use --yes" in err
    assert len(shown()["budgets"]) == 2

    code, out, _ = cli("budget", "clear", "all", "--yes")
    assert code == EXIT_OK
    assert "run budget for user=local, workspace=personal: removed." in out
    assert "day budget for user=local, workspace=personal: removed." in out
    assert shown()["budgets"] == []
    cleared = [r["data"] for r in audit()[2:]]
    assert sorted(d["period"] for d in cleared) == ["day", "run"]
    assert all(d["to"] is None and d["confirmation"] == "preapproved" for d in cleared)
    assert cli("audit", "verify")[0] == EXIT_OK


# ---------------------------------------------------------------- runs
def test_a_run_under_a_budget_is_recorded_and_counted(db):
    # Room for the run's model calls, which are asked about before they are
    # made (B10): at a dollar a token one call can cost some thousands.
    set_budget("day", "1000000")
    set_budget("run", "500000")
    code, result = summary()
    assert code == EXIT_OK and result["cost"]["total"] == str(RUN_TOKENS)

    status = shown()
    day = next(b for b in status["budgets"] if b["period"] == "day")
    assert (day["spent"], day["reserved"], day["available"]) == (
        str(RUN_TOKENS),
        "0",
        str(1000000 - RUN_TOKENS),
    )
    assert status["open_runs"] == [] and status["estimates"] == [] and status["warnings"] == []

    code, out, _ = cli("usage")
    today = datetime.now(UTC).strftime("%Y-%m-%d")
    assert out == f"{today}  1 run(s), 2 model call(s), 187 in / 16 out tokens, 203 USD\n"
    (row,) = json.loads(cli("usage", "--by", "model", "--json")[1])["rows"]
    assert (row["provider"], row["model"], row["runs"]) == ("mock", "mock-arithmetic-1", 1)
    assert (row["known_cost"], row["cost_complete"]) == (str(RUN_TOKENS), True)
    assert "mock/mock-arithmetic-1" in cli("usage", "--by", "model")[1]


def test_the_console_shows_what_was_reserved_and_recorded(db):
    set_budget("day", "1000000")
    set_budget("run", "500000")
    code, _, err = cli(*RUN)
    assert code == EXIT_OK
    assert "[BUDGET] Enforcing this workspace's budget in" in err
    assert "[BUDGET] Reserved 500000 USD of the workspace's budget" in err
    assert f"[BUDGET] Recorded: {RUN_TOKENS} USD counted" in err


def test_a_run_is_capped_by_what_the_budget_has_left(db):
    """Before B10 this test set a day's budget of 100, saw the first run
    pass it by the one call that crossed it (``max_cost``), and the day end
    below zero. A call that could pass what is left is no longer made."""
    set_budget("day", "100")
    # 100 is less than one model call can cost at a dollar a token. The run
    # is held to it and makes no call: it is, in effect, not admitted.
    code, result = summary()
    assert code == EXIT_EXECUTION_FAILED
    assert (result["state"], result["error_code"]) == ("budget_exhausted", "workspace_budget")
    assert result["model_calls"] == 0
    assert "what the workspace's budget had left" in result["error_message"]
    assert shown()["budgets"][0]["available"] == "100"

    # With room for the first call and not for the second, the run makes the
    # one, is stopped before the other, and the day does not go below zero.
    said = re.search(r"can cost up to (\d+) USD", result["error_message"])
    assert said is not None
    set_budget("day", str(int(said.group(1)) + 10))
    code, result = summary()
    assert code == EXIT_EXECUTION_FAILED
    assert (result["state"], result["error_code"]) == ("budget_exhausted", "max_cost")
    assert result["model_calls"] == 1
    assert "what the workspace's budget had left" in result["error_message"]
    day = shown()["budgets"][0]
    assert day["spent"] == result["cost"]["total"] and float(day["available"]) > 0

    # A day with nothing left starts no run, and no model is called.
    set_budget("day", day["spent"])
    code, result = summary()
    assert code == EXIT_EXECUTION_FAILED
    assert (result["state"], result["error_code"]) == ("budget_exhausted", "workspace_budget")
    assert result["model_calls"] == 0 and "has nothing left" in result["error_message"]
    assert shown()["budgets"][0]["available"] == "0"


def test_the_smaller_of_the_run_limits_wins(db, monkeypatch):
    set_budget("day", "100000")
    set_budget("run", "100")
    monkeypatch.setenv("VANTHOR_MAX_COST", "100000")
    code, result = summary()
    assert code == EXIT_EXECUTION_FAILED and result["error_code"] == "max_cost"
    # Since B10 the limit is asked before the call: 100 is less than one
    # call can cost here, so none is made, and the message names the limit.
    assert result["model_calls"] == 0
    assert "the cost limit of 100 USD" in result["error_message"]


def test_a_model_without_a_price_is_not_started_under_a_budget(db, monkeypatch, tmp_path):
    set_budget("day", "1000")
    monkeypatch.setenv("VANTHOR_PRICE_TABLE", prices(tmp_path, model="some-other-model"))
    code, out, err = cli(*RUN)
    assert code == EXIT_USAGE and out == ""
    assert "has a spending budget, and there is no price for mock/mock-arithmetic-1" in err
    assert shown()["budgets"][0]["spent"] == "0"

    # Without the table at all, the same: unknown cost fails closed.
    monkeypatch.delenv("VANTHOR_PRICE_TABLE")
    code, _, err = cli(*RUN)
    assert code == EXIT_USAGE and "there is no price for" in err
    code, out, _ = cli("budget", "show")
    assert "Warning: VANTHOR_PRICE_TABLE is not set" in out


def test_a_budget_of_zero_admits_only_free_models(db, monkeypatch, tmp_path):
    set_budget("day", "0")
    paid = os.environ["VANTHOR_PRICE_TABLE"]
    monkeypatch.setenv("VANTHOR_PRICE_TABLE", prices(tmp_path / "data", "0"))
    code, result = summary()
    assert code == EXIT_OK and result["cost"]["total"] == "0"

    # A priced model is not started: a cost is only known after a call, so
    # the one call that would show it costs something is not made.
    monkeypatch.setenv("VANTHOR_PRICE_TABLE", paid)
    code, result = summary()
    assert code == EXIT_EXECUTION_FAILED
    assert (result["state"], result["model_calls"]) == ("budget_exhausted", 0)
    assert result["error_code"] == "workspace_budget"
    assert "priced at 0" in result["error_message"]
    assert shown()["budgets"][0]["available"] == "0"


def test_show_warns_when_no_run_limit_is_set(db, monkeypatch):
    set_budget("day", "10")
    assert "there is no per-run limit" in cli("budget", "show")[1]
    assert len(shown()["warnings"]) == 1
    monkeypatch.setenv("VANTHOR_MAX_COST", "1")
    assert shown()["warnings"] == []


def test_usage_can_be_recorded_without_a_budget(db, monkeypatch):
    monkeypatch.setenv("VANTHOR_RECORD_USAGE", "true")
    monkeypatch.delenv("VANTHOR_PRICE_TABLE")
    code, _, err = cli(*RUN)
    assert code == EXIT_OK and "[BUDGET] Recording usage in" in err
    (row,) = json.loads(cli("usage", "--json")[1])["rows"]
    # No price, so no cost: recorded as unknown, never as 0.
    assert (row["runs"], row["model_calls"], row["cost_complete"]) == (1, 2, False)
    assert "with unknown cost" in cli("usage")[1]


def test_budgets_belong_to_one_workspace(db, monkeypatch):
    set_budget("day", "100")
    monkeypatch.setenv("VANTHOR_WORKSPACE_ID", "other")
    assert shown()["budgets"] == []
    code, result = summary()
    assert code == EXIT_OK and result["state"] == "completed"
    assert json.loads(cli("usage", "--json")[1])["rows"] == []


def test_usage_days_are_bounded(db):
    assert cli("usage", "--days", "0")[0] == EXIT_USAGE
    code, _, err = cli("usage", "--days", "100000")
    assert code == EXIT_USAGE and "--days must be between" in err


# ---------------------------------------------------------------- release
def test_release_names_a_recorded_run_and_asks(db):
    code, _, err = cli("budget", "release", "not an id!", "--yes")
    assert code == EXIT_USAGE and "not an execution ID" in err
    code, _, err = cli("budget", "release", "exe_0000000000000000", "--yes")
    assert code == EXIT_EXECUTION_FAILED and "no run exe_0000000000000000 is recorded" in err

    # Room for the run's model calls (B10): it has to be a run that
    # completed and settled what it cost, not one that was refused its call.
    set_budget("month", "1000000")
    set_budget("run", "500000")
    code, result = summary()
    assert code == EXIT_OK and result["cost"]["total"] == str(RUN_TOKENS)
    code, _, err = cli("budget", "release", result["execution_id"], "--yes")
    assert code == EXIT_EXECUTION_FAILED and "there is nothing to release" in err

    # A run that reserved 500000 two hours ago and never reported back: killed,
    # as far as anyone can tell. It still counts, until a person says otherwise.
    # Never before the start of this month, though: in the first two hours of a
    # month, "two hours ago" is last month, and the month's budget would not
    # count it at all (this failed in CI at 00:39 UTC on 2026-12-01).
    now = datetime.now(UTC)
    month_start = now.replace(day=1, hour=0, minute=0, second=0, microsecond=0)
    long_ago = max(now - timedelta(hours=2), month_start)
    SQLiteUsageStore(db, clock=lambda: long_ago).reserve(
        Scope(user_id="local", workspace_id="personal"),
        execution_id="exe_lost",
        currency="USD",
        max_cost=None,
        timeout_seconds=60,
    )
    status = shown()
    assert [run["execution_id"] for run in status["open_runs"]] == ["exe_lost"]
    assert "`vanthor budget release exe_lost`" in cli("budget", "show")[1]
    spent_with = next(b for b in status["budgets"] if b["period"] == "month")["available"]

    code, _, err = cli("budget", "release", "exe_lost")
    assert code == EXIT_EXECUTION_FAILED and "use --yes" in err
    code, out, err = cli("budget", "release", "exe_lost", "--yes")
    assert code == EXIT_OK, err
    assert "Run exe_lost now counts 0 USD" in out
    assert audit()[-1]["type"] == "budget.released"
    assert audit()[-1]["data"] == {"run": "exe_lost", "confirmation": "preapproved"}
    after = next(b for b in shown()["budgets"] if b["period"] == "month")["available"]
    assert float(after) == float(spent_with) + 500000


def test_setting_a_period_budget_without_a_run_limit_says_what_that_means(db):
    code, _, err = cli("budget", "set", "day", "10", "--yes")
    assert code == EXIT_OK and "Note: there is no per-run limit" in err
    code, _, err = cli("budget", "set", "run", "1", "--yes")
    assert code == EXIT_OK and err == ""
    code, _, err = cli("budget", "set", "month", "100", "--yes")
    assert code == EXIT_OK and err == ""
