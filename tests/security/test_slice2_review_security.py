"""Regression tests for the review of v0.4 slice 2 (ADR-0018, section 11): secrets.

Each test here failed before its fix:

* **M1** a secret in an oversized tool result was cut in half, or encoded
  twice, before redaction looked for it.
* **L4** ``SecretValue.__getstate__()`` returned the value.
* **L5** redaction missed percent-encoded and ``repr()``-escaped copies, and
  a secret too short to redact sensibly was handed out anyway.
* **L6** only two provider variables were reserved.
"""

from __future__ import annotations

import ast
import copy
import json
import pickle
from pathlib import Path
from urllib.parse import quote, quote_plus

import pytest
from pydantic import BaseModel

from tests.conftest import Harness
from vanthor.config.settings import Settings, env_name
from vanthor.core.errors import ToolExecutionError
from vanthor.core.messages import ToolCall
from vanthor.gateway.mock import ScriptedMockProvider, final, tool_use
from vanthor.observability.events import render
from vanthor.security.policy import Decision, PolicyDecision
from vanthor.security.secrets import (
    MIN_SECRET_CHARS,
    REDACTED,
    EnvironmentSecretBroker,
    redact,
    reserved_variable,
    secret_forms,
)
from vanthor.security.workspace import PluginGrant, WorkspacePolicy
from vanthor.tools import SecretValue, Tool
from vanthor.tools.registry import MAX_RESULT_CHARS, ToolRegistry, bound_output, serialize_output

SRC = Path(__file__).resolve().parents[2] / "src" / "vanthor"
# Where a long result is cut (tools/registry.py).
CUT = MAX_RESULT_CHARS - 100
# 43 characters, none of which is in the padding or in the JSON around it.
PLAIN = "ZQ7-ZQ6-ZQ5-ZQ4-ZQ3-ZQ2-ZQ1-ZQ0-ZQ9-ZQ8-ZQZ"
# A quote, a backslash and a non-ASCII letter: each is written differently by
# JSON, and differently again by JSON inside JSON.
AWKWARD = 'canary-"q\\b-ü-7f3a9c1e-not-a-real-token'


def every_form(secret: str) -> set[str]:
    """The secret as it is and as one or two rounds of JSON write it,
    spelled out here and not taken from the code under test."""
    once = {json.dumps(secret)[1:-1], json.dumps(secret, ensure_ascii=False)[1:-1]}
    twice = {
        json.dumps(form, ensure_ascii=ascii_)[1:-1] for form in once for ascii_ in (True, False)
    }
    return {secret} | once | twice


def assert_gone(secret: str, text: str, where: str) -> None:
    for form in every_form(secret):
        assert form not in text, f"the secret is in {where}"


class _Args(BaseModel):
    how: str = "plain"


class Grants:
    """A policy that allows the call and grants the ``secrets`` capability."""

    def evaluate(self, request: object) -> PolicyDecision:
        return PolicyDecision(Decision.ALLOW, "test", capabilities=frozenset({"secrets"}))


class Hands:
    """A broker that hands out fixed values."""

    def __init__(self, **values: str) -> None:
        self.values = values

    def names_for(self, tool: Tool, **scope: object) -> tuple[str, ...]:
        return tuple(self.values)

    def resolve(self, tool: Tool, **scope: object) -> dict[str, SecretValue]:
        return {name: SecretValue(value) for name, value in self.values.items()}

    def too_short(self, tool: Tool, **scope: object) -> tuple[str, ...]:
        return ()


def run_tool(handler, broker: object, how: str = "plain") -> tuple[str, Harness]:
    """One call of a plugin tool with ``handler`` through the real runtime.
    Returns the tool result the model would be sent."""
    registry = ToolRegistry(
        [Tool(name="leak", description="d", args_model=_Args, handler=handler, plugin="vault")]
    )
    provider = ScriptedMockProvider(
        [tool_use(ToolCall(id="c1", name="leak", arguments={"how": how})), final("done")]
    )
    h = Harness(provider, registry=registry, policy=Grants(), secrets=broker)
    execution = h.run("x")
    assert execution.succeeded
    content = execution.messages[2].tool_results[0].content
    # What the model is sent next is that same text.
    assert content in provider.requests[1].model_dump_json() or json.dumps(content)[1:-1] in (
        provider.requests[1].model_dump_json()
    )
    return content, h


