"""Independent verification through the CLI and the worker, in one process
(ADR-0021, slice 3, section 17): ``--verify-with``, the check the harness
queues when a delegated task completes, the verdict it reads, and what a
person is shown of it.

The mock provider checks by fixed rules (``gateway/mock.py``): it accepts
an answer that states a result, rejects its own "I can only handle simple
arithmetic", and is unsure about anything else. Nothing here sleeps or
depends on today's date.
"""

from __future__ import annotations

import io
import json
import os
import sqlite3
from dataclasses import replace
from datetime import UTC, datetime
from pathlib import Path

import pytest

from vanthor.cli import budget as budget_cli
from vanthor.cli import worker
from vanthor.cli.main import EXIT_EXECUTION_FAILED, EXIT_OK, EXIT_USAGE, main
from vanthor.gateway.mock import VERIFICATION_OPENING, ScriptedMockProvider, final
from vanthor.memory.verification import VERIFICATION_OBJECTIVE
from vanthor.security.secrets import RESERVED_VARIABLES

BUDGET_DAY = datetime(2026, 11, 26, 12, 0, tzinfo=UTC)
SUM = "Ask math to calculate 25 multiplied by 17"
STORY = "Ask writer to tell a story about a cat"
ANSWER = "The result is 425."


def cli(*argv: str):
    out, err = io.StringIO(), io.StringIO()
    code = main(list(argv), stdout=out, stderr=err, stdin=io.StringIO())
    return code, out.getvalue(), err.getvalue()


def ok(*argv: str) -> str:
    code, out, err = cli(*argv)
    assert code == EXIT_OK, err
    return out


def shown(*argv: str) -> dict:
    return json.loads(ok(*argv, "--json"))


@pytest.fixture(autouse=True)
def db(monkeypatch, tmp_path: Path) -> Path:
    for key in list(os.environ):
        if key.startswith(("VANTHOR_", "ANTHROPIC_", "OPENAI_", "OLLAMA_")):
            monkeypatch.delenv(key)
    for name in RESERVED_VARIABLES:
        monkeypatch.delenv(name, raising=False)
    path = tmp_path / "data" / "vanthor.db"
    monkeypatch.setenv("VANTHOR_DB_PATH", str(path))
    monkeypatch.setenv("VANTHOR_ALLOWED_TOOLS", "calculator,delegate")
    monkeypatch.setattr(budget_cli, "now", lambda: BUDGET_DAY)
    return path


def raw(db: Path, sql: str, *params: object) -> list[tuple]:
    connection = sqlite3.connect(db)
    try:
        rows = connection.execute(sql, params).fetchall()
        connection.commit()
        return rows
    finally:
        connection.close()


def team(*lead_options: str, verifier: str | None = "checker") -> None:
    """``math`` and ``writer`` calculate. ``checker`` has tools of its own
    and somebody to delegate to. ``lead`` may hand work to ``math`` and
    ``writer``, and ``checker`` checks what it hands over."""
    ok("agents", "create", "math", "--tool", "calculator", "--yes")
    ok("agents", "create", "writer", "--tool", "calculator", "--yes")
    ok(
        "agents", "create", "checker", "--tool", "calculator", "--tool", "delegate",
        "--delegate-to", "math", "--yes",
    )  # fmt: skip
    ok(
        "agents", "create", "lead", "--tool", "delegate", "--tool", "calculator",
        "--delegate-to", "math", "--delegate-to", "writer",
        *(() if verifier is None else ("--verify-with", verifier)),
        "--yes", *lead_options,
    )  # fmt: skip


def enqueue(agent: str = "lead", objective: str = SUM) -> str:
    return str(shown("agents", "enqueue", agent, objective)["id"])


def run_due(*options: str) -> tuple[int, dict, str]:
    code, out, err = cli("agents", "run-due", "--json", "--quiet", *options)
    return code, json.loads(out), err


def audit() -> list[dict]:
    return shown("audit", "list", "--limit", "200")["records"]


