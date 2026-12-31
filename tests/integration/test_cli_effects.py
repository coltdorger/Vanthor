"""Tool calls with an unknown outcome, through the worker and ``vanthor
agents`` (ADR-0031; Phase 1, B10 part B).

The one tool a worker has that changes something is ``delegate`` (it queues
a task). Here its store is made to do the work and then fail, which is what
a lost connection after a write looks like: the task is queued, and the run
never hears so. Before this rule the queue ran the task again by itself and
the work was handed over twice.

Nothing here sleeps. Whatever ends without an answer does so because the
test made it.
"""

from __future__ import annotations

import asyncio
import io
import json
import os
import sqlite3
from datetime import UTC, datetime, timedelta
from pathlib import Path

import pytest

from tests.plugin_helpers import Tty
from vanthor.cli import budget as budget_cli
from vanthor.cli import effects as effects_cli
from vanthor.cli.main import EXIT_EXECUTION_FAILED, EXIT_OK, main
from vanthor.cli.worker import BackgroundApprover
from vanthor.core.messages import Message, Role, ToolCall, Usage
from vanthor.gateway.mock import ArithmeticMockProvider
from vanthor.gateway.provider import ModelResponse, StopReason
from vanthor.memory.effects import EFFECT_UNKNOWN, EffectStart, TaskEffect
from vanthor.memory.sqlite_agents import SQLiteAgentStore
from vanthor.memory.sqlite_delegation import SQLiteDelegationStore
from vanthor.memory.sqlite_effects import SQLiteTaskEffects
from vanthor.memory.store import Scope
from vanthor.security.policy import ApprovalRequest, ApprovalResponse
from vanthor.security.secrets import RESERVED_VARIABLES

SCOPE = Scope(user_id="local", workspace_id="personal")
BUDGET_DAY = datetime(2026, 11, 26, 12, 0, tzinfo=UTC)
ASK = "Ask math to calculate 25 multiplied by 17"
TWICE = "Ask math to calculate 2 plus 2 and also ask math to calculate 3 plus 3"
EXIT_FAILED = 1


def cli(*argv: str):
    out, err = io.StringIO(), io.StringIO()
    code = main(list(argv), stdout=out, stderr=err, stdin=io.StringIO())
    return code, out.getvalue(), err.getvalue()


def tty(*argv: str, answer: str):
    """The command on a terminal, with ``answer`` typed at its question."""
    out, err = io.StringIO(), Tty()
    code = main(list(argv), stdout=out, stderr=err, stdin=Tty(answer))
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


def team(*lead_options: str) -> None:
    """``math`` does arithmetic. ``lead`` may hand work to it."""
    ok("agents", "create", "math", "--tool", "calculator", "--yes")
    ok("agents", "create", "lead", "--tool", "delegate", "--delegate-to", "math", "--yes")
    if lead_options:
        ok("agents", "update", "lead", "--yes", *lead_options)


def enqueue(objective: str = ASK, *options: str) -> str:
    return str(shown("agents", "enqueue", "lead", objective, *options)["id"])


def run_due(*options: str) -> tuple[int, dict, str]:
    code, out, err = cli("agents", "run-due", "--json", "--quiet", *options)
    return code, json.loads(out), err


def task(task_id: str) -> dict:
    return shown("agents", "task", task_id)


def audit() -> list[dict]:
    return shown("audit", "list", "--limit", "200")["records"]


def events(task_id: str) -> list[dict]:
    return [event for run in shown("agents", "log", task_id)["runs"] for event in run["events"]]


def delegated_by(db: Path, task_id: str) -> int:
    """How many tasks the queue holds that this task handed over."""
    return len(shown("agents", "tree", task_id)["tasks"]) - 1


class LostAfterTheWrite:
    """The delegation store, losing its answer after it queued the task:
    for the calls whose number (from 1) is in ``calls``, or for every call
    while ``always`` is set."""

    def __init__(self, monkeypatch: pytest.MonkeyPatch, *calls: int) -> None:
        self.calls, self.always, self.seen = set(calls), not calls, 0
        real = SQLiteDelegationStore.delegate
        this = self

        def delegate(store, *args, **kwargs):
            answer = real(store, *args, **kwargs)
            this.seen += 1
            if this.always or this.seen in this.calls:
                raise RuntimeError("the connection was lost after the write")
            return answer

        monkeypatch.setattr(SQLiteDelegationStore, "delegate", delegate)


