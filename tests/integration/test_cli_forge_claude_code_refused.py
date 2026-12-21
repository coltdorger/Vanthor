"""An agent that names the Claude Code CLI (``--provider claude_code``) is
recognized and never run.

ADR-0026 let such an agent be Forge's coder: one process of the CLI, in a
copy of the checkout. ADR-0030 switched that off because nothing confined
the process, and the bridge was then removed (its amendment of
2026-12-15). What is left, and what these tests hold on to:

* What a person stored with the word stays readable and is shown.
* Every task of such an agent is refused for good, with a name for why,
  before a model is asked and before a file of the checkout is written.
* It never falls back to a model, not even to one the worker was given.
* No setting brings it back: the path variable of the removed bridge is
  not a setting any more, and setting it changes nothing.

The coder here is given a scripted model on purpose. If a refusal were
ever skipped, that model would be asked, and the test would see it.
"""

from __future__ import annotations

import importlib
import sys
from pathlib import Path

import pytest

from tests.integration.test_cli_forge_run import (  # noqa: F401 - fixtures
    PLANNER_SCRIPT,
    Models,
    approve,
    approve_plan,
    checkout,
    cli,
    db,
    draft,
    files,
    in_person,
    in_person_ok,
    ok,
    refusals,
    run_due,
    shown,
    status,
)
from vanthor.cli.main import EXIT_OK
from vanthor.config.settings import Settings

MODEL = "claude-sonnet-4-5"


def team(model: str | None = MODEL, coder_provider: str = "claude_code") -> None:
    for tool in ("repo_list", "repo_read", "repo_search"):
        ok("policy", "allow", tool, "--yes")
    ok("agents", "create", "planner", "--yes", "--tool", "repo_list", "--tool", "repo_read")
    ok(
        "agents", "create", "coder", "--yes", "--provider", coder_provider,
        *(("--model", model) if model else ()),
    )  # fmt: skip
    ok("agents", "create", "reviewer", "--yes")


def register(root: Path, *, sandbox: bool = True) -> None:
    ok(
        "forge", "repo", "add", "sandbox", "--path", str(root), "--yes",
        "--writable", "src/**", "--writable", "tests/**",
        "--planner", "planner", "--coder", "coder", "--reviewer", "reviewer",
    )  # fmt: skip
    if sandbox:
        in_person_ok("forge", "repo", "sandbox", "sandbox")


def coder_task(summary: dict) -> dict:
    return next(task for task in summary["tasks"] if task["agent"] == "coder")


# ================================================================ the coder's stage
@pytest.mark.parametrize("configured", [False, True], ids=["no path", "the old path variable"])
def test_an_approved_assignment_never_starts_the_coder_and_asks_no_model(
    db,  # noqa: F811
    checkout,  # noqa: F811
    tmp_path,
    monkeypatch,
    configured,
):
    if configured:
        # What switched the bridge on while it existed. Nothing reads it.
        monkeypatch.setenv("VANTHOR_CLAUDE_CODE_PATH", sys.executable)
    models = Models(monkeypatch, planner=PLANNER_SCRIPT, coder=PLANNER_SCRIPT)
    team()
    register(checkout)
    before = files(checkout)
    assignment = draft(tmp_path)
    approve(assignment)
    code, _summary, err = run_due()
    assert code == EXIT_OK, err
    assert status(assignment) == "plan_ready"

    # Gate 2's sheet says what the coder is, before the yes.
    digest = shown("forge", "plan", "show", assignment)["sha256"]
    code, _out, sheet = in_person("forge", "plan", "approve", assignment, "--sha256", digest)
    assert code == EXIT_OK, sheet
    said = " ".join(sheet.split())
    assert "agent coder: names the Claude Code CLI (provider claude_code)" in said
    assert "never starts" in said and "An approval cannot enable it" in said

    code, summary, _err = run_due()
    assert code != EXIT_OK
    task = coder_task(summary)
    assert (task["status"], task["error_code"]) == ("failed", "forge_coder_process_off")
    stored = shown("agents", "task", task["task"])
    assert "ADR-0030" in stored["error_message"]
    assert "confinement" in stored["error_message"]
    assert stored["attempts"] == 1
    assert status(assignment) == "failed" and ("run", "coder_process_off") in refusals()
    # No model stood in for it, and nothing of the checkout changed.
    assert models.asked("coder") == []
    assert files(checkout) == before
    assert shown("forge", "changes", assignment)["changes"] == []
    # Final: the next pass does not try it again.
    code, summary, _err = run_due()
    assert code == EXIT_OK and summary["tasks"] == []
    assert models.asked("coder") == []