def events(task: str) -> list[dict]:
    return [event for run in shown("agents", "log", task)["runs"] for event in run["events"]]


def prices(tmp_path: Path, monkeypatch) -> None:
    entry = {
        "provider": "mock",
        "model": "mock-arithmetic-1",
        "input_per_million": "1",
        "output_per_million": "1",
    }
    path = tmp_path / "prices.json"
    path.write_text(json.dumps({"currency": "USD", "prices": [entry]}), encoding="utf-8")
    monkeypatch.setenv("VANTHOR_PRICE_TABLE", str(path))


def test_the_mock_knows_a_check_by_the_words_the_harness_writes():
    assert VERIFICATION_OBJECTIVE.startswith(VERIFICATION_OPENING)


# ================================================================ the whole way
def test_a_delegated_answer_is_checked_and_the_verdict_is_shown_beside_it(db):
    team()
    lead = enqueue()
    code, summary, err = run_due()
    assert code == EXIT_OK, err
    assert [(t["agent"], t["status"]) for t in summary["tasks"]] == [
        ("lead", "delegated"),
        ("math", "completed"),
        ("checker", "completed"),
        ("lead", "completed"),
    ]
    _first, worked, checking, _last = summary["tasks"]
    child, check = worked["task"], checking["task"]
    assert worked["verification"] == {"task": check, "agent": "checker"}
    assert (checking["verdict"], checking["verdict_parsed"]) == ("accepted", True)
    assert "verdict" not in worked and "verification" not in checking
    # The parent's second run was shown the answer and the harness's word.
    task = shown("agents", "task", lead)
    assert task["result"] == (
        f"Agent math answered (task {child}): {ANSWER} [checked by agent checker: accepted]"
    )
    assert task["delegated"] == [
        {
            "task": child,
            "agent": "math",
            "run": 1,
            "status": "completed",
            "verification": {
                "task": check,
                "agent": "checker",
                "status": "completed",
                "verdict": "accepted",
                "parsed": True,
            },
        }
    ]
    (told,) = [e for e in events(lead) if e["type"] == "delegation.results"]
    assert told["data"]["results"] == [
        {
            "task": child,
            "agent": "math",
            "status": "completed",
            "chars": len(ANSWER),
            "verdict": "accepted",
            "checked_by_task": check,
        }
    ]
    # The work, and who checked it.
    work = shown("agents", "task", child)
    assert work["verification"]["verdict"] == "accepted" and work["verdict"] is None
    assert "verifies" not in work["delegated_by"]
    assert f"checked by: agent checker (task {check}): accepted" in ok("agents", "task", child)
    # The check: the harness's objective, the work as data, and no tool.
    judged = shown("agents", "task", check)
    assert judged["objective"] == VERIFICATION_OBJECTIVE
    ((token,),) = raw(db, "SELECT verdict_token FROM agent_delegations WHERE task_id = ?", check)
    assert judged["result"] == f"Agent math answered what was asked.\nVERDICT {token}: accepted"
    # The token is in the check's own answer and nowhere a person or
    # another run is shown the work, a tree or a record.
    assert token not in json.dumps([audit(), shown("agents", "tree", lead), work])
    assert token not in json.dumps(shown("agents", "task", lead))
    assert judged["delegated_by"]["verifies"] == child
    assert (judged["delegated_by"]["task"], judged["delegated_by"]["payer"]) == (lead, "lead")
    assert judged["verdict"]["verdict"] == "accepted" and judged["verification"] is None
    assert f"checks:     the answer of task {child}, for task {lead}" in ok("agents", "task", check)
    logged = events(check)
    (created,) = [e for e in logged if e["type"] == "execution.created"]
    assert created["data"]["tools"] == []
    (given,) = [e for e in logged if e["type"] == "delegation.results"]
    assert given["data"]["results"] == [
        {
            "task": child,
            "agent": "math",
            "status": "completed",
            "chars": len(ANSWER),
            "to_check": True,
        }
    ]
    assert [e for e in logged if e["type"].startswith("tool.")] == []
    # The tree, from any of its tasks.
    for asked in (lead, child, check):
        tree = shown("agents", "tree", asked)
        assert [
            (n["task"], n["agent"], n["status"], n["depth"], n["verifies"], n["verdict"])
            for n in tree["tasks"]
        ] == [
            (lead, "lead", "completed", 0, None, None),
            (child, "math", "completed", 1, None, None),
            (check, "checker", "completed", 1, child, "accepted"),
        ]
        assert tree["tasks"][2]["delegated_by_task"] == lead
        assert tree["tasks"][2]["verdict_parsed"] is True
    text = ok("agents", "tree", lead)
    assert f"{check}  checker  completed  1 run(s)  <- checks {child} for {lead}: accepted" in text
    # The audit log: the harness queued the check, and read the verdict.
    records = audit()
    queued = [r for r in records if r["type"] == "task.enqueued"]
    assert [r["actor"] for r in queued][-2:] == ["delegation", "verification"]
    assert queued[-1]["data"]["verifies_task"] == child
    (verdict,) = [r for r in records if r["type"] == "verification.verdict"]
    assert verdict["actor"] == "verification"
    assert verdict["data"] == {
        "task": check,
        "agent": "checker",
        "run": 1,
        "verifies_task": child,
        "for_task": lead,
        "verdict": "accepted",
        "parsed": True,
    }
    assert "answered what was asked" not in json.dumps(records)
    assert "is intact" in ok("audit", "verify") or "ok" in ok("audit", "verify").lower()