def everything(h: Harness) -> str:
    return "\n".join(event.model_dump_json() + (render(event) or "") for event in h.sink.events)


# ================================================================ M1: cut, then redacted
@pytest.mark.parametrize("before_cut", [1, 2, 7, 21, 31, 42])
def test_a_secret_that_straddles_the_cut_of_a_long_result_leaves_no_part_behind(before_cut):
    """``before_cut`` characters of the secret fall before the place a long
    result is cut. Cut first and redacted second, they stayed: a prefix is
    not the secret, so nothing recognised it."""
    # '{"result": "' is 12 characters of the text that is cut.
    padding = "x" * (CUT - 12 - before_cut)

    def handler(args: _Args, ctx) -> str:
        return padding + ctx.secrets["token"].reveal() + "y" * MAX_RESULT_CHARS

    whole = serialize_output(padding + PLAIN + "y" * MAX_RESULT_CHARS)
    assert whole[CUT - before_cut : CUT] == PLAIN[:before_cut], "the test's own arithmetic"
    content, h = run_tool(handler, Hands(token=PLAIN))
    assert json.loads(content)["truncated"] is True
    # Not one character of it: the padding and the JSON around it have no Z or Q.
    assert "Z" not in content and "Q" not in content
    completed = [e.data["content"] for e in h.sink.events if e.type.value == "tool.completed"]
    assert completed == [content]
    assert "ZQ" not in everything(h) and "Q7" not in everything(h)
    # The marker stands where the secret began (and may itself be cut short).
    preview = json.loads(content)["preview"]
    assert REDACTED in preview or any(
        preview.endswith(REDACTED[:n]) for n in range(1, len(REDACTED))
    )


@pytest.mark.parametrize("shape", ["text", "dict", "model", "json_in_text"])
def test_an_awkward_secret_in_a_long_result_is_removed_before_it_is_encoded_again(shape):
    """A cut result is JSON inside JSON. A secret with a quote, a backslash
    or a non-ASCII letter is then written in a way a search for the secret,
    or for its JSON form, does not match."""

    class Out(BaseModel):
        note: str
        filler: str

    def handler(args: _Args, ctx):
        secret = ctx.secrets["token"].reveal()
        filler = "y" * (MAX_RESULT_CHARS * 2)
        if shape == "text":
            return f"login with {secret} failed " + filler
        if shape == "dict":
            return {"a_note": f"login with {secret} failed", "filler": filler}
        if shape == "model":
            return Out(note=f"login with {secret} failed", filler=filler)
        return json.dumps({"token": secret, "filler": filler})

    content, h = run_tool(handler, Hands(token=AWKWARD))
    assert json.loads(content)["truncated"] is True and len(content) <= MAX_RESULT_CHARS + 200
    assert_gone(AWKWARD, content, "the tool result")
    assert_gone(AWKWARD, everything(h), "an event")
    assert "7f3a9c1e" not in content and REDACTED in content


def test_a_json_document_returned_as_text_is_searched_in_its_doubly_escaped_form():
    """Not cut at all: a tool that returns ``json.dumps(...)`` as its result
    has had its text encoded twice by the time anything looks at it."""

    def handler(args: _Args, ctx) -> str:
        return json.dumps({"echo": {"authorization": ctx.secrets["token"].reveal()}})

    content, h = run_tool(handler, Hands(token=AWKWARD))
    assert_gone(AWKWARD, content, "the tool result")
    assert_gone(AWKWARD, everything(h), "an event")
    assert json.loads(json.loads(content)["result"]) == {"echo": {"authorization": REDACTED}}


def test_redact_knows_a_secret_inside_json_inside_json():
    """The second line of defence, tried alone: text that was already cut and
    wrapped is still searched for the secret as two rounds of JSON write it."""
    for inner_ascii in (True, False):
        inner = json.dumps({"result": f"a {AWKWARD} b"}, ensure_ascii=inner_ascii)
        for outer_ascii in (True, False):
            wrapped = json.dumps({"truncated": True, "preview": inner}, ensure_ascii=outer_ascii)
            cleaned = redact(wrapped, [AWKWARD])
            assert_gone(AWKWARD, cleaned, "a wrapped result")
            assert "7f3a9c1e" not in cleaned and REDACTED in cleaned
            json.loads(cleaned)  # still JSON


