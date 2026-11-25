"""Security invariants for hosted providers and their credentials (ADR-0014).

Two promises, each of which is easy to break by accident and expensive to
break in public:

* The provider SDK is confined to its adapter, and is optional: the harness
  imports and runs without it.
* The API key never appears in an event, an error, a log line or a ``repr``,
  even when the API itself sends the key back.
"""

import ast
import json
import subprocess
import sys
from pathlib import Path

import pytest

from tests.conftest import Harness, run
from tests.contract import fake_anthropic as wire
from tests.contract.fake_http import ScriptedHttpServer
from vanthor.config.settings import Settings
from vanthor.core.errors import VanthorError
from vanthor.core.messages import Message
from vanthor.gateway.anthropic import AnthropicProvider
from vanthor.gateway.provider import ModelRequest
from vanthor.runtime.execution import Execution, ExecutionLimits
from vanthor.runtime.state import ExecutionState

SRC = Path(__file__).resolve().parents[2] / "src" / "vanthor"
KEY = wire.FAKE_API_KEY
# Provider SDKs, and the HTTP libraries they bring, mapped to the one module
# that may import each. An SDK's transport library is listed with no owner:
# adapters reach it through the SDK, never directly.
SDK_OWNERS: dict[str, str | None] = {
    "anthropic": "gateway/anthropic.py",
    "openai": "gateway/openai.py",
    "httpx": None,
    "httpx2": None,
    "httpcore": None,
    "httpcore2": None,
    "aiohttp": None,
    "requests": None,
}
AGENT_FRAMEWORKS = {
    "claude_agent_sdk",
    "claude_code_sdk",
    "langchain",
    "langgraph",
    "crewai",
    "autogen",
    "llama_index",
}


def _absolute_imports(path: Path) -> set[str]:
    """Top-level package names imported anywhere in a file, including inside functions."""
    names: set[str] = set()
    for node in ast.walk(ast.parse(path.read_text(encoding="utf-8"))):
        if isinstance(node, ast.Import):
            names |= {alias.name.split(".")[0] for alias in node.names}
        elif isinstance(node, ast.ImportFrom) and node.module and node.level == 0:
            names.add(node.module.split(".")[0])
    return names


def test_a_provider_sdk_is_only_imported_by_its_own_adapter():
    offenders = []
    for path in sorted(SRC.rglob("*.py")):
        relative = path.relative_to(SRC).as_posix()
        for name in _absolute_imports(path) & SDK_OWNERS.keys():
            if SDK_OWNERS[name] != relative:
                offenders.append(f"{relative}: {name}")
    assert offenders == []
    # The check would pass vacuously if the adapter stopped importing the SDK.
    assert "anthropic" in _absolute_imports(SRC / "gateway" / "anthropic.py")


def test_the_adapter_never_imports_the_sdk_at_module_level():
    # Module-level imports run on `import vanthor.gateway`. The SDK may only be
    # imported inside functions (or for type checking), or a base install
    # without the extra could not even start.
    tree = ast.parse((SRC / "gateway" / "anthropic.py").read_text(encoding="utf-8"))
    eager: set[str] = set()
    for node in tree.body:
        if isinstance(node, ast.Import):
            eager |= {alias.name.split(".")[0] for alias in node.names}
        elif isinstance(node, ast.ImportFrom) and node.module:
            eager.add(node.module.split(".")[0])
    assert "anthropic" not in eager


def test_no_agent_framework_is_imported_anywhere():
    offenders = [
        f"{path.relative_to(SRC).as_posix()}: {name}"
        for path in sorted(SRC.rglob("*.py"))
        for name in _absolute_imports(path) & AGENT_FRAMEWORKS
    ]
    assert offenders == []


def _python(code: str) -> subprocess.CompletedProcess[str]:
    # A fresh interpreter, so nothing this test session imported is in sys.modules.
    return subprocess.run(  # noqa: S603 - fixed arguments, our own interpreter
        [sys.executable, "-c", code], capture_output=True, text=True, timeout=120, check=False
    )


def test_the_harness_runs_without_importing_the_sdk():
    result = _python(
        "import sys\n"
        "import vanthor, vanthor.gateway, vanthor.config.settings\n"
        "from vanthor.cli.main import main\n"
        "code = main(['run', 'Calculate 25 multiplied by 17', '--quiet'])\n"
        "loaded = sorted(m for m in sys.modules if m.split('.')[0] in ('anthropic', 'httpx2'))\n"
        "assert code == 0, code\n"
        "assert loaded == [], loaded\n"
    )
    assert result.returncode == 0, result.stderr
    assert result.stdout.strip() == "VANTHOR: The result is 425."