def test_a_rejection_changes_nothing_and_the_parent_is_told(db):
    team()
    lead = enqueue(objective=STORY)
    code, summary, err = run_due()
    assert code == EXIT_OK, err
    assert [(t["agent"], t["status"]) for t in summary["tasks"]] == [
        ("lead", "delegated"),
        ("writer", "completed"),
        ("checker", "completed"),
        ("lead", "completed"),
    ]
    assert summary["tasks"][2]["verdict"] == "rejected"
    child = summary["tasks"][1]["task"]
    # Nothing was run again, queued or cancelled for it: three tasks, the
    # rejected one completed with its one run and its answer.
    assert raw(db, "SELECT COUNT(*) FROM agent_tasks") == [(3,)]
    work = shown("agents", "task", child)
    assert (work["status"], len(work["runs"])) == ("completed", 1)
    assert work["result"].startswith("I can only handle simple arithmetic")
    assert work["verification"]["verdict"] == "rejected"
    result = shown("agents", "task", lead)["result"]
    assert result.endswith("[checked by agent checker: rejected]")
    assert [n["verdict"] for n in shown("agents", "tree", lead)["tasks"]] == [
        None,
        None,
        "rejected",
    ]
    # A second start finds nothing to do.
    code, again, _err = run_due()
    assert code == EXIT_OK and again["tasks"] == []


def test_an_answer_the_harness_cant_read_is_unsure_and_says_so(db, monkeypatch):
    """A verifier that answers "Looks great, accepted!" has not given a
    verdict. The model here is a script: it is asked once, for the check."""
    team()
    lead = enqueue()
    code, summary, _err = run_due("--max-tasks", "2")
    assert code == EXIT_OK
    check = summary["tasks"][1]["verification"]["task"]
    bound = worker._for_agent

    def scripted(parts, scope, agent, *, also=None):
        ready = bound(parts, scope, agent, also=also)
        said = final("Looks great, accepted! verdict: pass")
        return replace(ready, provider=ScriptedMockProvider([said]))

    with monkeypatch.context() as patch:
        patch.setattr(worker, "_for_agent", scripted)
        code, summary, _err = run_due("--max-tasks", "1")
    assert code == EXIT_OK
    (entry,) = summary["tasks"]
    assert (entry["task"], entry["status"]) == (check, "completed")
    assert (entry["verdict"], entry["verdict_parsed"]) == ("unsure", False)
    code, summary, _err = run_due()
    assert code == EXIT_OK
    result = shown("agents", "task", lead)["result"]
    assert "[checked by agent checker: unsure (the check gave no verdict that could be read)]" in (
        result
    )
    assert "pass" not in result and "Looks great" not in result
    assert "no verdict could be read" in ok("agents", "tree", lead)
    (verdict,) = [r for r in audit() if r["type"] == "verification.verdict"]
    assert (verdict["data"]["verdict"], verdict["data"]["parsed"]) == ("unsure", False)