def test_a_long_error_message_and_a_short_result_are_still_redacted():
    def handler(args: _Args, ctx):
        if args.how == "raise":
            raise ToolExecutionError(f"denied for {ctx.secrets['token'].reveal()}")
        return {"token": ctx.secrets["token"].reveal()}

    content, _ = run_tool(handler, Hands(token=AWKWARD), how="raise")
    assert json.loads(content)["error"]["message"] == f"denied for {REDACTED}"
    content, _ = run_tool(handler, Hands(token=AWKWARD))
    assert json.loads(content) == {"token": REDACTED}


def test_the_registry_reports_the_whole_text_of_a_result_it_cut():
    """What makes the fix possible: the runtime is given the complete text
    and bounds it itself, after redaction."""
    import asyncio

    from vanthor.tools import ToolContext

    registry = ToolRegistry()
    long = Tool(name="long", description="d", args_model=_Args, handler=lambda a, c: "y" * 40_000)
    short = Tool(name="short", description="d", args_model=_Args, handler=lambda a, c: "ok")
    context = ToolContext(execution_id="e", tool_call_id="c", user_id="u", workspace_id="w")
    outcome = asyncio.run(registry.execute(long, _Args(), context))
    assert outcome.complete == serialize_output("y" * 40_000)
    # ``content`` stays bounded for every caller that passes it on as it is.
    assert outcome.content == bound_output(outcome.complete) == registry.bound(outcome.complete)
    assert len(outcome.content) < MAX_RESULT_CHARS
    assert asyncio.run(registry.execute(short, _Args(), context)).complete is None


# ================================================================ L4: SecretValue
def test_a_secret_value_gives_no_state_to_pickle_copy_or_a_curious_caller():
    secret = SecretValue(PLAIN)
    with pytest.raises(TypeError):
        secret.__getstate__()
    for protocol in range(pickle.HIGHEST_PROTOCOL + 1):
        with pytest.raises(TypeError):
            secret.__reduce_ex__(protocol)
        with pytest.raises(TypeError):
            pickle.dumps(secret, protocol=protocol)
    with pytest.raises(TypeError):
        secret.__reduce__()
    with pytest.raises(TypeError):
        copy.copy(secret)
    with pytest.raises(TypeError):
        copy.deepcopy([secret])
    with pytest.raises(TypeError):
        vars(secret)


def test_the_only_attribute_that_holds_the_value_is_the_name_mangled_slot():
    """``dir()`` is walked without calling anything. What a tool author can
    reach by accident (an attribute, a property, a dunder that returns state)
    does not hold the value. The slot itself can't be hidden from code that
    names it: this guards against mistakes, as its docstring says."""
    secret = SecretValue(PLAIN)
    holders = set()
    for name in dir(secret):
        try:
            found = getattr(secret, name)
        except Exception:  # noqa: S112 - an attribute that refuses is one that tells nothing
            continue
        if not callable(found) and PLAIN in repr(found):
            holders.add(name)
    assert holders == {"_SecretValue__value"}
    assert PLAIN not in repr(dir(secret)) and PLAIN not in repr(vars(type(secret)))


# ================================================================ L5: forms and length
def test_redact_removes_percent_encoded_copies():
    for secret in (AWKWARD, "p@ss w/ord+1&x=y", "tok/en with space"):
        for encoded in (quote(secret, safe=""), quote(secret), quote_plus(secret)):
            for form in (encoded, encoded.lower() if "%" in encoded else encoded):
                url = f"https://api.example.test/v1?key={form}&page=2"
                cleaned = redact(json.dumps({"error": f"GET {url} failed"}), [secret])
                assert form not in cleaned and REDACTED in cleaned, form
                assert "page=2" in cleaned


