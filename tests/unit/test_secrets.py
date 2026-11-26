"""Secret values, the broker, redaction, and the declarations behind them (ADR-0018, slice 2)."""

from __future__ import annotations

import copy
import json
import logging
import pickle
from dataclasses import replace

import pytest
from pydantic import BaseModel

from tests.plugin_helpers import manifest_for
from vanthor.core.errors import PluginError
from vanthor.plugins import parse_manifest
from vanthor.security.secrets import (
    REDACTED,
    EnvironmentSecretBroker,
    SecretBroker,
    redact,
    reserved_variable,
)
from vanthor.security.workspace import PluginGrant, WorkspacePolicy
from vanthor.tools import SecretValue, Tool, ToolContext
from vanthor.tools.registry import normalize_output

CANARY = "sk-canary-7f3a9c41e8b2"


# ================================================================ SecretValue
def test_a_secret_value_only_gives_itself_up_when_asked():
    secret = SecretValue(CANARY)
    assert secret.reveal() == CANARY
    for shown in (
        str(secret),
        repr(secret),
        f"{secret}",
        f"{secret!r}",
        f"{secret:>20}",
        "%s" % secret,  # noqa: UP031 - the old spelling is the point
        "{}".format(secret),  # noqa: UP032
        json.dumps({"k": secret}, default=str),
        normalize_output({"k": secret}),  # type: ignore[dict-item]
        str([secret]),
        str({"token": secret}),
    ):
        assert CANARY not in shown and "**********" in shown


def test_a_secret_value_does_not_reach_a_log_record(caplog):
    secret = SecretValue(CANARY)
    with caplog.at_level(logging.INFO):
        logging.getLogger("plugin").info("calling with %s and %r", secret, secret)
        logging.getLogger("plugin").info(f"token={secret}")
    assert CANARY not in caplog.text and "**********" in caplog.text


def test_a_secret_value_cannot_be_pickled_copied_or_serialized():
    secret = SecretValue(CANARY)
    with pytest.raises(TypeError):
        pickle.dumps(secret)
    with pytest.raises(TypeError):
        copy.copy(secret)
    with pytest.raises(TypeError):
        copy.deepcopy({"k": secret})
    with pytest.raises(TypeError):
        json.dumps({"k": secret})


def test_a_secret_value_has_no_attribute_to_read_and_none_to_add():
    secret = SecretValue(CANARY)
    assert not hasattr(secret, "__dict__")
    assert CANARY not in str(vars(type(secret)))
    with pytest.raises(AttributeError):
        secret.value  # type: ignore[attr-defined]  # noqa: B018
    with pytest.raises(AttributeError):
        secret.note = "x"  # type: ignore[attr-defined]
    with pytest.raises(TypeError):
        len(secret)  # type: ignore[arg-type]
    # Equal only to itself: comparing can't be used to guess.
    assert secret != SecretValue(CANARY) and secret != CANARY
    with pytest.raises(TypeError):

        class Louder(SecretValue):  # type: ignore[misc]
            pass


def test_a_secret_value_is_never_empty_and_always_text():
    for bad in ("", None, 5, b"bytes"):
        with pytest.raises(ValueError):
            SecretValue(bad)  # type: ignore[arg-type]


def test_a_tool_context_without_secrets_has_an_empty_read_only_mapping():
    context = ToolContext(execution_id="e", tool_call_id="c", user_id="u", workspace_id="w")
    assert dict(context.secrets) == {}
    with pytest.raises(TypeError):
        context.secrets["x"] = SecretValue("v")  # type: ignore[index]
    assert CANARY not in repr(replace(context, secrets={"t": SecretValue(CANARY)}))


# ================================================================ redaction
def test_redact_removes_a_value_as_it_is_and_as_json_writes_it():
    assert redact(f"token {CANARY} end", [CANARY]) == f"token {REDACTED} end"
    assert redact("nothing here", [CANARY]) == "nothing here" == redact("nothing here", [])
    tricky = 'pa"ss\\wörd\n1'
    for text in (
        json.dumps({"result": tricky}),
        json.dumps({"result": tricky}, ensure_ascii=False),
        f"raw {tricky} raw",
    ):
        cleaned = redact(text, [tricky])
        assert (
            REDACTED in cleaned
            and "ss" not in cleaned
            and "rd" not in cleaned.replace(REDACTED, "")
        )
    # Still JSON after a value inside a string was removed.
    assert json.loads(redact(json.dumps({"result": tricky}), [tricky])) == {"result": REDACTED}


