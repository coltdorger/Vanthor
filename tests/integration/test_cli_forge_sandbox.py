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

from tests.forge_helpers import make_checkout
from tests.integration.test_cli_forge_review import review_of, verdict_line
from tests.integration.test_cli_forge_run import (
    CALC,
    CODER_SCRIPT,
    PLANNER_SCRIPT,
    Models,
    approve,
    approve_plan,
    audit,
    checkout,  # noqa: F401 - a fixture
    cli,
    db,  # noqa: F401 - the fixture that points every command at tmp_path
    draft,
    files,
    forge_trail,
    ok,
    refusals,
    register,
    run_due,
    shown,
    status,
    team,
)
from vanthor.cli.main import EXIT_EXECUTION_FAILED, EXIT_OK, main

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
    return ok("forge", "repo", "sandbox", name, "--yes")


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
    assert marks() == [(True, "preapproved")]
    hosted(monkeypatch)
    assignment = draft(tmp_path, NAME)

    # Gate 1 says what the yes lets leave the machine, and stores it.
    digest = shown("forge", "assign", "show", assignment)["sha256"]
    code, _out, err = cli("forge", "assign", "approve", assignment, "--yes", "--sha256", digest)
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
    code, _out, err = cli("forge", "plan", "approve", assignment, "--yes", "--sha256", digest)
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
    code, out, err = cli("forge", "assign", "approve", assignment, "--yes", "--sha256", digest)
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
    code, out, err = cli("forge", "plan", "approve", assignment, "--yes", "--sha256", digest)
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
    code, _out, err = cli("forge", "assign", "approve", assignment, "--yes", "--sha256", digest)
    assert code == EXIT_EXECUTION_FAILED
    assert "repository other is not marked as the sandbox" in " ".join(err.split())
    # And a second sandbox is refused: the mark is not moved silently.
    code, out, err = cli("forge", "repo", "sandbox", "other", "--yes")
    assert code == EXIT_EXECUTION_FAILED and out == ""
    assert f"repository {NAME} is the sandbox" in " ".join(err.split())
    assert (is_sandbox(), is_sandbox("other")) == (True, False)
    assert marks() == [(True, "preapproved")]


# ================================================================ (c) the mark is cleared
def test_clearing_the_mark_before_the_plan_gate_refuses_a_hosted_coder(
    db,  # noqa: F811
    checkout,  # noqa: F811
    tmp_path,
    monkeypatch,
):
    """In the middle of an assignment. The planner ran hosted; a person
    clears the mark; gate 2 does not queue a hosted coder. With a local
    model the same assignment goes on: it is back to local-only, not
    ended."""
    models = Models(monkeypatch, planner=PLANNER_SCRIPT, coder=CODER_SCRIPT)
    team()
    register(checkout, NAME)
    mark()
    hosted(monkeypatch)
    assignment = draft(tmp_path, NAME)
    approve(assignment)
    assert run_due()[0] == EXIT_OK and status(assignment) == "plan_ready"
    said = clear()
    assert "is not the sandbox any more" in said and is_sandbox() is False
    assert marks() == [(True, "preapproved"), (False, "not_asked")]
    digest = shown("forge", "plan", "show", assignment)["sha256"]
    code, out, err = cli("forge", "plan", "approve", assignment, "--yes", "--sha256", digest)
    assert code == EXIT_EXECUTION_FAILED and out == ""
    assert f"repository {NAME} is not marked as the sandbox" in " ".join(err.split())
    assert status(assignment) == "plan_ready" and models.asked("coder") == []
    local(monkeypatch)
    code, _out, err = cli("forge", "plan", "approve", assignment, "--yes", "--sha256", digest)
    assert code == EXIT_OK, err
    assert "sandbox: no:" in " ".join(err.split())
    assert run_due()[0] == EXIT_OK and status(assignment) == "ready"


def test_clearing_the_mark_after_the_plan_gate_stops_the_coder_in_the_worker(
    db,  # noqa: F811
    checkout,  # noqa: F811
    tmp_path,
    monkeypatch,
):
    """Both gates were passed while the repository was the sandbox. The
    worker asks again before the run: the coder's model is asked nothing,
    no file changes, and the assignment fails with `provider_not_local`."""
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
    assert entry["error_code"] == "forge_provider_not_local"
    assert models.asked("coder") == [] and files(checkout) == before
    assert (checkout / "src" / "calc.py").read_text(encoding="utf-8") == CALC
    assert status(assignment) == "failed" and ("run", "provider_not_local") in refusals()
    assert forge_trail()[-2:] == ["forge.refused", "forge.stage.failed"]
    # Marking it again does not bring a failed assignment back.
    mark()
    assert run_due()[1]["tasks"] == [] and status(assignment) == "failed"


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
    assert (review["why_none"], review["refused"]) == ("run_refused", "provider_not_local")
    assert verdict_line(assignment) == (
        "  verdict:      none (the reviewer's task was not run: provider_not_local)"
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
    assert "Nothing was changed" in said and "use --yes" in said
    # What the yes would mean was said before the question.
    assert "is then sent to that provider" in said and "Never an employer's code" in said
    assert "not VANTHOR's own repository" in said and "decision 5" in said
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
        code, out, err = cli("forge", "repo", "sandbox", NAME, "--yes", *extra)
        assert code == EXIT_EXECUTION_FAILED and out == ""
        assert "not a registered repository" in " ".join(err.split())
    # Registered again, the name starts without the mark (decision 95).
    register(checkout, NAME)
    assert is_sandbox() is False
    code, _out, err = cli("forge", "repo", "sandbox", "ghost", "--yes")
    assert code == EXIT_EXECUTION_FAILED and "no repository ghost" in err
    assert marks() == [(True, "preapproved")]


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