class Insisting:
    """The mock model, made to call ``delegate`` once more in the first run
    whose objective carries the harness's note about earlier calls.
    ``objectives`` holds what that run was asked."""

    def __init__(self, monkeypatch: pytest.MonkeyPatch) -> None:
        self.objectives: list[str] = []
        real = ArithmeticMockProvider.complete
        this = self

        async def complete(provider, request):
            objective = next(
                m.text for m in reversed(request.messages) if m.role is Role.USER and m.text
            )
            if "[A note from VANTHOR" in objective and not this.objectives:
                this.objectives.append(objective)
                return ModelResponse(
                    message=Message.assistant(
                        tool_calls=(
                            ToolCall(
                                id="again_1",
                                name="delegate",
                                arguments={"agent": "math", "task": "calculate 3 plus 3"},
                            ),
                        )
                    ),
                    stop_reason=StopReason.TOOL_USE,
                    usage=Usage(input_tokens=10, output_tokens=5),
                    model="mock-arithmetic-1",
                )
            return await real(provider, request)

        monkeypatch.setattr(ArithmeticMockProvider, "complete", complete)


# ================================================================ the queue does not repeat it
def test_a_run_that_failed_after_a_call_without_an_answer_is_not_tried_again_by_itself(
    db, monkeypatch
):
    # One model call per run: the run delegates, and fails at its limit. The
    # task has three attempts, so before this rule it went back in the queue.
    team("--max-iterations", "1")
    lost = LostAfterTheWrite(monkeypatch)
    lead = enqueue(ASK, "--max-attempts", "3")

    code, out, err = cli("agents", "run-due")

    assert code == EXIT_EXECUTION_FAILED
    stored = task(lead)
    assert (stored["status"], stored["error_code"]) == ("failed", EFFECT_UNKNOWN)
    assert (stored["attempts"], stored["max_attempts"]) == (1, 3)
    # The work was handed over, although the run was never told so.
    assert lost.seen == 1 and delegated_by(db, lead) == 1
    assert f"{lead}  lead  budget_exhausted (max_iterations) -> failed" in out
    assert f"Task {lead} did not complete" in err
    assert "is not tried again by itself" in err
    assert f"vanthor agents retry {lead} --effects-reviewed" in err
    # What the run itself saw: a failed tool, like any other.
    failed = [e for e in events(lead) if e["type"] == "tool.failed"]
    assert [(e["data"]["tool"], e["data"]["code"]) for e in failed] == [
        ("delegate", "tool_crashed")
    ]

    # Another start of the worker leaves it alone, however often.
    for _ in range(2):
        run_due()
    assert task(lead)["status"] == "failed" and lost.seen == 1
    assert delegated_by(db, lead) == 1


def test_the_task_shows_the_call_and_a_retry_takes_a_person_who_looked(db, monkeypatch):
    team("--max-iterations", "1")
    lost = LostAfterTheWrite(monkeypatch)
    lead = enqueue(ASK, "--max-attempts", "3")
    run_due()

    # --- what a person is shown
    (call,) = task(lead)["effects_unknown"]
    assert (call["run"], call["tool"], call["code"]) == (1, "delegate", "tool_crashed")
    assert call["reviewed"] is False and call["repeat_safe"] is False
    text = ok("agents", "task", lead)
    assert "tool call:  run 1," in text
    assert "delegate ended without an answer (tool_crashed). Not looked at" in text
    assert f"vanthor agents retry {lead} --effects-reviewed" in text

    # --- a plain retry is refused, and says why
    code, out, err = cli("agents", "retry", lead)
    assert code == EXIT_FAILED and out == ""
    assert "has 1 tool call(s) whose outcome is not known" in err
    assert "delegate ended without an answer (tool_crashed)" in err
    assert "error: not put back in the queue" in err
    assert task(lead)["status"] == "failed"

    # --- the flag alone is not a person: with no terminal it is refused
    code, out, err = cli("agents", "retry", lead, "--effects-reviewed")
    assert code == EXIT_FAILED and out == ""
    assert "answered by a person at a terminal" in err
    assert task(lead)["status"] == "failed"
    # ... and there is no flag that answers the question.
    with pytest.raises(SystemExit):
        cli("agents", "retry", lead, "--effects-reviewed", "--yes")

    # --- at a terminal, a no is a no
    code, _out, err = tty("agents", "retry", lead, "--effects-reviewed", answer="n\n")
    assert code == EXIT_FAILED and "may run again, repeating these calls?" in err
    assert task(lead)["status"] == "failed"
    assert not [r for r in audit() if r["type"] == "task.requeued"]

    # --- and a yes puts it back, recorded as what it was
    code, out, _err = tty("agents", "retry", lead, "--effects-reviewed", answer="y\n")
    assert code == EXIT_OK and f"Task {lead} is queued again" in out
    assert task(lead)["status"] == "queued"
    (record,) = [r for r in audit() if r["type"] == "task.requeued"]
    assert record["data"]["effects_reviewed"] == 1
    assert record["data"]["confirmation"] == "interactive"
    (call,) = task(lead)["effects_unknown"]
    assert call["reviewed"] is True and call["reviewed_by"] == record["actor"]
    assert "Looked at by" in ok("agents", "task", lead)

    # --- the next run is told what happened, and may use the tool again
    lost.always = False
    model = Insisting(monkeypatch)
    ok("agents", "update", "lead", "--yes", "--max-iterations", "5")
    run_due()

    (told,) = model.objectives
    assert told.startswith(ASK)
    assert "- delegate (run 1," in told and "tool_crashed" in told
    assert "A person has looked at this and put the task back in the queue." in told
    # The model called the tool again, and it ran: the person said it may.
    assert lost.seen == 2 and delegated_by(db, lead) == 2
    again = [e["type"] for e in events(lead) if e["data"].get("tool_call_id") == "again_1"]
    assert again[-1] == "tool.completed" and "approval.requested" not in again
    assert task(lead)["status"] == "completed"


