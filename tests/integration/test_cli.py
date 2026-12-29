import io
import json
import re
import sys

import pytest

from tests.contract import fake_anthropic, fake_ollama
from tests.contract.fake_http import ScriptedHttpServer, unused_local_url
from vanthor.cli.main import EXIT_EXECUTION_FAILED, EXIT_OK, EXIT_USAGE, main


def cli(*argv: str) -> tuple[int, str, str]:
    out, err = io.StringIO(), io.StringIO()
    code = main(list(argv), stdout=out, stderr=err)
    return code, out.getvalue(), err.getvalue()


@pytest.fixture(autouse=True)
def clean_env(monkeypatch):
    for key in list(__import__("os").environ):
        if key.startswith("VANTHOR_") or key == "ANTHROPIC_API_KEY":
            monkeypatch.delenv(key)


def test_demo_run():
    code, out, err = cli("run", "Calculate 25 multiplied by 17")
    assert code == EXIT_OK
    assert out.strip() == "VANTHOR: The result is 425."
    for tag in ["[VANTHOR]", "[MODEL]", "[AGENT] Tool requested: calculator", "[POLICY]", "[TOOL]"]:
        assert tag in err


def test_denied_tool():
    code, out, err = cli("run", "Calculate 25 multiplied by 17", "--deny-tool", "calculator")
    # The model is not shown the tool (ADR-0033), so this one does not ask for
    # it. One that asks all the same is the case "run-denied" of tests/parity.
    assert code == EXIT_OK and "425" not in out
    assert "Tool requested" not in err and "[TOOL]" not in err
    assert "granted tools=none" in err


def test_a_tool_the_workspace_does_not_grant_is_refused_and_the_model_is_told_why(monkeypatch):
    monkeypatch.setenv("VANTHOR_ALLOWED_TOOLS", ",")
    code, out, err = cli("run", "Calculate 25 multiplied by 17")
    assert code == EXIT_OK  # the execution completes; the model is told it was denied
    assert "permission_denied" in out and "425" not in out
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
    # The call that would have cost more is not made. (Before B10 it was
    # made, and the run was stopped after it: model_calls was 1.)
    assert summary["model_calls"] == 0 and summary["tool_calls"] == 0
    assert "the next model call was not made" in summary["error_message"]
    assert summary["cost"]["total"] == "0"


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


# ------------------------------------------------------------------ streaming
def without_ids(text: str) -> str:
    return re.sub(r"\b(exe|ses)_[0-9a-f]{16}\b", r"\1_ID", text)


def test_stream_shows_the_text_live_on_stderr_and_leaves_stdout_alone():
    plain_code, plain_out, plain_err = cli("run", "Calculate 25 multiplied by 17")
    code, out, err = cli("run", "Calculate 25 multiplied by 17", "--stream")

    assert code == plain_code == EXIT_OK
    assert out == plain_out == "\nVANTHOR: The result is 425.\n"
    # The only difference on stderr is the streamed line.
    extra = [line for line in without_ids(err).splitlines() if line not in without_ids(plain_err)]
    assert extra == ["[STREAM] The result is 425."]
    lines = err.splitlines()
    position = lines.index("[STREAM] The result is 425.")
    assert lines[position - 1] == "[MODEL] Invoking mock provider (iteration 2)"
    assert lines[position + 1].startswith("[MODEL] mock/mock-arithmetic-1 responded: end_turn")


def test_the_default_output_has_no_trace_of_streaming():
    _, _, err = cli("run", "Calculate 25 multiplied by 17")
    assert "[STREAM]" not in err and "stream" not in err.lower()


@pytest.mark.parametrize("objective", ["Calculate 2 plus 2", "Tell me a story"])
def test_quiet_output_is_identical_with_stream(objective):
    assert cli("run", objective, "--quiet", "--stream") == cli("run", objective, "--quiet")


def test_json_output_is_identical_with_stream():
    code, out, err = cli("run", "Calculate 6 times 7", "--json", "--stream")
    plain = json.loads(cli("run", "Calculate 6 times 7", "--json")[1])
    summary = json.loads(out)
    assert code == EXIT_OK and err == ""
    for key in ("execution_id", "session_id"):
        del summary[key], plain[key]
    assert summary == plain


def test_stream_keeps_delta_order_without_retaining_delta_text(tmp_path):
    path = tmp_path / "events.jsonl"
    cli("run", "Calculate 2 plus 2", "--quiet", "--stream", "--events-file", str(path))
    events = [json.loads(line) for line in path.read_text().splitlines()]
    assert [e["sequence"] for e in events] == list(range(len(events)))
    deltas = [e["data"] for e in events if e["type"] == "model.delta"]
    assert deltas and all("text" not in data and "iteration" in data for data in deltas)
    assert events[-1]["data"]["result"] == "The result is 4."
    assert events[-1]["type"] == "execution.completed"