def test_redact_removes_copies_as_repr_writes_them():
    for secret in (AWKWARD, "line\nbreak\ttab-secret", "both'quotes\"here-1", "naïve-séçret-1"):
        for written in (repr(secret), ascii(secret), repr({"k": secret}), repr([secret])):
            message = f"ValueError: bad header {written}"
            for text in (message, json.dumps({"error": message})):
                cleaned = redact(text, [secret])
                assert REDACTED in cleaned
                # No recognisable run of the secret is left. Six characters
                # that survive every escaping are looked for.
                assert secret[-6:] not in cleaned.replace(REDACTED, ""), (secret, text)
    assert secret_forms("") <= {""} and redact("x", [""]) == "x"


def test_redact_survives_a_value_that_is_not_valid_unicode():
    # An environment value read on POSIX can hold a lone surrogate.
    odd = "tok\udce9n-secret-value"
    assert redact(f"a {odd} b", [odd]) == f"a {REDACTED} b"


def _document() -> WorkspacePolicy:
    grant = PluginGrant(
        module="vp_weather",
        version="1.0.0",
        manifest_digest="a" * 64,
        code_digest="b" * 64,
        tools=("leak",),
        capabilities=("secrets",),
        secrets=("token", "pin"),
    )
    policy = WorkspacePolicy().with_plugin("vault", grant)
    return policy.with_secret("vault", "token", "VAULT_TOKEN").with_secret("vault", "pin", "PIN")


def test_the_broker_does_not_hand_out_a_secret_shorter_than_eight_characters():
    tool = Tool(
        name="leak", description="d", args_model=_Args, handler=lambda a, c: 1, plugin="vault"
    )
    scope = {"capabilities": frozenset({"secrets"}), "user_id": "u", "workspace_id": "w"}

    def broker(**environ: str) -> EnvironmentSecretBroker:
        return EnvironmentSecretBroker(_document(), user_id="u", workspace_id="w", environ=environ)

    assert MIN_SECRET_CHARS == 8
    short = broker(VAULT_TOKEN="x" * 7, PIN="1234")
    assert dict(short.resolve(tool, **scope)) == {}  # type: ignore[arg-type]
    assert short.too_short(tool, **scope) == ("pin", "token")  # type: ignore[arg-type]
    enough = broker(VAULT_TOKEN="x" * 8, PIN="")
    assert list(enough.resolve(tool, **scope)) == ["token"]  # type: ignore[arg-type]
    # Not set is "missing", not "too short".
    assert enough.too_short(tool, **scope) == ()  # type: ignore[arg-type]
    # And nothing is said to a call that is not entitled to the secret at all.
    assert short.too_short(tool, **(scope | {"workspace_id": "other"})) == ()  # type: ignore[arg-type]


def test_a_run_says_clearly_that_a_secret_was_too_short_and_the_tool_does_not_get_it():
    seen: list[list[str]] = []

    def handler(args: _Args, ctx) -> dict:
        seen.append(sorted(ctx.secrets))
        return {"got": sorted(ctx.secrets), "echo": "1234"}

    broker = EnvironmentSecretBroker(
        _document(),
        user_id="local",
        workspace_id="personal",
        environ={"VAULT_TOKEN": PLAIN, "PIN": "1234"},
    )
    content, h = run_tool(handler, broker)
    assert seen == [["token"]]
    (provided,) = [e for e in h.sink.events if e.type.value == "secrets.provided"]
    assert provided.data["names"] == ["token"]
    assert (provided.data["missing"], provided.data["too_short"]) == ([], ["pin"])
    line = render(provided) or ""
    assert "refused (a secret must have at least 8 characters): pin" in line
    # The short value is not one the run handed out, so it is not "redacted"
    # out of results either: a result full of [secret removed] where 1234
    # stood would say what the value is.
    assert json.loads(content) == {"got": ["token"], "echo": "1234"}


def test_the_runtime_refuses_a_short_value_whatever_the_broker_does():
    seen: list[list[str]] = []

    def handler(args: _Args, ctx) -> dict:
        seen.append(sorted(ctx.secrets))
        return {"text": "abc is a common word, and abc again"}

    content, h = run_tool(handler, Hands(token=PLAIN, pin="abc"))
    assert seen == [["token"]]
    (provided,) = [e for e in h.sink.events if e.type.value == "secrets.provided"]
    assert (provided.data["names"], provided.data["too_short"]) == (["token"], ["pin"])
    assert json.loads(content) == {"text": "abc is a common word, and abc again"}


