"""What the OpenAI-compatible adapter must never become (ADR-0024, section 4, slice 1).

* **It follows no redirect and reads no proxy variable**: it is written on
  ``http.client``, and neither ``urllib.request`` nor a provider's SDK is
  imported by it or by its transport. The one proxy it uses is one an
  endpoint of the endpoints file names (decision 72).
* **Every endpoint is hosted for decision 5 of ADR-0022**, also one at a
  loopback address: ``provider_refusal`` was not touched, and an unknown
  provider name is hosted because it is not one of the two that are local.
* **A key is in one header and in nothing a person or a file is shown**: not
  in an error, an event, a ``repr`` or a stored line, also when the host
  itself sends the key back.
* **A key is read in one function, in ``cli/``**, and ``.env`` only where a
  person typed the command. The worker reads the environment only.
* **There is no default address**, and the default provider is the mock.
"""

from __future__ import annotations

import ast
import json
from collections.abc import Iterator
from pathlib import Path

import pytest
from pydantic import SecretStr

from tests.conftest import Harness, run
from tests.contract import fake_openai as wire
from tests.contract.fake_http import Reply, ScriptedHttpServer, json_reply
from tests.forge_helpers import FORGE_SCOPE
from tests.security.test_forge_run_gate import _claimed_planner, _marked, settings_for
from vanthor.cli import forge_run
from vanthor.cli import secrets as secrets_cli
from vanthor.config.settings import Settings
from vanthor.core.errors import ConfigurationError, VanthorError
from vanthor.core.messages import Message
from vanthor.gateway import anthropic as anthropic_adapter
from vanthor.gateway import openai_compat
from vanthor.gateway.factory import ProviderConfig
from vanthor.gateway.openai_compat import (
    KEY_ENV_PATTERN,
    Endpoint,
    StreamingOpenAICompatProvider,
    load_endpoints,
)
from vanthor.gateway.provider import ModelRequest
from vanthor.gateway.streaming import collect_stream
from vanthor.runtime.state import ExecutionState
from vanthor.security.secrets import harness_tokens, redactor, reserved_variable

SRC = Path(__file__).resolve().parents[2] / "src" / "vanthor"
KEY = wire.FAKE_API_KEY
ADAPTER = ("gateway/openai_compat.py", "gateway/transport.py")
REQUEST = ModelRequest(model="some/model-1", messages=(Message.user("hi"),))


@pytest.fixture
def server() -> Iterator[ScriptedHttpServer]:
    with ScriptedHttpServer() as started:
        yield started


def tree_of(relative: str) -> ast.Module:
    return ast.parse((SRC / relative).read_text(encoding="utf-8"))


def imports_of(relative: str) -> set[str]:
    """Every module a file imports, anywhere in it, as dotted names."""
    names: set[str] = set()
    for node in ast.walk(tree_of(relative)):
        if isinstance(node, ast.Import):
            names |= {alias.name for alias in node.names}
        elif isinstance(node, ast.ImportFrom) and node.module and node.level == 0:
            names.add(node.module)
            names |= {f"{node.module}.{alias.name}" for alias in node.names}
    return names


def function(tree: ast.Module, name: str) -> ast.FunctionDef:
    (found,) = [
        node for node in ast.walk(tree) if isinstance(node, ast.FunctionDef) and node.name == name
    ]
    return found


# ============================================================ the transport
def test_the_adapter_imports_no_urllib_request_and_no_sdk():
    for relative in ADAPTER:
        imported = imports_of(relative)
        tops = {name.split(".")[0] for name in imported}
        # urllib.request follows redirects and reads proxy variables.
        assert not {name for name in imported if name.startswith("urllib.request")}, relative
        assert "urllib" not in imported, relative  # `import urllib` and then `.request`
        assert not tops & {"openai", "httpx", "requests", "aiohttp", "urllib3", "anthropic"}
        assert not tops & {"subprocess", "pickle", "os", "shutil", "importlib"}, relative
        source = (SRC / relative).read_text(encoding="utf-8")
        for word in ("urlopen", "getproxies", "eval(", "exec("):
            assert word not in source, (relative, word)
        # A tunnel is opened in one place: through the proxy an endpoint of
        # the endpoints file names (ADR-0024, decision 72), never one taken
        # from a variable. Anywhere else it is a proxy nobody chose.
        expected = 1 if relative == "gateway/openai_compat.py" else 0
        assert source.count("set_tunnel(") == expected, (relative, "set_tunnel")
    # Not vacuous: http.client is what it is written on, and urlsplit is the
    # one thing taken from urllib (it parses, it opens nothing).
    assert "http.client" in imports_of("gateway/openai_compat.py")
    assert {n for n in imports_of("gateway/openai_compat.py") if n.startswith("urllib")} == {
        "urllib.parse",
        "urllib.parse.urlsplit",
    }


