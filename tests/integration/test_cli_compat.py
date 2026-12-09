"""An OpenAI-compatible endpoint through the command line (ADR-0024, slice 1).

``vanthor run`` with ``VANTHOR_PROVIDER=compat_NAME`` against a fake server
in this process: the endpoints file, the key by the name of its variable,
streaming, a chain with an endpoint as a route, and what a person is shown
when something is missing. Nothing leaves 127.0.0.1.
"""

from __future__ import annotations

import io
import json
import os
from collections.abc import Iterator
from pathlib import Path

import pytest

from tests.contract import fake_openai as wire
from tests.contract.fake_http import ScriptedHttpServer, json_reply
from vanthor.cli.main import EXIT_OK, EXIT_USAGE, main

KEY = wire.FAKE_API_KEY
CALC = {"operation": "multiply", "a": 6, "b": 7}
RUN = ("run", "Calculate 6 times 7")


def cli(*argv: str) -> tuple[int, str, str]:
    out, err = io.StringIO(), io.StringIO()
    code = main(list(argv), stdout=out, stderr=err, stdin=io.StringIO())
    return code, out.getvalue(), err.getvalue()


@pytest.fixture
def server() -> Iterator[ScriptedHttpServer]:
    with ScriptedHttpServer() as started:
        yield started


@pytest.fixture
def endpoint(monkeypatch, tmp_path: Path, server: ScriptedHttpServer) -> Path:
    """An endpoints file that names the fake server, and a clean environment."""
    for key in list(os.environ):
        if key.startswith("VANTHOR_") or key == "ANTHROPIC_API_KEY":
            monkeypatch.delenv(key)
    path = tmp_path / "endpoints.json"
    path.write_text(
        json.dumps(
            {
                "endpoints": [
                    {
                        "name": "fake",
                        "base_url": f"{server.url}/api/v1",
                        "key_env": "VANTHOR_FAKE_API_KEY",
                    },
                    {"name": "whole", "base_url": f"{server.url}/v1", "stream": False},
                ]
            }
        ),
        encoding="utf-8",
    )
    monkeypatch.setenv("VANTHOR_ENDPOINTS_FILE", str(path))
    monkeypatch.setenv("VANTHOR_DATA_DIR", str(tmp_path / "data"))
    monkeypatch.setenv("VANTHOR_PROVIDER", "compat_fake")
    monkeypatch.setenv("VANTHOR_MODEL", "some/model-1")
    monkeypatch.chdir(tmp_path)
    return path


def workflow(server: ScriptedHttpServer, *, stream: bool) -> None:
    if stream:
        text = json.dumps(CALC)
        server.enqueue(
            wire.tool_call_stream("calculator", text[:8], text[8:], call_id="call_1"),
            wire.text_stream("The result ", "is 42."),
        )
    else:
        server.enqueue(
            wire.tool_call_reply(wire.tool_call("calculator", CALC, "call_1")),
            wire.text_reply("The result is 42."),
        )


@pytest.mark.parametrize("stream", [False, True])
def test_a_run_against_an_endpoint_calls_a_tool_and_answers(endpoint, server, monkeypatch, stream):
    monkeypatch.setenv("VANTHOR_FAKE_API_KEY", KEY)
    workflow(server, stream=stream)
    code, out, err = cli(*RUN, *(["--stream"] if stream else []))
    assert code == EXIT_OK, err
    assert "The result is 42." in out
    assert KEY not in out and KEY not in err
    first, second = server.requests
    assert first.path == "/api/v1/chat/completions"
    assert first.headers["authorization"] == f"Bearer {KEY}"
    assert first.json()["stream"] is stream and first.json()["model"] == "some/model-1"
    # The tool's result went back as a tool message, paired by ID.
    (result,) = [m for m in second.json()["messages"] if m["role"] == "tool"]
    assert result["tool_call_id"] == "call_1" and json.loads(result["content"])["result"] == 42


def test_a_typed_run_may_take_the_key_from_dot_env_and_stores_it_nowhere(
    endpoint, server, tmp_path
):
    (tmp_path / ".env").write_text(f"VANTHOR_FAKE_API_KEY={KEY}\n", encoding="utf-8")
    # The host sends the key back in an error, to see where it could end up.
    server.enqueue(json_reply({"error": {"message": f"Incorrect API key provided: {KEY}"}}, 401))
    events = tmp_path / "events.jsonl"
    code, out, err = cli(*RUN, "--events-file", str(events), "--save")
    assert code != EXIT_OK
    assert server.last_request.headers["authorization"] == f"Bearer {KEY}"
    assert "HTTP 401" in err and "[redacted]" in err
    assert KEY not in out and KEY not in err
    assert KEY not in events.read_text(encoding="utf-8")
    assert "VANTHOR_FAKE_API_KEY" not in os.environ
    for stored in (tmp_path / "data").rglob("*"):
        if stored.is_file():
            assert KEY.encode() not in stored.read_bytes(), stored