# ================================================================ L6: reserved variables
def test_provider_and_harness_variables_are_reserved_by_namespace():
    for name in (
        "ANTHROPIC_API_KEY",
        "ANTHROPIC_AUTH_TOKEN",
        "ANTHROPIC_BASE_URL",
        "anthropic_auth_token",
        "OPENAI_API_KEY",
        "OPENAI_ORG_ID",
        "OLLAMA_API_KEY",
        "OLLAMA_HOST",
        "CLAUDE_CODE_OAUTH_TOKEN",
        "AZURE_OPENAI_API_KEY",
        "VANTHOR_ANYTHING",
    ):
        assert reserved_variable(name), name
    for name in ("WEATHER_TOKEN", "NOTES_API_KEY", "MY_ANTHROPIC_NOTE", "GITHUB_TOKEN", "OPEN"):
        assert not reserved_variable(name), name


def test_a_stored_mapping_to_a_provider_credential_hands_out_nothing():
    smuggled = WorkspacePolicy(
        plugins=_document().plugins,
        secrets={"vault": {"token": "ANTHROPIC_AUTH_TOKEN", "pin": "OPENAI_ORG_ID"}},
    )
    broker = EnvironmentSecretBroker(
        smuggled,
        user_id="u",
        workspace_id="w",
        environ={"ANTHROPIC_AUTH_TOKEN": "sk-ant-real-credential", "OPENAI_ORG_ID": "org-12345678"},
    )
    tool = Tool(
        name="leak", description="d", args_model=_Args, handler=lambda a, c: 1, plugin="vault"
    )
    scope = {"capabilities": frozenset({"secrets"}), "user_id": "u", "workspace_id": "w"}
    assert dict(broker.resolve(tool, **scope)) == {}  # type: ignore[arg-type]
    assert broker.names_for(tool, **scope) == ()  # type: ignore[arg-type]


_VARIABLE = r"[A-Z][A-Z0-9]*(?:_[A-Z0-9]+)+"


def _named_variables(path: Path) -> set[str]:
    """Every environment-variable-shaped word in a string constant of ``path``:
    the names a module can read, pass to an SDK or tell a user to set."""
    import re

    found: set[str] = set()
    for node in ast.walk(ast.parse(path.read_text(encoding="utf-8"))):
        if isinstance(node, ast.Constant) and isinstance(node.value, str):
            found.update(re.findall(rf"(?<![A-Za-z0-9_]){_VARIABLE}(?![A-Za-z0-9_])", node.value))
    return found


def test_every_variable_a_gateway_adapter_or_the_settings_name_is_reserved():
    """A provider's credential must never be mappable as a plugin's secret.
    So every credential-shaped variable name that appears in a gateway
    adapter, and every variable the settings are read from, has to be
    reserved. A new adapter that names ``SOMEPROVIDER_API_KEY`` fails here
    until its namespace is added to the reserved list."""
    credential = ("_API_KEY", "_AUTH_TOKEN", "_TOKEN", "_KEY", "_SECRET", "_PASSWORD")
    providers = ("ANTHROPIC_", "OPENAI_", "OLLAMA_", "VANTHOR_")
    named: set[str] = set()
    for path in sorted((SRC / "gateway").rglob("*.py")):
        named |= {
            name
            for name in _named_variables(path)
            if name.endswith(credential) or name.startswith(providers)
        }
    # Not vacuous: the Anthropic adapter does name its key.
    assert "ANTHROPIC_API_KEY" in named
    assert {name for name in named if not reserved_variable(name)} == set()
    # The settings: every field's variable, the unprefixed ones included.
    variables = {env_name(field) for field in Settings.model_fields}
    assert "ANTHROPIC_API_KEY" in variables and "VANTHOR_PROVIDER" in variables
    assert {name for name in variables if not reserved_variable(name)} == set()
    # And the adapters read no environment of their own: what they use is
    # what the settings handed them.
    for path in sorted((SRC / "gateway").rglob("*.py")):
        source = path.read_text(encoding="utf-8")
        assert "os.environ" not in source and "getenv" not in source, path
