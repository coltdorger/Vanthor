"""Founder decision 5 of ADR-0022, decided on 2026-12-01 ("yes, sandbox
repo only"), through the CLI and the worker in one process: a hosted model
provider may be sent what an agent reads of the one repository a person
marked as the sandbox, and of no other.

"Hosted" is, for every test here, the worker's provider set to Ollama at
a host that is not this machine. **No request is made to it:** as in the
other Forge tests the model is a script put in the provider's place
(:class:`Models`), so the tests show which runs are *started*, and which
are refused before a model is asked anything. No test opens a socket,
runs git or waits for the clock, and every fixture file is written with
``newline="\\n"``.

The repository of the helpers is *named* "sandbox". A name marks nothing,
which one test here holds; the others call theirs "throwaway".
"""

from __future__ import annotations

import io
import json

import pytest

from tests.forge_helpers import make_checkout
from tests.integration.test_cli_forge_review import review_of, verdict_line
from tests.integration.test_cli_forge_run import (
    ADDED,
    CALC,
    CODER_SCRIPT,
    PLANNER_SCRIPT,
    Models,
    approve,
    approve_plan,
    audit,
    call,
    checkout,  # noqa: F401 - a fixture
    cli,
    db,  # noqa: F401 - the fixture that points every command at tmp_path
    draft,
    files,
    forge_trail,
    in_person,
    in_person_ok,
    ok,
    raw,
    refusals,
    register,
    run_due,
    shown,
    status,
    team,
)
from vanthor.cli import effects as effects_cli
from vanthor.cli import forge as forge_cli
from vanthor.cli import turns
from vanthor.cli.main import EXIT_EXECUTION_FAILED, EXIT_OK, EXIT_USAGE, main
from vanthor.gateway.mock import ScriptedMockProvider, final, tool_use
from vanthor.memory.knowledge import content_hash

NAME = "throwaway"


def hosted(monkeypatch) -> None:
    """From here on the worker's provider, and every command's, is one
    that is not on this machine."""
    monkeypatch.setenv("VANTHOR_PROVIDER", "ollama")
    monkeypatch.setenv("VANTHOR_MODEL", "llama3")
    monkeypatch.setenv("VANTHOR_OLLAMA_BASE_URL", "http://ollama.example:11434")


def local(monkeypatch) -> None:
    for name in ("VANTHOR_PROVIDER", "VANTHOR_MODEL", "VANTHOR_OLLAMA_BASE_URL"):
        monkeypatch.delenv(name, raising=False)


def mark(name: str = NAME) -> str:
    """Marked by a person at a terminal: the mark takes a yes in no other
    way (ADR-0026, decision 13)."""
    return in_person_ok("forge", "repo", "sandbox", name)


def clear(name: str = NAME) -> str:
    return ok("forge", "repo", "sandbox", name, "--clear")


def is_sandbox(name: str = NAME) -> bool:
    return bool(shown("forge", "repo", "show", name)["sandbox"])


def marks() -> list[tuple[bool, str]]:
    return [
        (record["data"]["sandbox"], record["data"]["confirmation"])
        for record in audit()
        if record["type"] == "forge.repo.sandbox"
    ]


def approval_of(assignment: str) -> dict:
    return shown("forge", "assign", "show", assignment)["approval"]


