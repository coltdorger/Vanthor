import io
import json

import pytest

from tests.contract import fake_ollama
from tests.contract.fake_http import ScriptedHttpServer, unused_local_url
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


# ------------------------------------------------------------ provider choice
def test_run_through_ollama(monkeypatch):
    with ScriptedHttpServer() as server:
        server.enqueue(
            fake_ollama.tool_call_reply(
                {"name": "calculator", "arguments": {"operation": "multiply", "a": 25, "b": 17}}
            ),
            fake_ollama.text_reply("The result is 425."),
        )
        monkeypatch.setenv("VANTHOR_OLLAMA_BASE_URL", server.url)
        code, out, err = cli(
            "run", "Calculate 25 multiplied by 17", "--provider", "ollama", "--model", "llama3.2"
        )
        first, second = (r.json() for r in server.requests)

    assert code == EXIT_OK
    assert out.strip() == "VANTHOR: The result is 425."
    assert "provider=ollama" in err and "[MODEL] Invoking ollama provider" in err
    assert first["model"] == "llama3.2"
    assert [t["function"]["name"] for t in first["tools"]] == ["calculator"]
    # The calculator really ran, and its result went back to the model.
    assert json.loads(second["messages"][-1]["content"])["result"] == 425


def test_provider_and_model_from_environment(monkeypatch):
    with ScriptedHttpServer() as server:
        server.enqueue(fake_ollama.text_reply("Hello."))
        monkeypatch.setenv("VANTHOR_PROVIDER", "ollama")
        monkeypatch.setenv("VANTHOR_MODEL", "llama3.2")
        monkeypatch.setenv("VANTHOR_OLLAMA_BASE_URL", server.url)
        code, out, _ = cli("run", "hi", "--quiet")
    assert code == EXIT_OK and out == "VANTHOR: Hello.\n"


def test_ollama_without_a_model_is_a_usage_error():
    code, out, err = cli("run", "hi", "--provider", "ollama")
    assert code == EXIT_USAGE and out == ""
    assert "needs a model" in err and "--model" in err


def test_unreachable_ollama_fails_the_execution_cleanly(monkeypatch):
    monkeypatch.setenv("VANTHOR_OLLAMA_BASE_URL", unused_local_url())
    code, out, _ = cli("run", "hi", "--provider", "ollama", "--model", "llama3.2", "--quiet")
    assert code == EXIT_EXECUTION_FAILED
    assert "provider_error" in out and "Is Ollama running?" in out


def test_unknown_provider_flag_is_rejected():
    with pytest.raises(SystemExit) as exit_info:
        cli("run", "hi", "--provider", "skynet")
    assert exit_info.value.code == EXIT_USAGE


def test_unknown_provider_in_environment(monkeypatch):
    monkeypatch.setenv("VANTHOR_PROVIDER", "skynet")
    code, _, err = cli("run", "hi")
    assert code == EXIT_USAGE and "VANTHOR_PROVIDER" in err


def test_scenario_replaces_the_configured_provider():
    # No server is running: the scripted scenario must be what answers.
    code, _, err = cli("run", "x", "--scenario", "unknown-tool", "--provider", "ollama")
    assert code == EXIT_OK and "provider=mock" in err


def test_model_flag_applies_to_the_mock():
    code, out, _ = cli("run", "Calculate 2 plus 2", "--model", "my-mock", "--json")
    assert code == EXIT_OK and json.loads(out)["result"] == "The result is 4."


# ------------------------------------------------------------------ usage, cost, routing
def write_json(path, data) -> str:
    path.write_text(json.dumps(data), encoding="utf-8")
    return str(path)


def mock_prices(tmp_path, per_million: str) -> str:
    entry = {
        "provider": "mock",
        "model": "mock-arithmetic-1",
        "input_per_million": per_million,
        "output_per_million": per_million,
    }
    return write_json(tmp_path / "prices.json", {"currency": "USD", "prices": [entry]})


def test_json_summary_reports_usage_and_an_unknown_cost_by_default():
    _, out, _ = cli("run", "Calculate 6 times 7", "--json")
    summary = json.loads(out)

    assert (summary["provider"], summary["model"]) == ("mock", "mock-arithmetic-1")
    assert (summary["iterations"], summary["tool_calls"], summary["model_calls"]) == (2, 1, 2)
    usage = summary["usage"]
    assert usage["input_tokens"] > 0 and usage["output_tokens"] > 0
    assert usage["total_tokens"] == usage["input_tokens"] + usage["output_tokens"]
    (by_model,) = usage["by_model"]
    assert (by_model["provider"], by_model["model"], by_model["calls"]) == (
        "mock",
        "mock-arithmetic-1",
        2,
    )
    assert by_model["input_tokens"] == usage["input_tokens"]
    # No price table is configured, so the cost is unknown: null, never 0.
    assert summary["cost"]["total"] is None
    assert summary["cost"]["by_model"][0]["unknown_reason"] == "no_price"