def test_redact_takes_the_longest_secret_first_and_never_rescans_its_own_marker():
    assert redact("abcdef", ["abc", "abcdef"]) == REDACTED
    # "e" is in the marker. One pass means the marker is not eaten again.
    assert redact("see", ["e", "s"]) == REDACTED * 3
    assert redact("x", [""]) == "x"


# ================================================================ the broker
def grant(**overrides: object) -> PluginGrant:
    fields: dict[str, object] = {
        "module": "vp_weather",
        "version": "1.0.0",
        "manifest_digest": "a" * 64,
        "code_digest": "b" * 64,
        "tools": ("weather_now",),
        "capabilities": ("network", "secrets"),
        "secrets": ("api_token", "backup_token"),
    }
    return PluginGrant(**(fields | overrides))  # type: ignore[arg-type]


def document(mapping: dict[str, str] | None = None, **grant_overrides: object) -> WorkspacePolicy:
    policy = WorkspacePolicy().with_plugin("weather", grant(**grant_overrides))
    for name, variable in (mapping or {"api_token": "WEATHER_TOKEN"}).items():
        policy = policy.with_secret("weather", name, variable)
    return policy


class _Args(BaseModel):
    pass


def tool(plugin: str | None = "weather") -> Tool:
    return Tool(
        name="weather_now", description="d", args_model=_Args, handler=lambda a, c: 1, plugin=plugin
    )


SECRETS = frozenset({"network", "secrets"})
ENV = {"WEATHER_TOKEN": CANARY, "OTHER": "other-value", "ANTHROPIC_API_KEY": "sk-ant-real"}


def broker(policy: WorkspacePolicy | None = None, environ: dict[str, str] | None = None):
    return EnvironmentSecretBroker(
        policy or document(),
        user_id="u",
        workspace_id="alpha",
        environ=ENV if environ is None else environ,
    )


def resolve(b: EnvironmentSecretBroker, t: Tool | None = None, **kw: object) -> dict[str, str]:
    options: dict[str, object] = {"capabilities": SECRETS, "user_id": "u", "workspace_id": "alpha"}
    found = b.resolve(t or tool(), **(options | kw))  # type: ignore[arg-type]
    return {name: value.reveal() for name, value in found.items()}


def test_the_broker_hands_a_granted_mapped_set_secret_to_its_plugin():
    b = broker()
    assert isinstance(b, SecretBroker)
    assert resolve(b) == {"api_token": CANARY}
    assert b.names_for(tool(), capabilities=SECRETS, user_id="u", workspace_id="alpha") == (
        "api_token",
    )
    handed = b.resolve(tool(), capabilities=SECRETS, user_id="u", workspace_id="alpha")
    assert type(handed["api_token"]) is SecretValue and CANARY not in repr(dict(handed))
    with pytest.raises(TypeError):
        handed["api_token"] = SecretValue("x")  # type: ignore[index]


@pytest.mark.parametrize(
    ("why", "kwargs"),
    [
        ("the decision did not carry the capability", {"capabilities": frozenset({"network"})}),
        ("no capability at all", {"capabilities": frozenset()}),
        ("another workspace", {"workspace_id": "beta"}),
        ("another user", {"user_id": "someone"}),
    ],
)
def test_the_broker_hands_nothing_when_the_call_is_not_entitled(why, kwargs):
    assert resolve(broker(), **kwargs) == {}, why
    assert (
        broker().names_for(
            tool(), **({"capabilities": SECRETS, "user_id": "u", "workspace_id": "alpha"} | kwargs)
        )
        == ()
    )  # type: ignore[arg-type]


def test_the_broker_hands_nothing_to_a_builtin_or_to_another_plugin():
    assert resolve(broker(), tool(plugin=None)) == {}
    assert resolve(broker(), tool(plugin="other")) == {}


