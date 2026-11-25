import io
import json

import pytest

from vanthor.cli.main import EXIT_EXECUTION_FAILED, EXIT_OK, EXIT_USAGE, main


def cli(*argv: str) -> tuple[int, str, str]:
    out, err = io.StringIO(), io.StringIO()
    code = main(list(argv), stdout=out, stderr=err)
    return code, out.getvalue(), err.getvalue()


@pytest.fixture(autouse=True)
def clean_env(monkeypatch):
    for key in list(__import__("os").environ):
        if key.startswith("VANTHOR_"):
            monkeypatch.delenv(key)


def test_demo_run():
    code, out, err = cli("run", "Calculate 25 multiplied by 17")
    assert code == EXIT_OK
    assert out.strip() == "VANTHOR: The result is 425."
    for tag in ["[VANTHOR]", "[MODEL]", "[AGENT] Tool requested: calculator", "[POLICY]", "[TOOL]"]:
        assert tag in err


def test_denied_tool():
    code, out, err = cli("run", "Calculate 25 multiplied by 17", "--deny-tool", "calculator")
    assert code == EXIT_OK  # the execution completes; the model is told it was denied
    assert "permission_denied" in out
    assert "[POLICY] Denied" in err


def test_unknown_tool_scenario():
    code, _, err = cli("run", "x", "--scenario", "unknown-tool")
    assert code == EXIT_OK
    assert "Rejected (unknown_tool)" in err


def test_invalid_args_scenario():
    _, _, err = cli("run", "x", "--scenario", "invalid-args")
    assert "Rejected (invalid_arguments)" in err


def test_runaway_scenario_hits_iteration_limit():
    code, out, err = cli("run", "x", "--scenario", "runaway", "--max-iterations", "3")
    assert code == EXIT_EXECUTION_FAILED
    assert "budget_exhausted" in out
    assert "[LIMIT] max_iterations reached" in err


def test_provider_error_scenario():
    code, out, _ = cli("run", "x", "--scenario", "provider-error")
    assert code == EXIT_EXECUTION_FAILED
    assert "provider_error" in out


def test_flaky_provider_scenario_recovers():
    code, _, err = cli("run", "x", "--scenario", "flaky-provider")
    assert code == EXIT_OK and "Retrying" in err


def test_json_output():
    code, out, err = cli("run", "Calculate 6 times 7", "--json")
    summary = json.loads(out)
    assert code == EXIT_OK and summary["state"] == "completed"
    assert summary["result"] == "The result is 42."
    assert err == ""


def test_quiet_output():
    _, out, err = cli("run", "Calculate 2 plus 2", "--quiet")
    # Exact match: scripts and CI compare this output byte for byte.
    assert out == "VANTHOR: The result is 4.\n" and err == ""


def test_events_file(tmp_path):
    path = tmp_path / "events.jsonl"
    cli("run", "Calculate 2 plus 2", "--quiet", "--events-file", str(path))
    events = [json.loads(line) for line in path.read_text().splitlines()]
    assert events[0]["type"] == "execution.created"
    assert events[-1]["type"] == "execution.completed"


def test_tools_command():
    code, out, _ = cli("tools")
    assert code == EXIT_OK and "calculator" in out and "granted" in out


def test_invalid_environment(monkeypatch):
    monkeypatch.setenv("VANTHOR_MAX_ITERATIONS", "zero")
    code, _, err = cli("run", "x")
    assert code == EXIT_USAGE and "VANTHOR_MAX_ITERATIONS" in err


def test_invalid_override():
    code, _, err = cli("run", "x", "--max-iterations", "0")
    assert code == EXIT_USAGE and "invalid option" in err