# ================================================================ (a) the sandbox
def test_an_assignment_on_the_sandbox_runs_every_stage_with_a_hosted_provider(
    db,  # noqa: F811
    checkout,  # noqa: F811
    tmp_path,
    monkeypatch,
):
    models = Models(monkeypatch, planner=PLANNER_SCRIPT, coder=CODER_SCRIPT)
    team()
    register(checkout, NAME)
    assert is_sandbox() is False
    said = mark()
    assert f"Repository {NAME} is the sandbox" in said and is_sandbox() is True
    assert marks() == [(True, "interactive")]
    hosted(monkeypatch)
    assignment = draft(tmp_path, NAME)

    # Gate 1 says what the yes lets leave the machine, and stores it.
    digest = shown("forge", "assign", "show", assignment)["sha256"]
    code, _out, err = in_person("forge", "assign", "approve", assignment, "--sha256", digest)
    assert code == EXIT_OK, err
    sheet = " ".join(err.split())
    assert "sandbox: yes: what an assignment's agents read here may be sent to a hosted" in sheet
    assert approval_of(assignment)["sandbox"] is True
    approved = next(r for r in audit() if r["type"] == "forge.assignment.approved")
    assert approved["data"]["sandbox"] is True

    # The planner, the coder and the reviewer each run: nothing is refused.
    code, _summary, err = run_due()
    assert code == EXIT_OK, err
    assert status(assignment) == "plan_ready" and len(models.asked("planner")) > 0
    digest = shown("forge", "plan", "show", assignment)["sha256"]
    code, _out, err = in_person("forge", "plan", "approve", assignment, "--sha256", digest)
    assert code == EXIT_OK, err
    assert "sandbox: yes:" in " ".join(err.split())
    code, _summary, err = run_due()
    assert code == EXIT_OK, err
    assert status(assignment) == "ready"
    assert len(models.asked("coder")) > 0 and len(models.asked("reviewer")) == 1
    assert review_of(assignment)["verdict"] == "accepted"
    assert refusals() == []
    assert (checkout / "tests" / "test_calc.py").is_file()
    assert "approved as the sandbox" in ok("forge", "assign", "show", assignment)


# ================================================================ (b) every other repository
def test_a_repository_that_is_not_marked_is_refused_a_hosted_provider_at_both_gates(
    db,  # noqa: F811
    checkout,  # noqa: F811
    tmp_path,
    monkeypatch,
):
    """As before the decision (decision 64), and the refusal now says
    what the founder decided and what a person would do. The repository
    is *named* sandbox here: that is no mark."""
    models = Models(monkeypatch, planner=PLANNER_SCRIPT, coder=CODER_SCRIPT)
    team()
    register(checkout)  # named "sandbox"
    assert is_sandbox("sandbox") is False
    assignment = draft(tmp_path)
    digest = shown("forge", "assign", "show", assignment)["sha256"]
    hosted(monkeypatch)
    code, out, err = in_person("forge", "assign", "approve", assignment, "--sha256", digest)
    assert code == EXIT_EXECUTION_FAILED and out == ""
    said = " ".join(err.split())
    assert "agent planner would use Ollama at a host that is not this machine" in said
    assert "decision 5" in said and "repository sandbox is not marked as the sandbox" in said
    assert "`vanthor forge repo sandbox sandbox`" in said and "Nothing was approved" in said
    assert status(assignment) == "draft" and shown("agents", "tasks")["tasks"] == []
    # Local again, it goes on to the plan. Gate 2 refuses the same way.
    local(monkeypatch)
    approve(assignment)
    assert approval_of(assignment)["sandbox"] is False
    run_due()
    assert status(assignment) == "plan_ready"
    digest = shown("forge", "plan", "show", assignment)["sha256"]
    hosted(monkeypatch)
    code, out, err = in_person("forge", "plan", "approve", assignment, "--sha256", digest)
    assert code == EXIT_EXECUTION_FAILED and out == ""
    assert "is not marked as the sandbox" in " ".join(err.split())
    assert status(assignment) == "plan_ready" and models.asked("coder") == []


def test_the_sandbox_of_a_workspace_opens_nothing_for_its_other_repositories(
    db,  # noqa: F811
    checkout,  # noqa: F811
    tmp_path,
    monkeypatch,
):
    Models(monkeypatch, planner=PLANNER_SCRIPT, coder=CODER_SCRIPT)
    team()
    register(checkout, NAME)
    mark()
    other = make_checkout((tmp_path / "other-checkout").resolve())
    register(other, "other")
    assignment = draft(tmp_path, "other")
    digest = shown("forge", "assign", "show", assignment)["sha256"]
    hosted(monkeypatch)
    code, _out, err = in_person("forge", "assign", "approve", assignment, "--sha256", digest)
    assert code == EXIT_EXECUTION_FAILED
    assert "repository other is not marked as the sandbox" in " ".join(err.split())
    # And a second sandbox is refused: the mark is not moved silently.
    code, out, err = in_person("forge", "repo", "sandbox", "other")
    assert code == EXIT_EXECUTION_FAILED and out == ""
    assert f"repository {NAME} is the sandbox" in " ".join(err.split())
    assert (is_sandbox(), is_sandbox("other")) == (True, False)
    assert marks() == [(True, "interactive")]