def test_a_capability_in_the_call_is_not_enough_without_the_grant():
    # The grant is what a person approved. Without `secrets` in it, a
    # mapping that somehow exists in the document is not honoured.
    ungranted = WorkspacePolicy(
        plugins={"weather": grant(capabilities=("network",), secrets=())},
        secrets={"weather": {"api_token": "WEATHER_TOKEN"}},
    )
    assert resolve(broker(ungranted)) == {}
    # Nor a name the grant does not list.
    unnamed = WorkspacePolicy(
        plugins={"weather": grant(secrets=("backup_token",))},
        secrets={"weather": {"api_token": "WEATHER_TOKEN"}},
    )
    assert resolve(broker(unnamed)) == {}


def test_an_unmapped_or_unset_or_empty_secret_is_simply_absent():
    assert resolve(broker(document({"api_token": "NOT_SET_ANYWHERE"}))) == {}
    assert resolve(broker(environ={"WEATHER_TOKEN": ""})) == {}
    both = document({"api_token": "WEATHER_TOKEN", "backup_token": "MISSING"})
    assert resolve(broker(both)) == {"api_token": CANARY}
    # names_for says what is mapped. resolve says what is there.
    assert broker(both).names_for(
        tool(), capabilities=SECRETS, user_id="u", workspace_id="alpha"
    ) == (
        "api_token",
        "backup_token",
    )


def test_the_environment_is_read_at_the_call_not_when_the_broker_is_built():
    environ: dict[str, str] = {}
    b = broker(environ=environ)
    assert resolve(b) == {}
    environ["WEATHER_TOKEN"] = "first-value"
    assert resolve(b) == {"api_token": "first-value"}
    environ["WEATHER_TOKEN"] = "rotated-value"
    assert resolve(b) == {"api_token": "rotated-value"}


def test_the_harness_own_variables_are_never_handed_out():
    for name in (
        "ANTHROPIC_API_KEY",
        "anthropic_api_key",
        "OPENAI_API_KEY",
        "VANTHOR_DB_PATH",
        "vanthor_x",
    ):
        assert reserved_variable(name)
    assert not reserved_variable("WEATHER_TOKEN") and not reserved_variable("MY_VANTHOR_TOKEN")
    # Even if a document says so (it can't be made to with the CLI).
    smuggled = WorkspacePolicy(
        plugins={"weather": grant()}, secrets={"weather": {"api_token": "ANTHROPIC_API_KEY"}}
    )
    assert resolve(broker(smuggled)) == {}


def test_an_absurdly_long_value_is_not_a_secret():
    assert resolve(broker(environ={"WEATHER_TOKEN": "x" * 20_000})) == {}


# ================================================================ the policy document
def test_only_a_secret_the_grant_names_can_be_mapped():
    policy = WorkspacePolicy().with_plugin("weather", grant())
    with pytest.raises(ValueError, match="not approved to be handed"):
        policy.with_secret("weather", "admin_password", "X")
    with pytest.raises(ValueError, match="not enabled"):
        policy.with_secret("other", "api_token", "X")
    with pytest.raises(ValueError, match="environment variable"):
        policy.with_secret("weather", "api_token", "not a name")
    with pytest.raises(ValueError, match="not approved"):
        WorkspacePolicy().with_plugin("weather", grant(capabilities=("network",))).with_secret(
            "weather", "api_token", "X"
        )
    mapped = policy.with_secret("weather", "api_token", "A").with_secret(
        "weather", "api_token", "B"
    )
    assert mapped.secrets == {"weather": {"api_token": "B"}}
    assert mapped.with_secret("weather", "api_token", None).secrets == {}
    # Unmapping what is not mapped, even for a plugin that is gone, is fine.
    assert WorkspacePolicy().with_secret("gone", "api_token", None).secrets == {}


def test_a_mapping_lives_as_long_as_the_approval_that_covers_it():
    policy = document({"api_token": "A", "backup_token": "B"})
    # Disabled: gone. A plugin enabled later under the same name inherits nothing.
    assert policy.with_plugin("weather", None).secrets == {}
    again = policy.with_plugin("weather", None).with_plugin("weather", grant())
    assert again.secrets == {}
    # Approved again with a manifest that no longer names one of them.
    narrower = policy.with_plugin("weather", grant(secrets=("api_token",)))
    assert narrower.secrets == {"weather": {"api_token": "A"}}
    # Approved again, unchanged: the mappings stay.
    assert policy.with_plugin("weather", grant()).secrets == policy.secrets