def test_on_a_repository_that_is_not_the_sandbox_no_gate_opens_for_it(
    db,  # noqa: F811
    checkout,  # noqa: F811
    tmp_path,
):
    """Decision 5 of ADR-0022, through the unchanged ``provider_refusal``:
    the word names a provider that is not on this machine."""
    team()
    register(checkout, sandbox=False)
    assignment = draft(tmp_path)
    digest = shown("forge", "assign", "show", assignment)["sha256"]
    code, _out, err = in_person("forge", "assign", "approve", assignment, "--sha256", digest)
    assert code != EXIT_OK
    assert "agent coder would use the provider claude_code" in " ".join(err.split())
    assert "Nothing was approved" in err
    assert status(assignment) == "draft"


# ================================================================ every other task
def test_an_agent_that_names_the_cli_runs_no_ordinary_task(db, monkeypatch):  # noqa: F811
    models = Models(monkeypatch, coder=PLANNER_SCRIPT)
    ok("agents", "create", "coder", "--yes", "--provider", "claude_code", "--model", MODEL)
    queued = shown("agents", "enqueue", "coder", "What is 2 + 2?")
    _code, summary, _err = run_due()
    (task,) = summary["tasks"]
    assert (task["status"], task["error_code"]) == ("failed", "forge_coder_process_only")
    stored = shown("agents", "task", queued["id"])
    assert stored["attempts"] == 1  # final: not tried again
    assert "ADR-0030" in stored["error_message"]
    assert models.asked("coder") == []


def test_a_planner_that_names_the_cli_is_not_run(
    db,  # noqa: F811
    checkout,  # noqa: F811
    tmp_path,
    monkeypatch,
):
    models = Models(monkeypatch, planner=PLANNER_SCRIPT, coder=PLANNER_SCRIPT)
    for tool in ("repo_list", "repo_read", "repo_search"):
        ok("policy", "allow", tool, "--yes")
    ok("agents", "create", "planner", "--yes", "--provider", "claude_code", "--model", MODEL)
    ok("agents", "create", "coder", "--yes", "--provider", "claude_code", "--model", MODEL)
    ok("agents", "create", "reviewer", "--yes")
    register(checkout)
    assignment = draft(tmp_path)
    approve(assignment)
    run_due()
    assert status(assignment) == "failed" and ("run", "coder_process_only") in refusals()
    assert models.asked("planner") == [] and models.asked("coder") == []


def test_the_word_is_no_provider_of_a_run(db, monkeypatch):  # noqa: F811
    monkeypatch.setenv("VANTHOR_PROVIDER", "claude_code")
    monkeypatch.setenv("VANTHOR_MODEL", MODEL)
    code, _out, err = cli("run", "What is 2 + 2?")
    assert code != EXIT_OK and "'claude_code' is not a model provider" in err
    assert "never starts" in err


# ================================================================ what is gone
def test_the_bridge_is_not_part_of_the_package():
    with pytest.raises(ModuleNotFoundError):
        importlib.import_module("vanthor.forge.coder_process")
    from vanthor.cli import forge_run
    from vanthor.memory.sqlite_forge import SQLiteForgeStore

    for name in ("run_coder", "CoderProcess", "coder_directory", "CLI_PATH"):
        assert not hasattr(forge_run, name), name
    for name in ("start_coder_process", "end_coder_process", "coder_process_runs_today"):
        assert not hasattr(SQLiteForgeStore, name), name


def test_the_old_path_variable_is_no_setting_and_breaks_nothing():
    assert "claude_code_path" not in Settings.model_fields
    settings = Settings.from_env({"VANTHOR_CLAUDE_CODE_PATH": sys.executable})
    assert not hasattr(settings, "claude_code_path")
