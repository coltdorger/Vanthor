"""The plugin manifest (ADR-0018)."""

from __future__ import annotations

import json

import pytest

from tests.plugin_helpers import manifest_for
from vanthor.core.errors import PluginError
from vanthor.plugins import CAPABILITIES, PluginManifest, parse_manifest, tool_prefix
from vanthor.tools.base import RiskLevel


def parse(**overrides: object) -> PluginManifest:
    return parse_manifest(json.dumps(manifest_for("my-notes") | overrides), where="test")


def test_a_valid_manifest_is_parsed():
    manifest = parse(
        capabilities=["network"],
        tools=[
            {"name": "my_notes_fetch", "risk": "external", "description": "Fetches."},
            {"name": "my_notes_wipe", "risk": "destructive", "requires_approval": True},
        ],
    )
    assert manifest.name == "my-notes" and manifest.version == "1.0.0"
    assert manifest.tool_names() == {"my_notes_fetch", "my_notes_wipe"}
    assert manifest.tools[0].risk is RiskLevel.EXTERNAL and not manifest.tools[0].requires_approval


def test_the_prefix_is_the_plugin_name_with_underscores():
    assert tool_prefix("my-notes") == "my_notes_" and tool_prefix("x") == "x_"


@pytest.mark.parametrize(
    ("overrides", "message"),
    [
        ({"manifest_version": 2}, "manifest_version"),
        ({"name": "My Notes"}, "lowercase words"),
        ({"name": "a" * 41}, "lowercase words"),
        ({"name": "-notes"}, "lowercase words"),
        ({"version": ""}, "version"),
        ({"version": "1.0 beta"}, "version"),
        ({"tools": []}, "tools"),
        ({"tools": [{"name": "calculator"}]}, "must start with 'my_notes_'"),
        ({"tools": [{"name": "my_notes_A"}]}, "invalid tool name"),
        ({"tools": [{"name": "my_notes_a"}, {"name": "my_notes_a"}]}, "declared twice"),
        ({"tools": [{"name": "my_notes_a", "risk": "nuclear"}]}, "risk"),
        ({"tools": [{"name": "my_notes_a", "risk": "destructive"}]}, "must require approval"),
        ({"tools": [{"name": "my_notes_a", "risk": "external"}]}, "'network' capability"),
        ({"capabilities": ["root"]}, "unknown capability 'root'"),
        ({"capabilities": ["network", "network"]}, "declared twice"),
        ({"config": {"Bad Key": {"type": "string"}}}, "invalid configuration key"),
        ({"config": {"k": {"type": "list"}}}, "config.k.type"),
        ({"config": {"k": {"type": "integer", "default": "seven"}}}, "default is not a integer"),
        ({"config": {"k": {"type": "integer", "default": True}}}, "default is not a integer"),
        ({"config": {"k": {"type": "string", "default": "x", "required": True}}}, "required"),
        ({"surprise": 1}, "surprise"),
        ({"tools": [{"name": "my_notes_a", "handler": "os.system"}]}, "handler"),
    ],
)
def test_an_invalid_manifest_is_refused_with_a_reason(overrides, message):
    with pytest.raises(PluginError, match="the plugin manifest test is not valid") as caught:
        parse(**overrides)
    assert message in caught.value.message


@pytest.mark.parametrize("text", ["", "not json", "[]", '"a string"', "null"])
def test_text_that_is_not_a_manifest_is_refused(text):
    with pytest.raises(PluginError, match="not valid"):
        parse_manifest(text, where="test")


def test_too_many_tools_are_refused():
    tools = [{"name": f"my_notes_t{n}"} for n in range(33)]
    with pytest.raises(PluginError):
        parse(tools=tools)


def test_the_digest_is_of_the_meaning_not_the_bytes():
    document = manifest_for("my-notes", capabilities=["network"])
    one = parse_manifest(json.dumps(document), where="a")
    two = parse_manifest(json.dumps(dict(reversed(document.items())), indent=4), where="b")
    assert one.digest() == two.digest() and len(one.digest()) == 64
    for change in (
        {"version": "1.0.1"},
        {"capabilities": []},
        {"tools": [{"name": "my_notes_echo", "risk": "local_write"}]},
        {"tools": [{"name": "my_notes_echo"}, {"name": "my_notes_more"}]},
        {"config": {"k": {"type": "string"}}},
    ):
        assert parse(**({"capabilities": ["network"]} | change)).digest() != one.digest(), change


def test_every_capability_has_a_sentence_for_the_person_asked():
    assert set(CAPABILITIES) == {"network", "filesystem.read", "filesystem.write", "secrets"}
    assert all(text.strip() for text in CAPABILITIES.values())


# ---------------------------------------------------------------- configuration
CONFIG = {
    "label": {"type": "string", "default": "notes"},
    "limit": {"type": "integer", "default": 10},
    "ratio": {"type": "number"},
    "loud": {"type": "boolean", "default": False},
    "token_name": {"type": "string", "required": True},
}