def test_a_document_without_secrets_is_written_exactly_as_before_they_existed():
    plain = WorkspacePolicy.default(["calculator"])
    assert plain.to_json() == '{"version":1,"tools":{"calculator":"allow"},"plugins":{}}'
    old_grant = grant(capabilities=(), secrets=())
    assert "secrets" not in WorkspacePolicy().with_plugin("weather", old_grant).to_json()
    assert "secrets" not in plain.model_dump(mode="json")
    # And with them, it round-trips.
    text = document().to_json()
    assert '"secrets":{"weather":{"api_token":"WEATHER_TOKEN"}}' in text
    assert WorkspacePolicy.from_json(text) == document()
    # A value is never part of a policy: only a variable's name fits.
    assert CANARY not in text


@pytest.mark.parametrize(
    "secrets",
    [
        {"Weather": {"api_token": "X"}},
        {"weather": {"API-TOKEN": "X"}},
        {"weather": {"api_token": "has space"}},
        {"weather": {"api_token": "sk-" + "x" * 200}},
    ],
)
def test_a_stored_document_with_a_bad_secret_mapping_is_refused(secrets):
    text = json.dumps({"version": 1, "tools": {}, "plugins": {}, "secrets": secrets})
    with pytest.raises(ValueError):
        WorkspacePolicy.from_json(text)


# ================================================================ the manifest
def test_a_manifest_names_its_secrets_only_with_the_capability():
    ok = manifest_for(
        "weather",
        capabilities=["secrets"],
        secrets=[{"name": "api_token", "description": "The weather service's API token."}],
    )
    manifest = parse_manifest(json.dumps(ok), where="x")
    assert manifest.secret_names() == ("api_token",)

    for bad, problem in [
        (
            manifest_for("weather", secrets=[{"name": "api_token"}]),
            "does not declare the 'secrets'",
        ),
        (manifest_for("weather", capabilities=["secrets"]), "names no secret"),
        (
            manifest_for("weather", capabilities=["secrets"], secrets=[{"name": "API_TOKEN"}]),
            "invalid secret name",
        ),
        (
            manifest_for(
                "weather", capabilities=["secrets"], secrets=[{"name": "a"}, {"name": "a"}]
            ),
            "declared twice",
        ),
        (
            manifest_for(
                "weather", capabilities=["secrets"], secrets=[{"name": "a", "value": "sk-123"}]
            ),
            "Extra inputs",
        ),
    ]:
        with pytest.raises(PluginError, match=problem):
            parse_manifest(json.dumps(bad), where="x")


def test_a_manifest_without_secrets_keeps_the_digest_it_was_approved_with():
    """Approvals from before slice 2 stay valid: the new field changes the
    digest only of a manifest that uses it."""
    from tests.plugin_helpers import EXAMPLE_MODULE
    from vanthor.plugins import inspect_module

    example = inspect_module(EXAMPLE_MODULE).manifest
    assert example.secrets == ()
    assert example.digest() == EXAMPLE_DIGEST_BEFORE_SLICE_2
    with_secret = parse_manifest(
        json.dumps(manifest_for("weather", capabilities=["secrets"], secrets=[{"name": "a"}])),
        where="x",
    )
    renamed = parse_manifest(
        json.dumps(manifest_for("weather", capabilities=["secrets"], secrets=[{"name": "b"}])),
        where="x",
    )
    # Asking for a different secret is a different manifest, to be approved again.
    assert with_secret.digest() != renamed.digest()


EXAMPLE_DIGEST_BEFORE_SLICE_2 = "dc10dce4eb3f62b2373a7b73d7a42a628934ac8cc7f631b4ca56696d6537aaa6"


def test_the_broker_names_every_value_it_could_hand_out_for_redaction():
    """ADR-0020, slice 3: what a background run stores is cleaned of every
    secret of the workspace, also of one no tool was handed in that run."""
    assert broker().known_values() == {CANARY}
    # Not set, too short, or not granted and mapped: not a value it hands out.
    assert broker(environ={"OTHER": "other-value"}).known_values() == frozenset()
    assert broker(environ={"WEATHER_TOKEN": "short"}).known_values() == frozenset()
    assert broker(WorkspacePolicy()).known_values() == frozenset()