def test_stream_cut_scenario_fails_when_streamed_and_recovers_when_not(tmp_path):
    path = tmp_path / "cut.jsonl"
    code, out, err = cli(
        "run", "x", "--scenario", "stream-cut", "--stream", "--events-file", str(path)
    )
    assert code == EXIT_EXECUTION_FAILED
    assert "The answer is" not in path.read_text(encoding="utf-8")
    assert "[STREAM] The answer is \n[CORE] State: running -> failed" in err
    assert "Retrying" not in err
    assert "interrupted after output had started" in out

    code, out, err = cli("run", "x", "--scenario", "stream-cut")
    assert code == EXIT_OK and "Retrying" in err
    assert out.strip() == "VANTHOR: Recovered after the stream was cut."


def test_stream_through_ollama(monkeypatch):
    call = {"name": "calculator", "arguments": {"operation": "multiply", "a": 25, "b": 17}}
    with ScriptedHttpServer() as server:
        server.enqueue(
            fake_ollama.tool_call_stream(call),
            fake_ollama.text_stream("The result", " is 425."),
        )
        monkeypatch.setenv("VANTHOR_OLLAMA_BASE_URL", server.url)
        code, out, err = cli(
            "run",
            "Calculate 25 multiplied by 17",
            "--provider",
            "ollama",
            "--model",
            "llama3.2",
            "--stream",
        )
        first, second = (r.json() for r in server.requests)

    assert code == EXIT_OK
    assert out.strip() == "VANTHOR: The result is 425."
    assert "[STREAM] The result is 425.\n" in err
    assert first["stream"] is True and second["stream"] is True
    assert json.loads(second["messages"][-1]["content"])["result"] == 425


def test_stream_through_the_router(tmp_path, monkeypatch):
    routes = tmp_path / "routes.json"
    routes.write_text(json.dumps({"routes": [{"provider": "mock"}]}))
    monkeypatch.setenv("VANTHOR_PROVIDER", "router")
    monkeypatch.setenv("VANTHOR_ROUTES_FILE", str(routes))
    code, out, err = cli("run", "Calculate 25 multiplied by 17", "--stream")
    assert code == EXIT_OK and out.strip() == "VANTHOR: The result is 425."
    assert "[STREAM] The result is 425.\n" in err
    assert "[MODEL] mock/mock-arithmetic-1 responded" in err


def test_stream_with_a_provider_that_cannot_stream_says_so(monkeypatch):
    class CompleteOnly:
        name = "complete-only"

        async def complete(self, request):
            from vanthor.gateway.mock import final

            return final("whole answer")

    monkeypatch.setattr("vanthor.cli.main.build_provider", lambda config: CompleteOnly())
    code, out, err = cli("run", "x", "--stream")
    assert code == EXIT_OK and out.strip() == "VANTHOR: whole answer"
    assert "Provider complete-only can't stream: responses will arrive whole" in err
    assert "[STREAM]" not in err
    # Nothing is said about it when streaming wasn't asked for.
    assert "can't stream" not in cli("run", "x")[2]


# ----------------------------------------------------------------- anthropic
FAKE_KEY = fake_anthropic.FAKE_API_KEY


@pytest.fixture
def anthropic_server(monkeypatch):
    """A fake Messages API, with the environment pointing the CLI at it."""
    with ScriptedHttpServer() as server:
        monkeypatch.setenv("VANTHOR_PROVIDER", "anthropic")
        monkeypatch.setenv("VANTHOR_MODEL", fake_anthropic.MODEL)
        monkeypatch.setenv("VANTHOR_ANTHROPIC_BASE_URL", server.url)
        monkeypatch.setenv("ANTHROPIC_API_KEY", FAKE_KEY)
        yield server


def _prime_calculation(server, *, streamed: bool) -> None:
    arguments = {"operation": "multiply", "a": 25, "b": 17}
    if streamed:
        server.enqueue(
            fake_anthropic.tool_call_stream("calculator", json.dumps(arguments)),
            fake_anthropic.text_stream("The result ", "is 425."),
        )
    else:
        server.enqueue(
            fake_anthropic.tool_call_reply(fake_anthropic.tool_use_block("calculator", arguments)),
            fake_anthropic.text_reply("The result is 425."),
        )


def test_run_through_anthropic(anthropic_server):
    _prime_calculation(anthropic_server, streamed=False)
    code, out, err = cli("run", "Calculate 25 multiplied by 17")
    assert code == EXIT_OK
    assert out.strip() == "VANTHOR: The result is 425."
    assert "provider=anthropic" in err
    assert f"[MODEL] anthropic/{fake_anthropic.MODEL} responded" in err
    assert "[TOOL] Execution completed." in err
    # The second request carried the real tool result back as a tool_result block.
    second = anthropic_server.requests[1].json()
    assert second["messages"][-1]["content"][0]["type"] == "tool_result"
    assert json.loads(second["messages"][-1]["content"][0]["content"])["result"] == 425
    assert FAKE_KEY not in out + err