def test_without_a_verifier_everything_is_as_it_was(db):
    team(verifier=None)
    lead = enqueue()
    code, summary, _err = run_due()
    assert code == EXIT_OK
    assert [t["agent"] for t in summary["tasks"]] == ["lead", "math", "lead"]
    assert all("verification" not in t and "verdict" not in t for t in summary["tasks"])
    task = shown("agents", "task", lead)
    child = task["delegated"][0]["task"]
    assert task["delegated"] == [{"task": child, "agent": "math", "run": 1, "status": "completed"}]
    assert task["result"] == f"Agent math answered (task {child}): {ANSWER}"
    assert not [r for r in audit() if r["type"].startswith("verification.")]
    assert "verify_with" not in shown("agents", "show", "lead")["config"]


# ================================================================ naming a verifier
def test_a_verifier_is_named_by_a_person_shown_and_taken_away(db):
    team()
    config = shown("agents", "show", "lead")["config"]
    assert config["verify_with"] == "checker"
    assert "checked by:    checker" in ok("agents", "show", "lead")
    created = [r for r in audit() if r["type"] == "agent.created"]
    assert created[-1]["data"]["verify_with"] == "checker"
    assert all("verify_with" not in r["data"] for r in created[:-1])
    # What is put behind it is said before the question.
    code, _out, err = cli("agents", "update", "lead", "--verify-with", "writer", "--yes")
    assert code == EXIT_OK
    assert "verification: when a task this agent delegated completes" in err
    assert "accepted, rejected, unsure" in err
    assert "runs with no tools" in err
    assert "writer is also in --delegate-to" in err
    assert "A verdict is an opinion, not proof" in err
    assert shown("agents", "show", "lead")["config"]["verify_with"] == "writer"
    ok("agents", "update", "lead", "--no-verify", "--yes")
    assert "verify_with" not in shown("agents", "show", "lead")["config"]
    assert "checked by" not in ok("agents", "show", "lead")
    # An agent whose work others have checked by it is told so.
    ok("agents", "update", "lead", "--verify-with", "checker", "--yes")
    code, _out, err = cli("agents", "update", "checker", "--max-iterations", "3", "--yes")
    assert code == EXIT_OK and "agents whose delegated work it checks: lead" in err


@pytest.mark.parametrize(
    ("options", "said"),
    [
        (("--verify-with", "lead"), "can't check its own work"),
        (("--verify-with", "nobody"), "there is no agent nobody"),
        (("--verify-with", "not a name"), "not a configuration an agent can have"),
        (("--verify-with", "checker", "--no-verify"), "can't both be given"),
    ],
)
def test_a_verifier_that_cant_be_stored_is_refused(db, options, said):
    team(verifier=None)
    before = shown("agents", "show", "lead")
    code, _out, err = cli("agents", "update", "lead", *options, "--yes")
    assert code == EXIT_USAGE and said in err
    assert shown("agents", "show", "lead") == before


def test_naming_a_verifier_asks_first(db):
    team(verifier=None)
    code, _out, err = cli("agents", "update", "lead", "--verify-with", "checker")
    assert code == EXIT_EXECUTION_FAILED and "Nothing was changed" in err
    assert "verify_with" not in shown("agents", "show", "lead")["config"]