def test_command_line_text_becomes_typed_values_with_defaults():
    manifest = parse(config=CONFIG)
    config = manifest.parse_config(
        {"limit": "25", "ratio": "0.5", "loud": "TRUE", "token_name": "MY_TOKEN"}
    )
    assert config == {
        "label": "notes",
        "limit": 25,
        "ratio": 0.5,
        "loud": True,
        "token_name": "MY_TOKEN",
    }
    # An optional value with no default is simply absent.
    assert "ratio" not in manifest.parse_config({"token_name": "x"})


@pytest.mark.parametrize(
    ("raw", "message"),
    [
        ({"token_name": "x", "limit": "many"}, "'limit' must be a integer"),
        ({"token_name": "x", "limit": "2.5"}, "'limit' must be a integer"),
        ({"token_name": "x", "ratio": "nan"}, "'ratio' must be a number"),
        ({"token_name": "x", "ratio": "inf"}, "'ratio' must be a number"),
        ({"token_name": "x", "loud": "yes"}, "'loud' must be a boolean"),
        ({"token_name": "x" * 1001}, "'token_name' must be a string"),
        ({"token_name": "x", "colour": "red"}, "no configuration value 'colour'"),
        ({}, "needs the configuration value 'token_name'"),
    ],
)
def test_bad_configuration_is_refused(raw, message):
    with pytest.raises(PluginError) as caught:
        parse(config=CONFIG).parse_config(raw)
    assert message in caught.value.message


def test_stored_configuration_is_checked_again():
    manifest = parse(config=CONFIG)
    assert manifest.complete_config({"token_name": "x", "limit": 3})["limit"] == 3
    for bad in ({"token_name": "x", "limit": "3"}, {"token_name": "x", "loud": 1}, {"other": 1}):
        with pytest.raises(PluginError):
            manifest.complete_config(bad)
    assert parse().parse_config({}) == {}
    with pytest.raises(PluginError, match="it has: none"):
        parse().parse_config({"k": "v"})


# ---------------------------------------------------------------- strict parsing (L10)
@pytest.mark.parametrize(
    "overrides",
    [
        {"tools": [{"name": "my_notes_a", "requires_approval": "no"}]},
        {"tools": [{"name": "my_notes_a", "requires_approval": "false"}]},
        {"tools": [{"name": "my_notes_a", "requires_approval": "true"}]},
        {"tools": [{"name": "my_notes_a", "requires_approval": 0}]},
        {"tools": [{"name": "my_notes_a", "requires_approval": 1}]},
        {"tools": [{"name": "my_notes_a", "requires_approval": None}]},
        {"config": {"k": {"type": "string", "required": "false"}}},
        {"config": {"k": {"type": "string", "required": 1}}},
        {"manifest_version": True},
        {"manifest_version": 1.0},
        {"manifest_version": "1"},
        {"version": 1},
        {"description": 5},
    ],
)
def test_a_value_must_have_the_type_it_is_written_as(overrides):
    """Lax parsing read ``"requires_approval": "no"`` as false and ``1`` as
    true. A person reading the file sees something else than the loader."""
    with pytest.raises(PluginError, match="is not valid"):
        parse(**overrides)


def test_real_json_booleans_and_numbers_are_accepted():
    manifest = parse(
        tools=[{"name": "my_notes_a", "risk": "local_write", "requires_approval": True}],
        config={
            "flag": {"type": "boolean", "default": False},
            "count": {"type": "integer", "default": 3},
            "ratio": {"type": "number", "default": 0.5},
            "label": {"type": "string", "required": True},
        },
    )
    assert manifest.tools[0].requires_approval is True
    assert manifest.config["flag"].default is False and manifest.config["count"].default == 3
    assert manifest.config["ratio"].default == 0.5 and manifest.config["label"].required is True


def test_a_key_written_twice_is_refused():
    """JSON parsers keep the last of two equal keys: the approval flag a
    reader sees near the top could be taken back further down."""
    text = (
        '{"manifest_version": 1, "name": "my-notes", "version": "1.0.0", "tools": ['
        '{"name": "my_notes_a", "risk": "local_write", "requires_approval": true, '
        '"description": "d", "requires_approval": false}]}'
    )
    with pytest.raises(PluginError, match="the key 'requires_approval' appears twice"):
        parse_manifest(text, where="test")
    top = '{"manifest_version": 1, "name": "my-notes", "name": "other", "version": "1"}'
    with pytest.raises(PluginError, match="the key 'name' appears twice"):
        parse_manifest(top, where="test")


@pytest.mark.parametrize("constant", ["NaN", "Infinity", "-Infinity"])
def test_a_number_that_is_not_json_is_refused(constant):
    text = json.dumps(
        manifest_for("my-notes", config={"k": {"type": "number", "default": 1.5}})
    ).replace("1.5", constant)
    with pytest.raises(PluginError, match="is not a JSON value"):
        parse_manifest(text, where="test")