def test_a_proxy_variable_reroutes_nothing_and_a_redirect_is_not_followed(server, monkeypatch):
    with ScriptedHttpServer() as elsewhere:
        for name in ("HTTP_PROXY", "http_proxy", "HTTPS_PROXY", "ALL_PROXY"):
            monkeypatch.setenv(name, elsewhere.url)
        monkeypatch.delenv("NO_PROXY", raising=False)
        monkeypatch.delenv("no_proxy", raising=False)
        server.enqueue(
            Reply(status=307, headers={"Location": f"{elsewhere.url}/v1/chat/completions"}),
            wire.text_reply("straight to the host that was named"),
        )
        refused = Harness(provider_for(server)).run("hello")
        assert refused.state is ExecutionState.FAILED and "HTTP 307" in (
            refused.error_message or ""
        )
        answered = Harness(provider_for(server)).run("hello")
        assert answered.result == "straight to the host that was named"
        # Neither the proxy variable nor the Location header sent anything there.
        assert elsewhere.requests == [] and len(server.requests) == 2


# ====================================================== decision 5 of ADR-0022
def test_every_endpoint_is_hosted_for_decision_5_also_one_on_this_machine(tmp_path):
    db, store, assignment, claim = _claimed_planner(tmp_path)
    endpoints = tmp_path / "endpoints.json"
    endpoints.write_text(
        json.dumps(
            {
                "endpoints": [
                    {"name": "box", "base_url": "http://127.0.0.1:8080/v1"},
                    {"name": "hosted", "base_url": "https://example.test/v1"},
                ]
            }
        ),
        encoding="utf-8",
    )
    stored = store.get_repo(FORGE_SCOPE, "sandbox")
    assert stored is not None and assignment.approval is not None
    on = {"VANTHOR_FORGE_RUNS": "1", "VANTHOR_ENDPOINTS_FILE": str(endpoints)}

    def refusal(settings, provider: str | None, repo, approval) -> str:
        agent = claim.agent.model_copy(
            update={"config": claim.agent.config.model_copy(update={"provider": provider})}
        )
        return forge_run.provider_refusal(settings, agent, repo, approval)

    cases = [
        (settings_for(db, **on), "compat_box"),
        (settings_for(db, **on), "compat_hosted"),
        (settings_for(db, VANTHOR_PROVIDER="compat_box", VANTHOR_MODEL="m", **on), None),
        # A name nobody knows at all is hosted too: local is said, never assumed.
        (settings_for(db, **on), "something_new"),
        (settings_for(db, **on), "bedrock"),
    ]
    for settings, provider in cases:
        for approval in (assignment.approval, None):
            why = refusal(settings, provider, stored, approval)
            assert "decision 5" in why and "is not marked as the sandbox" in why, provider
        # The sandbox, approved as the sandbox: allowed, as every provider is there.
        repo, approval = _marked(stored, assignment.approval, now=True, approved=True)
        assert refusal(settings, provider, repo, approval) == ""
    assert refusal(settings_for(db, **on), "mock", stored, assignment.approval) == ""


def test_provider_refusal_has_no_branch_for_an_endpoint():
    """Decision 6 (a loopback endpoint counts as local) is the founder's and
    is not confirmed. The function changes only in a commit that names it."""
    body = function(tree_of("cli/forge_run.py"), "provider_refusal").body[1:]
    code = "\n".join(ast.unparse(node) for node in body)
    assert "compat" not in code and "endpoint" not in code
    literals = {
        node.value
        for node in ast.walk(ast.parse(code))
        if isinstance(node, ast.Constant) and isinstance(node.value, str)
    }
    assert {"mock", "ollama"} <= literals