def test_stream_through_anthropic(anthropic_server):
    _prime_calculation(anthropic_server, streamed=True)
    code, out, err = cli("run", "Calculate 25 multiplied by 17", "--stream")
    assert code == EXIT_OK
    assert out.strip() == "VANTHOR: The result is 425."
    assert "[STREAM] The result is 425." in err
    assert anthropic_server.requests[0].json()["stream"] is True


def test_anthropic_json_summary_names_the_provider_and_model(anthropic_server):
    _prime_calculation(anthropic_server, streamed=False)
    code, out, _ = cli("run", "Calculate 25 multiplied by 17", "--json")
    summary = json.loads(out)
    assert code == EXIT_OK
    assert (summary["provider"], summary["model"]) == ("anthropic", fake_anthropic.MODEL)
    assert summary["usage"]["total_tokens"] == 2 * (
        fake_anthropic.INPUT_TOKENS + fake_anthropic.OUTPUT_TOKENS
    )
    assert FAKE_KEY not in out


def test_anthropic_flag_selects_the_provider(anthropic_server, monkeypatch):
    monkeypatch.delenv("VANTHOR_PROVIDER")
    monkeypatch.delenv("VANTHOR_MODEL")
    anthropic_server.enqueue(fake_anthropic.text_reply("Hello."))
    code, out, _ = cli("run", "hi", "--provider", "anthropic", "--model", "test-model", "--quiet")
    assert (code, out.strip()) == (EXIT_OK, "VANTHOR: Hello.")
    assert anthropic_server.last_request.json()["model"] == "test-model"


def test_anthropic_without_a_key_is_a_usage_error(anthropic_server, monkeypatch):
    monkeypatch.delenv("ANTHROPIC_API_KEY")
    code, out, err = cli("run", "hi")
    assert code == EXIT_USAGE and out == ""
    assert "ANTHROPIC_API_KEY" in err
    assert anthropic_server.requests == []


def test_anthropic_without_a_model_is_a_usage_error(anthropic_server, monkeypatch):
    monkeypatch.delenv("VANTHOR_MODEL")
    code, _, err = cli("run", "hi")
    assert code == EXIT_USAGE and "VANTHOR_MODEL" in err


def test_anthropic_without_the_sdk_is_a_usage_error_with_install_advice(
    anthropic_server, monkeypatch
):
    monkeypatch.setitem(sys.modules, "anthropic", None)
    code, _, err = cli("run", "hi")
    assert code == EXIT_USAGE
    assert "uv sync --extra anthropic" in err and "vanthor[anthropic]" in err


def test_a_rejected_key_fails_the_run_without_printing_the_key(anthropic_server, tmp_path):
    anthropic_server.enqueue(fake_anthropic.error_reply(401, f"invalid key {FAKE_KEY}"))
    events_file = tmp_path / "events.jsonl"
    code, out, err = cli("run", "hi", "--events-file", str(events_file))
    assert code == EXIT_EXECUTION_FAILED
    assert "HTTP 401" in out and "check ANTHROPIC_API_KEY" in out
    assert len(anthropic_server.requests) == 1  # a bad key is not retried
    assert FAKE_KEY not in out + err + events_file.read_text(encoding="utf-8")


def test_an_overloaded_api_is_retried_once_by_the_runtime(anthropic_server):
    anthropic_server.enqueue(
        fake_anthropic.error_reply(529, "Overloaded"), fake_anthropic.text_reply("Recovered.")
    )
    code, out, err = cli("run", "hi")
    assert (code, out.strip()) == (EXIT_OK, "VANTHOR: Recovered.")
    # One retry, made by the runtime and visible in the log. The SDK made none.
    assert err.count("[MODEL] Retrying after provider error: anthropic returned HTTP 529") == 1
    assert len(anthropic_server.requests) == 2


def test_router_falls_back_from_ollama_to_anthropic(anthropic_server, tmp_path, monkeypatch):
    routes = tmp_path / "routes.json"
    routes.write_text(
        json.dumps(
            {
                "routes": [
                    {"name": "local", "provider": "ollama", "model": "llama3.2"},
                    {"name": "hosted", "provider": "anthropic", "model": fake_anthropic.MODEL},
                ]
            }
        ),
        encoding="utf-8",
    )
    monkeypatch.setenv("VANTHOR_PROVIDER", "router")
    monkeypatch.setenv("VANTHOR_ROUTES_FILE", str(routes))
    monkeypatch.setenv("VANTHOR_OLLAMA_BASE_URL", unused_local_url())
    anthropic_server.enqueue(fake_anthropic.text_reply("From the hosted route."))
    code, out, err = cli("run", "hi")
    assert (code, out.strip()) == (EXIT_OK, "VANTHOR: From the hosted route.")
    assert "route 'local'" in err
    assert f"anthropic/{fake_anthropic.MODEL} responded" in err