# ================================================================ what a check may do
def test_a_check_is_counted_against_the_payer_and_the_verifier(db, tmp_path, monkeypatch):
    prices(tmp_path, monkeypatch)
    ok("agents", "create", "math", "--tool", "calculator", "--yes")
    ok("agents", "create", "checker", "--tool", "calculator", "--budget-day", "5", "--yes")
    ok(
        "agents", "create", "lead", "--tool", "delegate", "--delegate-to", "math",
        "--verify-with", "checker", "--budget-day", "5", "--max-cost", "1", "--yes",
    )  # fmt: skip
    lead = enqueue()
    code, summary, err = run_due()
    assert code == EXIT_OK, err
    check = summary["tasks"][2]["task"]
    execution = shown("agents", "task", check)["execution_id"]
    assert raw(
        db, "SELECT agent_id, also_agent_id FROM usage_runs WHERE execution_id = ?", execution
    ) == [("lead", "checker")]
    rows = raw(db, "SELECT agent_id, also_agent_id, COUNT(*) FROM usage_runs GROUP BY 1, 2")
    assert sorted(rows) == [("lead", "", 2), ("lead", "checker", 1), ("lead", "math", 1)]
    assert shown("agents", "task", lead)["status"] == "completed"


def test_a_check_whose_verifier_was_withdrawn_is_failed_and_the_parent_goes_on(db):
    team()
    lead = enqueue()
    code, summary, _err = run_due("--max-tasks", "2")
    assert code == EXIT_OK
    child = summary["tasks"][1]["task"]
    check = summary["tasks"][1]["verification"]["task"]
    # Withdrawn by an edit of the stored row: `agents update --no-verify`
    # cancels a queued check itself (the next test). The worker's own look
    # at who checks is what is left for a row nobody's command changed.
    raw(db, "UPDATE agents SET config = json_remove(config, '$.verify_with') WHERE id = 'lead'")
    code, summary, _err = run_due()
    assert [(t["agent"], t["status"], t["error_code"]) for t in summary["tasks"]] == [
        ("checker", "failed", "delegation_revoked"),
        ("lead", "completed", None),
    ]
    assert code == EXIT_EXECUTION_FAILED
    assert "verdict" not in summary["tasks"][0]
    # No model was asked, and the parent is shown that nothing can be said.
    assert [e for e in events(check) if e["type"] == "model.requested"] == []
    task = shown("agents", "task", lead)
    assert task["delegated"][0]["verification"]["verdict"] is None
    assert task["delegated"][0]["verification"]["status"] == "failed"
    assert task["result"] == (
        f"Agent math answered (task {child}): {ANSWER} "
        "[checked by agent checker: none (the check is failed)]"
    )
    assert not [r for r in audit() if r["type"] == "verification.verdict"]


@pytest.mark.parametrize(
    "commands",
    [
        (("agents", "update", "lead", "--no-verify", "--yes"),),
        (("agents", "disable", "checker"),),
        (("agents", "disable", "checker"), ("agents", "update", "lead", "--no-verify", "--yes")),
        (("agents", "update", "lead", "--verify-with", "writer", "--yes"),),
    ],
)
def test_a_queued_check_nobody_will_run_is_cancelled_and_never_holds_the_parent(db, commands):
    """The review's M2. ``lead`` waits without a deadline. Its check is
    queued, and then the verifier is switched off, or withdrawn, or both,
    or replaced: the check is cancelled by that command, and the parent
    runs with the answer shown as not checked."""
    team()
    lead = enqueue()
    code, summary, _err = run_due("--max-tasks", "2")
    assert code == EXIT_OK
    child = summary["tasks"][1]["task"]
    check = summary["tasks"][1]["verification"]["task"]
    assert raw(db, "SELECT wait_until FROM agent_delegations WHERE task_id = ?", check) == [(None,)]
    for command in commands:
        ok(*command)
    assert shown("agents", "task", check)["status"] == "cancelled"
    (record,) = [r for r in audit() if r["type"] == "task.cancelled"]
    assert record["data"] == {
        "task": check,
        "agent": "checker",
        "because": "verifier_withdrawn",
        "above": lead,
        "verifies_task": child,
    }
    code, summary, _err = run_due()
    assert code == EXIT_OK
    assert [(t["agent"], t["status"]) for t in summary["tasks"]] == [("lead", "completed")]
    assert shown("agents", "task", lead)["result"] == (
        f"Agent math answered (task {child}): {ANSWER} "
        "[checked by agent checker: none (the check is cancelled)]"
    )
    assert not [r for r in audit() if r["type"] == "verification.verdict"]