def test_this_machine_is_spelled_the_same_three_ways_everywhere():
    # gateway/ can't import cli/, so the adapter has its own constant. This
    # holds it to the one decision 64 is enforced with.
    assert openai_compat.LOOPBACK_HOSTS == forge_run.LOCAL_HOSTS
    assert openai_compat.LOOPBACK_HOSTS == anthropic_adapter._LOOPBACK_HOSTS
    assert {"127.0.0.1", "localhost", "::1"} == openai_compat.LOOPBACK_HOSTS


# ===================================================================== the key
def provider_for(server: ScriptedHttpServer) -> StreamingOpenAICompatProvider:
    return StreamingOpenAICompatProvider(
        name="fake", base_url=f"{server.url}/v1", api_key=SecretStr(KEY), timeout_seconds=5
    )


@pytest.mark.parametrize("stream", [False, True])
def test_the_key_appears_in_no_output_of_a_failing_call(server, stream):
    """The host sends the key back in every way it can: in the error of a
    status, in a 200 body, in a stream."""
    echoes = [
        json_reply({"error": {"message": f"Incorrect API key provided: {KEY}"}}, 401),
        json_reply({"error": {"message": f"quota for {KEY}", "code": 429}}, 429),
        json_reply({"error": f"Bearer {KEY} is not allowed"}, 403),
        json_reply({"error": {"message": f"upstream said {KEY}", "code": "x"}}),
        wire.sse_reply(wire.chunk({"content": "a"}), {"error": {"message": f"died {KEY}"}}),
        wire.text_reply("x", finish_reason=f"reason-{KEY}"),
        # A body that can't be read at all, and one that can't be mapped.
        Reply(status=200, body=f"<html>{KEY}</html>".encode(), content_type="application/json"),
        wire.tool_call_reply(wire.tool_call("calculator", f"{{not json {KEY}")),
        wire.sse_reply(wire.chunk({"content": "a"}), f"{{not json {KEY}"),
        Reply(status=400, body=f"<html>{KEY}</html>".encode(), content_type="text/html"),
    ]
    for reply in echoes:
        server._server.replies.clear()
        server.enqueue(reply, reply)
        harness = Harness(provider_for(server), stream=stream)
        execution = harness.run("hello")
        assert execution.state is ExecutionState.FAILED
        shown = [
            execution.error_message or "",
            repr(execution.messages),
            repr(vars(execution)),
            *(event.model_dump_json() for event in harness.sink.events),
        ]
        assert harness.sink.events and all(KEY not in text for text in shown)
        # The exception itself, and everything chained to it: its cause and
        # its context are what a traceback prints, and a JSONDecodeError or
        # an http.client error holds the text it was raised about.
        server._server.replies.clear()
        server.enqueue(reply)
        asked = (
            collect_stream(provider_for(server).stream(REQUEST), REQUEST.model)
            if stream
            else provider_for(server).complete(REQUEST)
        )
        with pytest.raises(VanthorError) as caught:
            run(asked)
        assert KEY not in wire.everything_in(caught.value)
        assert all(isinstance(each, VanthorError) for each in wire.chain_of(caught.value))
    built = provider_for(server)
    assert KEY not in repr(built) and KEY not in str(built.__dict__)
    config = ProviderConfig(provider="compat_fake", endpoint_keys={"fake": SecretStr(KEY)})
    assert (
        KEY not in repr(config) and KEY not in str(config) and KEY not in config.model_dump_json()
    )


