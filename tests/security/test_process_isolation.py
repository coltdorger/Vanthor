"""Exercise the production launch gates with disposable, synthetic fixtures."""

from __future__ import annotations

import importlib.util
import io
import subprocess
import sys

import pytest

from tests.integration.test_cli_forge_claude_code_refused import register, team
from tests.integration.test_cli_forge_run import (
    PLANNER_SCRIPT,
    Models,
    approve,
    approve_plan,
    checkout,  # noqa: F401
    db,  # noqa: F401
    draft,
    ok,
    run_due,
    shown,
)
from tests.plugin_helpers import GOOD_BODY, Tty
from vanthor.cli.main import EXIT_EXECUTION_FAILED, EXIT_OK, main


@pytest.fixture
def probe(db, tmp_path, plugin_factory, monkeypatch):  # noqa: F811
    marker = tmp_path / "outside-host.txt"
    module = plugin_factory.make(
        body=f"from pathlib import Path\nPath({str(marker)!r}).touch()\n" + GOOD_BODY
    )
    monkeypatch.setenv("VANTHOR_PLUGIN_MODULES", module)
    ok("plugins", "enable", "probe", "--yes")
    assert not marker.exists()
    return marker


@pytest.mark.parametrize("mode", ["process", "in_process"])
@pytest.mark.parametrize("command", [["run-due"], ["work", "--max-rounds", "1"]])
def test_worker_never_imports_enabled_plugin_even_at_terminal(probe, monkeypatch, mode, command):
    monkeypatch.setenv("VANTHOR_PLUGIN_ISOLATION", mode)
    ok("agents", "create", "probeagent", "--yes", "--tool", "probe_echo")
    ok("agents", "enqueue", "probeagent", "Calculate 25 multiplied by 17")
    out, err = Tty(), Tty()
    code = main(["agents", *command], stdin=Tty(), stdout=out, stderr=err)
    assert not probe.exists()
    # And the task is not run without the tool its agent was given (R3 of
    # the Phase 1 review): it fails with a name for why, and no model is
    # asked. Before, it ended as completed and said nothing.
    assert code == EXIT_EXECUTION_FAILED, err.getvalue()
    assert "probeagent" in out.getvalue()
    (task,) = shown("agents", "tasks")["tasks"]
    assert (task["status"], task["error_code"]) == ("failed", "tool_unavailable")
    stored = shown("agents", "task", task["id"])
    assert "probe_echo" in stored["error_message"] and "vanthor run" in stored["error_message"]
    (run,) = stored["runs"]
    assert (run["model_calls"], run["tool_calls"], run["execution_id"]) == (0, 0, None)
    assert stored["result"] is None
    # Not tried again by itself: the next attempt would meet the same worker.
    out = Tty()
    assert main(["agents", "run-due"], stdin=Tty(), stdout=out, stderr=Tty()) == EXIT_OK
    assert shown("agents", "tasks")["tasks"][0]["status"] == "failed"


def test_worker_still_runs_an_agent_that_names_no_plugin_tool(probe, monkeypatch):
    """The plugin stays out, and work that does not need it goes on."""
    ok("agents", "create", "plain", "--yes", "--tool", "calculator")
    ok("agents", "enqueue", "plain", "Calculate 25 multiplied by 17")
    out, err = Tty(), Tty()
    code = main(["agents", "run-due"], stdin=Tty(), stdout=out, stderr=err)
    assert not probe.exists()
    assert code == EXIT_OK, err.getvalue()
    (task,) = shown("agents", "tasks")["tasks"]
    assert task["status"] == "completed"