# ================================================================ (c) the mark is cleared
def test_clearing_the_mark_stops_the_assignment_at_the_plan_gate(
    db,  # noqa: F811
    checkout,  # noqa: F811
    tmp_path,
    monkeypatch,
):
    """In the middle of an assignment. The planner ran hosted; a person
    clears the mark; gate 2 queues no coder for it, hosted or local
    (decision 98: the stop does not depend on where the model is). Marked
    again by a person, the same assignment goes on."""
    models = Models(monkeypatch, planner=PLANNER_SCRIPT, coder=CODER_SCRIPT)
    team()
    register(checkout, NAME)
    mark()
    hosted(monkeypatch)
    assignment = draft(tmp_path, NAME)
    approve(assignment)
    assert run_due()[0] == EXIT_OK and status(assignment) == "plan_ready"
    said = " ".join(clear().split())
    assert "is not the sandbox any more" in said and is_sandbox() is False
    # It says what it stops, and what it can't.
    assert "Every assignment that was approved as the sandbox's is stopped" in said
    assert "a run that is going on now is refused every further read and write" in said
    assert "What a run was already sent can't be taken back" in said
    assert marks() == [(True, "interactive"), (False, "not_asked")]
    digest = shown("forge", "plan", "show", assignment)["sha256"]
    for where in (hosted, local):
        where(monkeypatch)
        code, out, err = in_person("forge", "plan", "approve", assignment, "--sha256", digest)
        assert code == EXIT_EXECUTION_FAILED and out == ""
        said = " ".join(err.split())
        assert "was approved as the sandbox's" in said
        assert "is not marked as the sandbox any more" in said and "Nothing was approved" in said
        assert status(assignment) == "plan_ready" and models.asked("coder") == []
    hosted(monkeypatch)
    mark()
    approve_plan(assignment)
    assert run_due()[0] == EXIT_OK and status(assignment) == "ready"


def test_clearing_the_mark_after_the_plan_gate_stops_the_coder_in_the_worker(
    db,  # noqa: F811
    checkout,  # noqa: F811
    tmp_path,
    monkeypatch,
):
    """Both gates were passed while the repository was the sandbox. The
    worker asks again before the run: the coder's model is asked nothing,
    no file changes, and the assignment fails with `sandbox_cleared`."""
    models = Models(monkeypatch, planner=PLANNER_SCRIPT, coder=CODER_SCRIPT)
    team()
    register(checkout, NAME)
    mark()
    hosted(monkeypatch)
    assignment = draft(tmp_path, NAME)
    approve(assignment)
    assert run_due()[0] == EXIT_OK
    approve_plan(assignment)
    before = files(checkout)
    clear()
    _code, summary, _err = run_due()
    (entry,) = summary["tasks"]
    assert (entry["agent"], entry["status"]) == ("coder", "failed")
    assert entry["error_code"] == "forge_sandbox_cleared"
    assert models.asked("coder") == [] and files(checkout) == before
    assert (checkout / "src" / "calc.py").read_text(encoding="utf-8") == CALC
    assert status(assignment) == "failed" and ("run", "sandbox_cleared") in refusals()
    assert forge_trail()[-2:] == ["forge.refused", "forge.stage.failed"]
    # Marking it again does not bring a failed assignment back.
    mark()
    assert run_due()[1]["tasks"] == [] and status(assignment) == "failed"


class ClearsDuringItsRun(ScriptedMockProvider):
    """A coder's model, and a person at another terminal: before the
    model's step number ``at`` is answered, the mark is cleared, with the
    command a person types. The run that is going on knows nothing of it."""

    def __init__(self, steps, *, at: int) -> None:
        super().__init__(list(steps))
        self.at = at
        self.said: list[str] = []

    def _next_step(self, request):
        if len(self.requests) == self.at:
            self.said.append(clear())
        return super()._next_step(request)