def test_an_endpoints_file_with_a_key_in_it_is_refused_and_the_key_is_not_shown(tmp_path):
    path = tmp_path / "endpoints.json"
    for entry in (
        {"name": "x", "base_url": "https://example.test/v1", "api_key": KEY},
        {"name": "x", "base_url": "https://example.test/v1", "key_env": KEY},
        {"name": "x", "base_url": f"https://key:{KEY}@example.test/v1"},
        {"name": "x", "base_url": f"https://example.test/v1?key={KEY}"},
        {"name": "x", "base_url": "https://example.test/v1", "headers": {"Authorization": KEY}},
    ):
        path.write_text(json.dumps({"endpoints": [entry]}), encoding="utf-8")
        with pytest.raises(ConfigurationError) as caught:
            load_endpoints(path)
        assert KEY not in caught.value.message
        settings = Settings.from_env(
            {"VANTHOR_PROVIDER": "compat_x", "VANTHOR_ENDPOINTS_FILE": str(path)}
        )
        with pytest.raises(ConfigurationError) as caught:
            settings.provider_config()
        assert KEY not in caught.value.message
    # The model of an endpoint has no field a key could be stored in: four
    # that name or switch something, two numbers (decision 48), and a proxy
    # that is http://HOST:PORT with no user name or password (decision 72).
    assert set(Endpoint.model_fields) == set(openai_compat.ENDPOINT_FIELDS)
    assert set(Endpoint.model_fields) == {
        "name",
        "base_url",
        "key_env",
        "stream",
        "max_output_tokens",
        "timeout_seconds",
        "proxy",
    }
    for field, value in (
        ("max_output_tokens", KEY),
        ("timeout_seconds", KEY),
        ("proxy", KEY),
        ("proxy", f"http://user:{KEY}@proxy.example.test:3128"),
        ("proxy", f"http://proxy.example.test:3128/{KEY}"),
    ):
        entry = {"name": "x", "base_url": "https://example.test/v1", field: value}
        path.write_text(json.dumps({"endpoints": [entry]}), encoding="utf-8")
        with pytest.raises(ConfigurationError) as caught:
            load_endpoints(path)
        assert KEY not in wire.everything_in(caught.value)


def test_no_refusal_of_an_endpoints_file_quotes_anything_its_author_wrote(tmp_path):
    """Decision 50. The first version could still show a value: through the
    address parser's own words (a key where a port or an IPv6 address
    belongs), and as the name of an unknown field."""
    path = tmp_path / "endpoints.json"
    one = {"name": "x", "base_url": "https://example.test/v1"}
    files: list[object] = [
        {"endpoints": [{"name": "x", "base_url": f"https://example.test:{KEY}/v1"}]},
        {"endpoints": [{"name": "x", "base_url": f"https://[{KEY}]/v1"}]},
        {"endpoints": [{"name": "x", "base_url": f"https://[::1/{KEY}"}]},
        {"endpoints": [{"name": "x", "base_url": f"{KEY}://example.test/v1"}]},
        {"endpoints": [{**one, KEY: "value"}]},
        {"endpoints": [{**one, "nested": {KEY: KEY}}]},
        {"endpoints": [one], KEY: KEY},
        {"endpoints": [{**one, "name": KEY}]},
        {"endpoints": [{**one, "stream": KEY}]},
        {"endpoints": KEY},
        {"endpoints": [KEY]},
        f'{{"endpoints": [], "{KEY}": 1, "{KEY}": 2}}',
        f'{{"endpoints": [{{"{KEY}": 1, "{KEY}": 2}}]}}',
        f'{{"endpoints": [{{"name": "{KEY}" oops',
        f'"{KEY}"',
    ]
    for data in files:
        path.write_text(data if isinstance(data, str) else json.dumps(data), encoding="utf-8")
        with pytest.raises(ConfigurationError) as caught:
            load_endpoints(path)
        assert KEY not in wire.everything_in(caught.value), caught.value.message
        settings = Settings.from_env(
            {"VANTHOR_PROVIDER": "compat_x", "VANTHOR_ENDPOINTS_FILE": str(path)}
        )
        with pytest.raises(ConfigurationError) as caught:
            settings.provider_config()
        assert KEY not in wire.everything_in(caught.value), caught.value.message


def test_a_key_variable_is_reserved_and_its_value_is_removed_from_what_a_run_stores(monkeypatch):
    import re

    for name in ("VANTHOR_OPENROUTER_API_KEY", "VANTHOR_TOGETHER_API_KEY", "VANTHOR_A_B_API_KEY"):
        assert re.fullmatch(KEY_ENV_PATTERN, name) and reserved_variable(name)
    for name in ("OPENROUTER_API_KEY", "VANTHOR_API_KEY", "VANTHOR_x_API_KEY", "PATH", "HOME"):
        assert re.fullmatch(KEY_ENV_PATTERN, name) is None, name
    # In the environment: removed whether or not this run used the endpoint.
    assert harness_tokens({"VANTHOR_OPENROUTER_API_KEY": KEY, "OTHER": "value-12345"}) == {KEY}
    monkeypatch.setenv("VANTHOR_OPENROUTER_API_KEY", KEY)
    values = secrets_cli.stored_text_secrets(Settings(), None)()
    assert KEY in values
    # Read from .env and not in the environment: handed over by the command.
    monkeypatch.delenv("VANTHOR_OPENROUTER_API_KEY")
    other = "sk-from-dot-env-0123456789abcdef"
    values = secrets_cli.stored_text_secrets(Settings(), None, frozenset({other}))()
    assert other in values and KEY not in values
    assert other not in redactor(values)(f"the host said {other} again")