def test_a_task_with_nothing_unknown_is_retried_as_before(db):
    team("--max-iterations", "1")
    lead = enqueue()  # one attempt: it fails at the limit, with its call answered
    run_due()
    stored = task(lead)
    assert (stored["status"], stored["error_code"]) == ("failed", "max_iterations")
    assert stored["effects_unknown"] == []

    code, out, err = cli("agents", "retry", lead)

    assert code == EXIT_OK and "is queued again" in out and "outcome is not known" not in err
    (record,) = [r for r in audit() if r["type"] == "task.requeued"]
    assert "effects_reviewed" not in record["data"]


# ================================================================ a later run of the task
@pytest.mark.parametrize("approved_beforehand", [False, True])
def test_a_run_that_continues_after_delegating_is_refused_the_tool_nobody_looked_at(
    db, monkeypatch, approved_beforehand
):
    """Run 1 hands over two pieces of work. The first call is answered, the
    second is not. The run ends as a run that delegated, so the task waits
    and runs again when the answers are in: that is not a retry, and no
    person was asked. Run 2 is told, and when its model calls ``delegate``
    again, the call is refused: nobody is there to say it may. An approval
    the operator stored with the agent beforehand does not say so either."""
    team()
    if approved_beforehand:
        ok("agents", "update", "lead", "--approve", "delegate", "--yes")
    lost = LostAfterTheWrite(monkeypatch, 2)
    model = Insisting(monkeypatch)
    lead = enqueue(TWICE)

    run_due()  # one start of the worker: run 1, what it delegated, then run 2

    stored = task(lead)
    assert stored["status"] == "completed" and len(stored["runs"]) == 2
    (call,) = stored["effects_unknown"]
    assert (call["run"], call["tool"], call["code"]) == (1, "delegate", "tool_crashed")
    assert call["reviewed"] is False
    (told,) = model.objectives
    assert "No person has looked at every one of them" in told
    again = [e for e in events(lead) if e["data"].get("tool_call_id") == "again_1"]
    assert [e["type"] for e in again] == [
        "tool.requested",
        "tool.validated",
        "approval.requested",
        "approval.resolved",
    ]
    assert again[2]["data"]["reason"] == (
        "a call of delegate in run 1 of this task ended without an answer (tool_crashed), "
        "so what it changed is not known. Running 'delegate' again may do the same thing twice"
    )
    assert again[3]["data"] == {
        "approved": False,
        "method": "non_interactive",
        "tool_call_id": "again_1",
    }
    # Nothing more was handed over, and the record says who was not asked.
    assert lost.seen == 2 and delegated_by(db, lead) == 2
    declined = [r for r in audit() if r["type"] == "approval.declined"]
    assert len(declined) == 1
    assert declined[0]["data"]["after_unknown_outcome"] is True
    assert declined[0]["data"]["method"] == "non_interactive"