def test_clearing_the_mark_while_the_coder_runs_stops_its_next_call(
    db,  # noqa: F811
    checkout,  # noqa: F811
    tmp_path,
    monkeypatch,
):
    """Review M1, through the worker: the mark is cleared *while* the
    coder's run is going on, between two of the model's steps. The read
    before it answered with the file's text. Every call after it is
    refused: the model is told nothing more of the checkout (so its
    provider is sent nothing more of it), and no file is written."""
    coder = ClearsDuringItsRun(
        (
            tool_use(call("repo_read", path="src/calc.py")),
            tool_use(call("repo_read", path="src/calc.py", max_lines=5)),
            tool_use(call("repo_search", text="return")),
            tool_use(
                call(
                    "repo_write",
                    path="src/calc.py",
                    expected_sha256=content_hash(CALC),
                    content=ADDED,
                )
            ),
            final("Done."),
        ),
        # After the first read was answered, before the second is asked for.
        at=1,
    )
    models = Models(monkeypatch, planner=PLANNER_SCRIPT, coder=coder)
    team()
    register(checkout, NAME)
    mark()
    hosted(monkeypatch)
    assignment = draft(tmp_path, NAME)
    approve(assignment)
    assert run_due()[0] == EXIT_OK
    approve_plan(assignment)
    before = files(checkout)
    run_due("--agent", "coder")
    assert len(coder.said) == 1 and is_sandbox() is False
    first, *later = models.results("coder")
    assert first["text"] + "\n" == CALC
    assert len(later) == 3
    for answer in later:
        assert "is not marked as the sandbox any more" in answer["error"]["message"]
        assert "return a - b" not in json.dumps(answer)
    assert files(checkout) == before
    assert "forge.file.written" not in forge_trail()
    # A coder that could change nothing has not done the work.
    assert status(assignment) == "failed"


def test_clearing_the_mark_before_the_review_ends_the_review_without_a_verdict(
    db,  # noqa: F811
    checkout,  # noqa: F811
    tmp_path,
    monkeypatch,
):
    """A reviewer is sent the diff, which is repository text. A review
    that is refused fails nothing (decision 76): the change set that was
    written stays `ready`, with no verdict and the reason."""
    models = Models(monkeypatch, planner=PLANNER_SCRIPT, coder=CODER_SCRIPT)
    team()
    register(checkout, NAME)
    mark()
    hosted(monkeypatch)
    assignment = draft(tmp_path, NAME)
    approve(assignment)
    assert run_due()[0] == EXIT_OK
    approve_plan(assignment)
    assert run_due("--agent", "coder")[0] == EXIT_OK
    assert status(assignment) == "reviewing"
    clear()
    run_due()
    assert models.asked("reviewer") == [] and status(assignment) == "ready"
    review = review_of(assignment)
    assert (review["why_none"], review["refused"]) == ("run_refused", "sandbox_cleared")
    assert verdict_line(assignment) == (
        "  verdict:      none (the reviewer's task was not run: sandbox_cleared)"
    )


def test_marking_after_the_approval_does_not_widen_that_assignment(
    db,  # noqa: F811
    checkout,  # noqa: F811
    tmp_path,
    monkeypatch,
):
    """An approval copies what the person was shown, so that a later
    change does not widen an assignment that is under way. This one was
    approved as local-only, and stays it."""
    models = Models(monkeypatch, planner=PLANNER_SCRIPT, coder=CODER_SCRIPT)
    team()
    register(checkout, NAME)
    assignment = draft(tmp_path, NAME)
    approve(assignment)
    said = mark()
    assert "One that is already approved stays local" in said
    assert approval_of(assignment)["sandbox"] is False
    assert "not approved as the sandbox" in ok("forge", "assign", "show", assignment)
    hosted(monkeypatch)
    _code, summary, _err = run_due()
    (entry,) = summary["tasks"]
    assert entry["error_code"] == "forge_provider_not_local"
    assert models.asked("planner") == [] and status(assignment) == "failed"
    # A new assignment, approved now, is one for the sandbox.
    ok("forge", "assign", "cancel", assignment)
    second = draft(tmp_path, NAME)
    approve(second)
    assert approval_of(second)["sandbox"] is True
    assert run_due()[0] == EXIT_OK and status(second) == "plan_ready"