# ======================================================== where a key is read
def test_a_key_is_read_in_one_function_and_dot_env_only_for_a_typed_command():
    cli = tree_of("cli/endpoints.py")
    reads = [
        node for node in ast.walk(cli) if isinstance(node, ast.Attribute) and node.attr == "environ"
    ]
    source = function(cli, "_key_source")
    assert len(reads) == 1 and any(node is reads[0] for node in ast.walk(source))

    def calls(tree: ast.AST, name: str) -> list[ast.Call]:
        return [
            node
            for node in ast.walk(tree)
            if isinstance(node, ast.Call)
            and (
                (isinstance(node.func, ast.Name) and node.func.id == name)
                or (isinstance(node.func, ast.Attribute) and node.func.attr == name)
            )
        ]

    assert len(calls(source, "read_variable")) == len(calls(cli, "read_variable")) == 1
    assert len(calls(cli, "_key_source")) == 1
    # read_variable has two callers in all of src/: the push's token and this.
    callers = sorted(
        path.relative_to(SRC).as_posix()
        for path in SRC.rglob("*.py")
        if "read_variable(" in path.read_text(encoding="utf-8") and path.name != "envfile.py"
    )
    assert callers == ["cli/endpoints.py", "cli/forge.py"]

    # Who asks for a key, and with what: `vanthor run` with .env, the
    # background run without, and `vanthor chat` (ADR-0024, slice 4,
    # decision 89) with .env: like `run` it is a command a person typed and
    # stays in front of, and it adds no reader of the file. Nothing else in
    # src/ asks.
    asked: dict[str, list[object]] = {}
    for path in sorted(SRC.rglob("*.py")):
        tree = ast.parse(path.read_text(encoding="utf-8"))
        for outer in ast.walk(tree):
            if not isinstance(outer, ast.FunctionDef):
                continue
            for call in calls(outer, "provider_config"):
                for keyword in call.keywords:
                    if keyword.arg == "dot_env":
                        assert isinstance(keyword.value, ast.Constant)
                        where = f"{path.relative_to(SRC).as_posix()}:{outer.name}"
                        asked.setdefault(where, []).append(keyword.value.value)
    assert asked == {
        "cli/main.py:_cmd_run": [True],
        "cli/main.py:_open_background_run": [False],
        "cli/main.py:_open_chat_run": [True],
    }


def test_the_worker_has_no_reader_of_dot_env_and_never_asks_for_one():
    for name in ("cli/worker.py", "cli/forge_run.py", "cli/agents.py", "cli/secrets.py"):
        text = (SRC / name).read_text(encoding="utf-8")
        for word in ("envfile", "read_variable", "dot_env", "endpoints_cli", "_key_source"):
            assert word not in text, (name, word)


# ============================================================ no default address
def test_there_is_no_default_address_and_the_default_provider_is_the_mock():
    assert Settings().provider == "mock" and Settings.from_env({}).provider == "mock"
    assert Settings().endpoints_file is None and ProviderConfig().endpoints == ()
    assert Endpoint.model_fields["base_url"].is_required()
    source = (SRC / "gateway" / "openai_compat.py").read_text(encoding="utf-8")
    tree = ast.parse(source)
    urls = [
        node.value
        for node in ast.walk(tree)
        if isinstance(node, ast.Constant)
        and isinstance(node.value, str)
        and node.value.startswith(("http://", "https://"))
    ]
    assert urls == []  # addresses appear in docstrings as examples, never as a value
    with pytest.raises(ConfigurationError):
        Settings.from_env({"VANTHOR_PROVIDER": "compat_openrouter"})