def test_a_price_table_turns_usage_into_cost(tmp_path, monkeypatch):
    monkeypatch.setenv("VANTHOR_PRICE_TABLE", mock_prices(tmp_path, "0"))
    _, out, _ = cli("run", "Calculate 6 times 7", "--json")
    assert json.loads(out)["cost"] == {
        "currency": "USD",
        "total": "0",
        "known_subtotal": "0",
        "by_model": [
            {"provider": "mock", "model": "mock-arithmetic-1", "cost": "0", "unknown_reason": None}
        ],
    }

    code, _, err = cli("run", "Calculate 6 times 7")
    assert code == EXIT_OK and "[USAGE] 2 model call(s)" in err and "cost 0 USD" in err


def test_console_shows_which_provider_and_model_answered_and_an_unknown_cost():
    _, _, err = cli("run", "Calculate 6 times 7")
    assert "[MODEL] mock/mock-arithmetic-1 responded: tool_use" in err
    assert "cost unknown (no price for mock/mock-arithmetic-1)" in err


def test_max_cost_stops_a_run_that_costs_more(tmp_path, monkeypatch):
    monkeypatch.setenv("VANTHOR_PRICE_TABLE", mock_prices(tmp_path, "1000000"))
    monkeypatch.setenv("VANTHOR_MAX_COST", "1")
    code, out, _ = cli("run", "Calculate 6 times 7", "--json")
    summary = json.loads(out)
    assert code == EXIT_EXECUTION_FAILED
    assert (summary["state"], summary["error_code"]) == ("budget_exhausted", "max_cost")
    assert summary["model_calls"] == 1 and summary["tool_calls"] == 0


def test_cost_configuration_errors_are_usage_errors(tmp_path, monkeypatch):
    monkeypatch.setenv("VANTHOR_MAX_COST", "1")
    code, _, err = cli("run", "hi")
    assert code == EXIT_USAGE and "VANTHOR_MAX_COST needs VANTHOR_PRICE_TABLE" in err

    monkeypatch.delenv("VANTHOR_MAX_COST")
    monkeypatch.setenv("VANTHOR_PRICE_TABLE", str(tmp_path / "absent.json"))
    code, _, err = cli("run", "hi")
    assert code == EXIT_USAGE and "cannot read price table" in err


def test_router_falls_back_to_the_next_route_and_shows_it(tmp_path, monkeypatch):
    routes = {
        "routes": [
            {"name": "local", "provider": "ollama", "model": "some-model"},
            {"name": "offline", "provider": "mock"},
        ]
    }
    monkeypatch.setenv("VANTHOR_ROUTES_FILE", write_json(tmp_path / "routes.json", routes))
    monkeypatch.setenv("VANTHOR_OLLAMA_BASE_URL", unused_local_url())  # nothing listens here
    monkeypatch.setenv("VANTHOR_PRICE_TABLE", mock_prices(tmp_path, "0"))

    code, out, err = cli("run", "Calculate 6 times 7", "--provider", "router")
    assert code == EXIT_OK and out.strip() == "VANTHOR: The result is 42."
    assert "provider=router" in err
    # Both iterations try the preferred route first, then fall back, visibly.
    assert (
        err.count("[MODEL] Retrying after provider error: route 'local' (ollama/some-model)") == 2
    )
    assert err.count("[MODEL] mock/mock-arithmetic-1 responded") == 2

    _, out, _ = cli("run", "Calculate 6 times 7", "--provider", "router", "--json")
    summary = json.loads(out)
    assert (summary["provider"], summary["model"]) == ("router", "auto")
    assert [(m["provider"], m["model"]) for m in summary["usage"]["by_model"]] == [
        ("mock", "mock-arithmetic-1")
    ]
    assert summary["cost"]["total"] == "0"


def test_router_without_routes_is_a_usage_error(monkeypatch):
    monkeypatch.setenv("VANTHOR_PROVIDER", "router")
    code, _, err = cli("run", "hi")
    assert code == EXIT_USAGE and "VANTHOR_ROUTES_FILE" in err