# ================================================================ (d) a person's command
def test_marking_asks_a_person_and_does_nothing_without_an_answer(
    db,  # noqa: F811
    checkout,  # noqa: F811
):
    team()
    register(checkout, NAME)
    # No terminal and no --yes: nothing is marked, and nothing recorded.
    code, out, err = cli("forge", "repo", "sandbox", NAME)
    assert code == EXIT_EXECUTION_FAILED and out == ""
    said = " ".join(err.split())
    assert "Nothing was changed" in said and "there is no terminal to ask on" in said
    assert "this gate needs a person at a terminal" in said and "use --yes" not in said
    # What the yes would mean was said before the question.
    assert "is then sent to that provider" in said and "Never an employer's code" in said
    assert "not VANTHOR's own repository" in said and "decision 5" in said
    assert is_sandbox() is False and marks() == []
    # --yes marks nothing, without a terminal or on one: the mark is the
    # consent to text leaving the machine, and a flag is not a person.
    for run in (cli, in_person):
        code, out, err = run("forge", "repo", "sandbox", NAME, "--yes")
        assert code == EXIT_USAGE and out == ""
        assert "this gate needs a person at a terminal" in err and "takes no --yes" in err
        assert "is then sent to that provider" not in " ".join(err.split())
        assert "[y/N]" not in err
    assert is_sandbox() is False and marks() == []
    # A terminal's "n" marks nothing either.

    class Terminal(io.StringIO):
        def isatty(self) -> bool:
            return True

    for answer, marked in (("n\n", False), ("y\n", True)):
        out_stream, err_stream = Terminal(), Terminal()
        code = main(
            ["forge", "repo", "sandbox", NAME],
            stdout=out_stream,
            stderr=err_stream,
            stdin=Terminal(answer),
        )
        assert (code == EXIT_OK) is marked
        assert is_sandbox() is marked
    assert marks() == [(True, "interactive")]
    record = next(r for r in audit() if r["type"] == "forge.repo.sandbox")
    assert record["actor"].startswith("os:") and record["data"]["repo"] == NAME
    # Said once: a second time changes and records nothing.
    assert "Nothing to change" in mark()
    assert "is not the sandbox any more" in clear() and "Nothing to change" in clear()
    assert marks() == [(True, "interactive"), (False, "not_asked")]


def test_a_yes_marks_the_registration_that_was_shown_and_no_other(
    db,  # noqa: F811
    checkout,  # noqa: F811
    tmp_path,
    monkeypatch,
):
    """Review M2 (decision 99). While the question is open, the name is
    removed and registered again for another directory. The "yes" was to
    the registration on the sheet: the store compares its revision under
    the write lock, and marks nothing."""
    team()
    register(checkout, NAME)
    elsewhere = make_checkout((tmp_path / "a-checkout-nobody-was-shown").resolve())
    asked = forge_cli._confirmed_in_person

    def meanwhile(question, stdin, err):
        if "as the sandbox" in question:
            ok("forge", "repo", "remove", NAME)
            register(elsewhere, NAME)
        return asked(question, stdin, err)

    monkeypatch.setattr(forge_cli, "_confirmed_in_person", meanwhile)
    code, out, err = in_person("forge", "repo", "sandbox", NAME)
    assert code == EXIT_EXECUTION_FAILED and out == ""
    assert "is not the one that was shown: nothing was marked" in " ".join(err.split())
    # The sheet named the first directory, and the row now names the other.
    assert str(checkout) in err and str(elsewhere) not in err
    assert shown("forge", "repo", "show", NAME)["path"] == str(elsewhere)
    assert is_sandbox() is False and marks() == []
    # Asked again, about the registration as it is now, it is marked, and
    # the record says which registration that was.
    monkeypatch.setattr(forge_cli, "_confirmed_in_person", asked)
    mark()
    record = next(r for r in audit() if r["type"] == "forge.repo.sandbox")
    assert record["data"]["revision"] == shown("forge", "repo", "show", NAME)["revision"]
    registered = [r for r in audit() if r["type"] == "forge.repo.registered"][-1]
    assert (
        record["data"]["registration_hmac_sha256"] == registered["data"]["registration_hmac_sha256"]
    )