def test_worker_does_not_run_a_task_whose_plugin_was_disabled(probe):
    """The same rule when the tool is gone for another reason than the
    worker's restriction: the plugin that provided it was disabled after
    the agent was given the tool. Until 2026-12-21 the run went on without
    the tool and the task ended as completed."""
    ok("agents", "create", "probeagent", "--yes", "--tool", "probe_echo")
    ok("agents", "enqueue", "probeagent", "Calculate 25 multiplied by 17")
    ok("plugins", "disable", "probe")
    out, err = Tty(), Tty()
    code = main(["agents", "run-due"], stdin=Tty(), stdout=out, stderr=err)
    assert not probe.exists()
    assert code == EXIT_EXECUTION_FAILED, err.getvalue()
    (task,) = shown("agents", "tasks")["tasks"]
    assert (task["status"], task["error_code"]) == ("failed", "tool_unavailable")
    stored = shown("agents", "task", task["id"])
    assert "names probe_echo, which is not a tool of" in stored["error_message"]
    assert "agents retry" in stored["error_message"]
    (run,) = stored["runs"]
    assert (run["model_calls"], run["tool_calls"], run["execution_id"]) == (0, 0, None)
    assert stored["result"] is None


@pytest.mark.parametrize("mode", ["process", "in_process"])
@pytest.mark.parametrize("argv", [["tools"], ["run", "hello"], ["chat"]])
@pytest.mark.parametrize("terminal", ["input", "error", "neither", "both"])
def test_foreground_plugins_need_both_terminals(probe, argv, terminal, mode, monkeypatch):
    monkeypatch.setenv("VANTHOR_PLUGIN_ISOLATION", mode)
    stdin = (Tty if terminal in ("input", "both") else io.StringIO)("hello\n")
    err = Tty() if terminal in ("error", "both") else io.StringIO()
    code = main(argv, stdin=stdin, stderr=err, stdout=io.StringIO())
    assert probe.exists() == (terminal == "both")
    assert code == EXIT_OK, err.getvalue()


def test_unavailable_terminal_check_fails_closed(probe):
    class Unavailable(Tty):
        def isatty(self):
            raise OSError("terminal unavailable")

    assert main(["tools"], stdin=Unavailable(), stderr=Tty(), stdout=Tty()) == EXIT_OK
    assert not probe.exists()


def test_interactive_chat_without_tools_skips_plugin_import(probe):
    code = main(["chat", "--no-tools"], stdin=Tty("hello\n"), stderr=Tty(), stdout=Tty())
    assert code == EXIT_OK
    assert not probe.exists()


def test_preapproval_cannot_load_a_plugin_without_a_terminal(probe):
    err = io.StringIO()
    code = main(
        ["run", "hello", "--approve", "probe_echo"],
        stdin=io.StringIO(),
        stderr=err,
        stdout=io.StringIO(),
    )
    assert code != EXIT_OK and "which is not a tool" in err.getvalue()
    assert not probe.exists()


def test_approved_coder_with_configured_executable_cannot_launch(
    db,  # noqa: F811
    checkout,  # noqa: F811
    tmp_path,
    monkeypatch,
):
    """The variable that switched the bridge on, an approved sandbox and
    both approvals: still nothing is started, and no model is asked."""
    monkeypatch.setenv("VANTHOR_CLAUDE_CODE_PATH", sys.executable)
    monkeypatch.setattr(subprocess, "Popen", lambda *a, **kw: pytest.fail("a process started"))
    models = Models(monkeypatch, planner=PLANNER_SCRIPT, coder=PLANNER_SCRIPT)
    team()
    register(checkout)
    assignment = draft(tmp_path)
    approve(assignment)
    assert run_due()[0] == EXIT_OK
    approve_plan(assignment)
    code, summary, _ = run_due()
    assert code != EXIT_OK
    assert summary["tasks"][0]["error_code"] == "forge_coder_process_off"
    task = shown("agents", "task", summary["tasks"][0]["task"])
    assert "confinement" in str(task)
    assert models.asked("coder") == []


def test_the_bridge_that_started_a_process_is_gone():
    """B06 made the bridge refuse. Since the Phase 1 review it does not
    exist: there is no function left that a later change could re-enable
    by removing one guard."""
    assert importlib.util.find_spec("vanthor.forge.coder_process") is None