def test_the_harness_imports_and_runs_when_the_sdk_is_not_installed():
    # `sys.modules[name] = None` makes `import name` raise ImportError, which is
    # what a base install without the extra does. CI also checks this against a
    # real environment that has no SDK in it.
    result = _python(
        "import sys\n"
        "sys.modules['anthropic'] = None\n"
        "import vanthor, vanthor.gateway, vanthor.config.settings\n"
        "from vanthor.cli.main import main\n"
        "from vanthor.core.errors import ConfigurationError\n"
        "from vanthor.gateway import ProviderConfig, build_provider\n"
        "assert main(['run', 'Calculate 25 multiplied by 17', '--quiet']) == 0\n"
        "try:\n"
        "    build_provider(ProviderConfig(provider='anthropic', model='test-model',\n"
        "                                  anthropic_api_key='not-a-real-key'))\n"
        "except ConfigurationError as exc:\n"
        "    assert 'vanthor[anthropic]' in exc.message, exc.message\n"
        "else:\n"
        "    raise SystemExit('selecting anthropic without the SDK did not fail')\n"
    )
    assert result.returncode == 0, result.stderr
    assert result.stdout.strip() == "VANTHOR: The result is 425."


# ------------------------------------------------------------- the API key
def _leaks(text: str) -> bool:
    """Whether ``text`` contains the key or a recognizable piece of it.

    Error text is shortened before it is shown. A key that was cut in half
    would not match a search for the whole key, so pieces are searched too.
    """
    return any(KEY[start : start + 12] in text for start in range(0, len(KEY) - 11, 6))


def _everything_observable(harness: Harness, execution: Execution) -> str:
    """Every string a run leaves behind: events, errors, the summary, the history."""
    parts = [event.model_dump_json() for event in harness.sink.events]
    parts += [repr(event) for event in harness.sink.events]
    parts += [
        repr(execution),
        str(execution.error_message),
        json.dumps(execution.usage_summary()),
        json.dumps(execution.cost_summary()),
        repr(execution.messages),
        repr(harness.runtime.__dict__),
    ]
    return "\n".join(parts)


def _echoing_failures() -> list:
    """Replies in which the API sends the key back, in every place it could."""
    echo = f"credential {KEY} was rejected"
    return [
        ("status error", [wire.error_reply(401, echo)], False),
        ("retried status error", [wire.error_reply(529, echo), wire.error_reply(500, echo)], False),
        ("refusal", [wire.text_reply(echo, stop_reason="refusal")], False),
        ("unknown stop reason", [wire.text_reply("x", stop_reason=KEY)], False),
        ("unknown block", [wire.reply(wire.message_body([{"type": KEY}]))], False),
        (
            "stream error event",
            [wire.sse_reply(wire.message_start(), wire.error_event("api_error", echo))] * 2,
            True,
        ),
        (
            "stream error after output",
            [
                wire.sse_reply(
                    wire.message_start(),
                    *wire.text_block_events(0, "partial", stop=False),
                    wire.error_event("overloaded_error", echo),
                )
            ],
            True,
        ),
        ("unknown stream event", [wire.sse_reply(wire.message_start(), wire.sse(KEY, {}))], True),
    ]


@pytest.mark.parametrize(
    ("replies", "stream"),
    [pytest.param(replies, stream, id=name) for name, replies, stream in _echoing_failures()],
)
def test_the_api_key_never_reaches_an_event_an_error_or_a_repr(replies: list, stream: bool):
    with ScriptedHttpServer() as server:
        server.enqueue(*replies)
        provider = AnthropicProvider(api_key=KEY, base_url=server.url, timeout_seconds=5)
        harness = Harness(provider, stream=stream, limits=ExecutionLimits(max_provider_retries=1))
        execution = harness.run("hello")
        # The key did go where it belongs: the Authorization header, and nowhere else.
        assert server.requests[0].headers["authorization"] == f"Bearer {KEY}"
        assert KEY.encode() not in server.requests[0].body

    assert execution.state is ExecutionState.FAILED
    assert not _leaks(_everything_observable(harness, execution))
    assert not _leaks(repr(provider) + repr(vars(provider)))


def test_the_api_key_stays_out_of_a_successful_run_too():
    with ScriptedHttpServer() as server:
        server.enqueue(wire.text_reply("All good."))
        provider = AnthropicProvider(api_key=KEY, base_url=server.url, timeout_seconds=5)
        harness = Harness(provider)
        execution = harness.run("hello")
    assert execution.state is ExecutionState.COMPLETED
    assert not _leaks(_everything_observable(harness, execution))


def test_exceptions_raised_by_the_adapter_do_not_lead_back_to_the_key():
    # An SDK exception holds the request, and the request holds the header.
    # Whatever the adapter raises must not carry one as its cause or context,
    # or a traceback-with-locals or an error reporter could print the key.
    request = ModelRequest(model=wire.MODEL, messages=(Message.user("hello"),))
    with ScriptedHttpServer() as server:
        server.enqueue(wire.error_reply(401, f"bad key {KEY}"))
        provider = AnthropicProvider(api_key=KEY, base_url=server.url, timeout_seconds=5)
        with pytest.raises(VanthorError) as caught:
            run(provider.complete(request))
    error = caught.value
    assert error.__cause__ is None and error.__context__ is None
    assert not _leaks(repr(error) + str(error) + repr(vars(error)))


def test_settings_hold_the_key_as_a_secret():
    settings = Settings.from_env({"VANTHOR_PROVIDER": "anthropic", "ANTHROPIC_API_KEY": KEY})
    for shown in (repr(settings), settings.model_dump_json(), repr(settings.provider_config())):
        assert not _leaks(shown)