def test_the_mark_is_shown_and_does_not_outlive_its_registration(
    db,  # noqa: F811
    checkout,  # noqa: F811
):
    team()
    register(checkout, NAME)
    assert "  sandbox:      no: an assignment here runs only with the mock" in ok(
        "forge", "repo", "show", NAME
    )
    mark()
    assert "  sandbox:      yes: " in ok("forge", "repo", "show", NAME)
    (listed,) = shown("forge", "repo", "list")["repos"]
    assert listed["sandbox"] is True
    assert "(the sandbox)" in ok("forge", "repo", "list")
    # A removed repository is nobody's sandbox, and can't be marked.
    ok("forge", "repo", "remove", NAME)
    assert is_sandbox() is False
    assert "  sandbox:      no: " in ok("forge", "repo", "show", NAME)
    for extra in ((), ("--clear",)):
        code, out, err = in_person("forge", "repo", "sandbox", NAME, *extra)
        assert code == EXIT_EXECUTION_FAILED and out == ""
        assert "not a registered repository" in " ".join(err.split())
    # Registered again, the name starts without the mark (decision 95).
    register(checkout, NAME)
    assert is_sandbox() is False
    code, _out, err = in_person("forge", "repo", "sandbox", "ghost")
    assert code == EXIT_EXECUTION_FAILED and "no repository ghost" in err
    assert marks() == [(True, "interactive")]


def test_the_mark_switches_nothing_on(
    db,  # noqa: F811
    checkout,  # noqa: F811
    tmp_path,
    monkeypatch,
):
    """`VANTHOR_FORGE_RUNS` is still the first thing asked (decision 48):
    with it off, an approval on the sandbox queues nothing."""
    Models(monkeypatch, planner=PLANNER_SCRIPT, coder=CODER_SCRIPT)
    team()
    register(checkout, NAME)
    mark()
    hosted(monkeypatch)
    monkeypatch.delenv("VANTHOR_FORGE_RUNS")
    assignment = draft(tmp_path, NAME)
    approve(assignment)
    assert status(assignment) == "approved" and shown("agents", "tasks")["tasks"] == []
    assert run_due()[1]["tasks"] == []


# ------------------------------------------------- the write boundary (Phase 2, A5)
class LosesItsTask(ScriptedMockProvider):
    """A coder whose task another worker takes over while the model thinks
    about its write: the queue's token is a new one from then on."""

    def __init__(self, script, *, path) -> None:
        super().__init__(script)
        self.path = path

    def _next_step(self, request):
        raw(
            self.path,
            "UPDATE agent_tasks SET lease_token = 'another worker' "
            "WHERE status = 'running' AND agent_id = 'coder'",
        )
        return super()._next_step(request)


@pytest.mark.parametrize(
    ("recorded", "why"),
    [
        (True, "the start of this call could not be written down"),
        (False, "its claim was lost: nothing more is read or written by it"),
    ],
    ids=["the-record-of-the-call", "the-write-itself"],
)
@pytest.mark.parametrize("service", [True, False], ids=["service", "old-wiring"])
def test_a_coder_that_lost_its_task_writes_nothing_however_its_run_was_built(
    db,  # noqa: F811
    checkout,  # noqa: F811
    tmp_path,
    monkeypatch,
    service,
    recorded,
    why,
):
    """Two places ask the database whether the task is still this worker's:
    the record of a call that may change something (ADR-0031), and the
    write of a file (ADR-0022, decision 65). Each refuses without the
    other, whatever built the run."""
    if not recorded:
        monkeypatch.setattr(effects_cli, "claimed", lambda *_: None)
    monkeypatch.setattr(turns, "TURN_SERVICE", service)
    write = call(
        "repo_write", path="src/calc.py", expected_sha256=content_hash(CALC), content=ADDED
    )
    coder = LosesItsTask((tool_use(write), final("Done.")), path=db)
    models = Models(monkeypatch, planner=PLANNER_SCRIPT, coder=coder)
    team()
    register(checkout, NAME)
    assignment = draft(tmp_path, NAME)
    approve(assignment)
    assert run_due()[0] == EXIT_OK
    approve_plan(assignment)
    before = files(checkout)
    _code, summary, _err = run_due("--agent", "coder")
    (answer,) = models.results("coder")
    assert why in answer["error"]["message"]
    assert files(checkout) == before
    assert "forge.file.written" not in forge_trail()
    (entry,) = summary["tasks"]
    assert (entry["status"], entry["recorded"]) == ("lease_lost", False)
    assert status(assignment) == "working"  # it is the other worker's now