def test_the_background_approver_declines_a_repeat_of_a_tool_approved_beforehand():
    approver = BackgroundApprover(["delegate"], {"delegate": "(built-in)"})
    first = ApprovalRequest("exe", "c1", "delegate", {}, "needs approval")
    again = ApprovalRequest(
        "exe", "c2", "delegate", {}, "again", unknown_outcome="an earlier call ended unknown"
    )
    assert asyncio.run(approver.request(first)) == ApprovalResponse(True, "preapproved")
    assert asyncio.run(approver.request(again)) == ApprovalResponse(False, "non_interactive")


# ================================================================ a worker that died mid-call
def test_a_task_whose_worker_died_inside_a_call_is_not_given_to_the_next_worker(db):
    past = datetime.now(UTC) - timedelta(hours=1)
    team()
    dead = SQLiteAgentStore(db, clock=lambda: past)
    task_id = dead.enqueue(SCOPE, "lead", ASK, actor="os:test", max_attempts=3).id
    agent = dead.get_agent(SCOPE, "lead")
    assert agent is not None
    claim = dead.claim(SCOPE, task_id, worker="wrk_dead", agent_revision=agent.revision)
    assert claim is not None
    # It wrote down that the call began, and was never heard of again.
    SQLiteTaskEffects(db).begin(
        SCOPE,
        task_id,
        claim.run,
        claim.lease_token,
        EffectStart(execution_id="exe_dead", tool_call_id="c1", tool="delegate"),
    )

    code, _out, err = cli("agents", "run-due")

    assert code == EXIT_EXECUTION_FAILED
    assert f"Task {task_id} of agent lead was taken back from worker wrk_dead" in err
    assert "failed, not queued again: a tool call of its run has no known outcome" in err
    stored = task(task_id)
    assert (stored["status"], stored["error_code"]) == ("failed", EFFECT_UNKNOWN)
    assert (stored["attempts"], stored["max_attempts"]) == (1, 3)
    text = ok("agents", "task", task_id)
    assert f"delegate ended without an answer ({effects_cli.NEVER_ENDED}). Not looked at" in text


# ================================================================ the sentences
def effect(**fields: object) -> TaskEffect:
    return TaskEffect.model_validate(
        {
            "task_id": "tsk_1",
            "run": 1,
            "seq": 1,
            "execution_id": "exe_1",
            "tool_call_id": "c1",
            "tool": "send",
            "started_at": datetime(2026, 12, 21, 9, 30, tzinfo=UTC),
            "outcome": "unknown",
            "code": "tool_timeout",
            **fields,
        }
    )


def test_a_later_run_is_told_only_of_calls_that_matter():
    answered = effect(outcome="answered", code="", ended_at=datetime(2026, 12, 21, tzinfo=UTC))
    safe = effect(tool="repo_write", repeat_safe=True)
    assert effects_cli.told([answered, safe]) == {}
    assert effects_cli.note([answered, safe]) == ""
    assert effects_cli.lines([answered]) == []
    # A call of a tool that is safe to repeat is shown to a person as that.
    (line,) = effects_cli.lines([safe])
    assert line.endswith("Safe to repeat")

    never = effect(outcome="open", code="")
    assert effects_cli.told([never]) == {
        "send": "a call of send in run 1 of this task ended without an answer "
        f"({effects_cli.NEVER_ENDED}), so what it changed is not known"
    }
    note = effects_cli.note([never])
    assert note.startswith("\n\n[A note from VANTHOR")
    assert "- send (run 1, 2026-12-21 09:30:00 UTC): " + effects_cli.NEVER_ENDED in note
    assert "is not run again in this run" in note


def test_a_call_a_person_looked_at_is_told_but_no_longer_refused():
    looked = effect(reviewed_at=datetime(2026, 12, 21, 10, 0, tzinfo=UTC), reviewed_by="os:colt")
    assert effects_cli.told([looked]) == {}
    assert "A person has looked at this" in effects_cli.note([looked])
    (line,) = effects_cli.lines([looked])
    assert line.endswith("Looked at by os:colt on 2026-12-21 10:00:00 UTC")
    # One looked at and one not: the run is refused the one that was not.
    other = effect(seq=2, tool="pay")
    assert set(effects_cli.told([looked, other])) == {"pay"}
    assert "No person has looked at every one of them" in effects_cli.note([looked, other])