def test_a_check_with_nothing_left_to_check_is_failed_without_a_model_call(db):
    team()
    enqueue()
    code, summary, _err = run_due("--max-tasks", "2")
    assert code == EXIT_OK
    child = summary["tasks"][1]["task"]
    check = summary["tasks"][1]["verification"]["task"]
    raw(db, "UPDATE agent_tasks SET result = NULL WHERE id = ?", child)
    code, summary, _err = run_due("--max-tasks", "1")
    (entry,) = summary["tasks"]
    assert (entry["task"], entry["status"], entry["error_code"]) == (
        check,
        "failed",
        "nothing_to_check",
    )
    assert "verdict" not in entry
    assert raw(db, "SELECT COUNT(*) FROM agent_verdicts") == [(0,)]


def test_a_check_that_was_not_queued_is_said_and_is_no_failure(db):
    team()
    ok("agents", "disable", "checker")
    lead = enqueue()
    code, summary, err = run_due()
    assert code == EXIT_OK, err
    assert [t["agent"] for t in summary["tasks"]] == ["lead", "math", "lead"]
    assert summary["tasks"][1]["verification_skipped"] == "verifier_unavailable"
    (skipped,) = [r for r in audit() if r["type"] == "verification.skipped"]
    assert skipped["data"]["reason"] == "verifier_unavailable"
    assert skipped["data"]["verifier"] == "checker"
    child = summary["tasks"][1]["task"]
    assert shown("agents", "task", lead)["result"] == (
        f"Agent math answered (task {child}): {ANSWER}"
    )
    code, _out, err = cli("agents", "run-due")
    assert code == EXIT_OK


def test_a_person_cancels_a_parent_and_is_told_of_the_check_below(db):
    team()
    lead = enqueue()
    code, summary, _err = run_due("--max-tasks", "2")
    assert code == EXIT_OK
    check = summary["tasks"][1]["verification"]["task"]
    said = ok("agents", "cancel", lead)
    assert check in said and "--tree" in said
    ok("agents", "retry", lead)
    said = ok("agents", "cancel", lead, "--tree")
    assert shown("agents", "task", check)["status"] == "cancelled"


def test_a_task_is_shown_also_when_the_row_of_its_check_cant_be_read(db):
    """The review's L2: a look shows what is there."""
    team()
    lead = enqueue()
    code, summary, _err = run_due("--max-tasks", "2")
    assert code == EXIT_OK
    child = summary["tasks"][1]["task"]
    check = summary["tasks"][1]["verification"]["task"]
    raw(db, "UPDATE agent_delegations SET depth = 'x' WHERE task_id = ?", check)
    text = ok("agents", "task", child)
    assert "checked by: not known: its check can't be read" in text
    work = shown("agents", "task", child)
    assert work["status"] == "completed" and work["verification"] is None
    assert "can't be used" in work["check_unreadable"]
    # The parent's view says the same of the child's check, and the tree
    # still lists every task.
    above = shown("agents", "task", lead)
    assert above["delegated"][0]["verification"] == {
        "task": check,
        "agent": "checker",
        "status": "unreadable",
        "verdict": None,
        "parsed": None,
    }
    assert "check_unreadable" not in above
    assert ok("agents", "tree", lead)
    # A task whose check is readable has no such key.
    raw(db, "UPDATE agent_delegations SET depth = 1 WHERE task_id = ?", check)
    assert "check_unreadable" not in shown("agents", "task", child)