def test_a_missing_key_names_the_variable_and_sends_nothing(endpoint, server):
    code, _, err = cli(*RUN)
    assert code == EXIT_USAGE
    assert "VANTHOR_FAKE_API_KEY" in err and "compat_fake" in err
    assert server.requests == []


def test_an_endpoint_that_is_not_in_the_file_does_not_exist(endpoint, server, monkeypatch):
    monkeypatch.setenv("VANTHOR_PROVIDER", "compat_fkae")
    code, _, err = cli(*RUN)
    assert code == EXIT_USAGE and "compat_fake, compat_whole" in err
    monkeypatch.delenv("VANTHOR_ENDPOINTS_FILE")
    code, _, err = cli(*RUN)
    assert code == EXIT_USAGE and "VANTHOR_ENDPOINTS_FILE" in err
    assert server.requests == []


def test_an_endpoints_file_with_a_key_in_it_stops_the_run_without_showing_the_key(endpoint, server):
    data = json.loads(endpoint.read_text(encoding="utf-8"))
    data["endpoints"][0]["api_key"] = KEY
    endpoint.write_text(json.dumps(data), encoding="utf-8")
    code, out, err = cli(*RUN)
    assert code == EXIT_USAGE and "never does" in err
    assert KEY not in err and KEY not in out and server.requests == []


def test_the_default_provider_is_still_the_mock(endpoint, server, monkeypatch):
    # An endpoints file is set, and a key. Without VANTHOR_PROVIDER nothing is sent.
    monkeypatch.delenv("VANTHOR_PROVIDER")
    monkeypatch.delenv("VANTHOR_MODEL")
    monkeypatch.setenv("VANTHOR_FAKE_API_KEY", KEY)
    code, out, err = cli(*RUN)
    assert code == EXIT_OK, err
    assert "42" in out and server.requests == []


def test_an_endpoint_is_a_route_of_a_chain_and_the_ledger_says_which(
    endpoint, server, monkeypatch, tmp_path
):
    routes = tmp_path / "routes.json"
    routes.write_text(
        json.dumps(
            {
                "chains": {
                    "chat": [
                        {"name": "fast", "provider": "compat_fake", "model": "small-1"},
                        {"name": "backup", "provider": "compat_whole", "model": "small-2"},
                    ]
                }
            }
        ),
        encoding="utf-8",
    )
    prices = tmp_path / "prices.json"
    prices.write_text(
        json.dumps(
            {
                "currency": "USD",
                "prices": [
                    {
                        "provider": "compat_fake",
                        "model": "small-1",
                        "input_per_million": 1,
                        "output_per_million": 2,
                    },
                    {
                        "provider": "compat_whole",
                        "model": "small-2",
                        "input_per_million": 1,
                        "output_per_million": 2,
                    },
                ],
            }
        ),
        encoding="utf-8",
    )
    monkeypatch.setenv("VANTHOR_ROUTES_FILE", str(routes))
    monkeypatch.setenv("VANTHOR_PRICE_TABLE", str(prices))
    monkeypatch.setenv("VANTHOR_PROVIDER", "route_chat")
    monkeypatch.setenv("VANTHOR_RECORD_USAGE", "true")
    monkeypatch.setenv("VANTHOR_FAKE_API_KEY", KEY)
    monkeypatch.delenv("VANTHOR_MODEL")
    # The first route is down (503, retryable): the backup answers, whole.
    server.enqueue(wire.error_reply(503), wire.text_reply("from the backup"))
    code, out, err = cli("run", "hello", "--stream", "--json")
    assert code == EXIT_OK, err
    report = json.loads(out)
    assert report["result"] == "from the backup"
    first, second = server.requests
    assert (first.path, first.json()["model"]) == ("/api/v1/chat/completions", "small-1")
    assert (second.path, second.json()["model"]) == ("/v1/chat/completions", "small-2")
    # The backup names no key variable: it is sent none.
    assert "authorization" in first.headers and "authorization" not in second.headers
    code, out, _ = cli("usage", "--by", "route")
    assert code == EXIT_OK and "chat/backup" in out
    # 21 in and 7 out at 1 and 2 per million.
    code, out, _ = cli("usage", "--by", "model")
    assert "compat_whole/small-2" in out and "0.000035" in out
