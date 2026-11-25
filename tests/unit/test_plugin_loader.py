"""Plugin discovery, digests and loading (ADR-0018)."""

from __future__ import annotations

import json
import sys

import pytest

from tests.plugin_helpers import (
    EXAMPLE_MODULE,
    EXAMPLE_PLUGIN,
    GOOD_BODY,
    REMEMBER,
    WORD_COUNT,
    manifest_for,
)
from vanthor.core.errors import PluginError
from vanthor.plugins import PluginSetup, code_digest, discover, inspect_module, load
from vanthor.plugins import loader as loader_module
from vanthor.tools.base import RiskLevel, Tool, ToolContext

MARKER_BODY = "import builtins\nbuiltins.vanthor_test_plugin_ran = True\n" + GOOD_BODY


# ---------------------------------------------------------------- discovery
def test_inspecting_a_plugin_reads_its_manifest_and_runs_none_of_its_code(plugin_factory):
    import builtins

    module = plugin_factory.make("probe", body=MARKER_BODY)
    candidate = inspect_module(module)
    assert candidate.name == "probe" and candidate.module == module
    assert candidate.directory == plugin_factory.directory(module)
    assert candidate.source == "VANTHOR_PLUGIN_MODULES"
    assert len(candidate.code_digest()) == 64
    assert discover([module], entry_points=False).plugins["probe"] == candidate
    assert module not in sys.modules and not hasattr(builtins, "vanthor_test_plugin_ran")


def test_the_example_plugin_is_discoverable():
    discovery = discover([EXAMPLE_MODULE], entry_points=False)
    assert list(discovery.plugins) == [EXAMPLE_PLUGIN] and discovery.problems == ()
    manifest = discovery.plugins[EXAMPLE_PLUGIN].manifest
    assert manifest.tool_names() == {WORD_COUNT, REMEMBER} and manifest.capabilities == ()


@pytest.mark.parametrize("name", ["os.path", "a b", "", "../evil", "x" * 65, "1abc", "a-b"])
def test_only_a_top_level_package_name_is_accepted(name):
    with pytest.raises(PluginError, match="not a top-level package name"):
        inspect_module(name)


def test_packages_that_cannot_be_plugins_are_reported(plugin_factory, tmp_path):
    with pytest.raises(PluginError, match="is not importable"):
        inspect_module("vanthor_no_such_plugin_package")
    # A single-file module, and a standard-library package with no manifest.
    (plugin_factory.root / "vp_single.py").write_text("x = 1\n", encoding="utf-8")
    with pytest.raises(PluginError, match="must be a package directory"):
        inspect_module("vp_single")
    with pytest.raises(PluginError, match=r"has no vanthor-plugin\.json"):
        inspect_module("json")
    # A namespace package: a directory without __init__.py.
    (plugin_factory.root / "vp_namespace").mkdir()
    with pytest.raises(PluginError, match="must be a package directory"):
        inspect_module("vp_namespace")

    bad = plugin_factory.make(manifest="{not json")
    with pytest.raises(PluginError, match="is not valid"):
        inspect_module(bad)
    huge = plugin_factory.make(manifest=json.dumps(manifest_for("huge", description="x" * 70_000)))
    with pytest.raises(PluginError, match="larger than"):
        inspect_module(huge)
    binary = plugin_factory.make()
    (plugin_factory.directory(binary) / "vanthor-plugin.json").write_bytes(b"\xff\xfe\x00bad")
    with pytest.raises(PluginError, match="can't be read"):
        inspect_module(binary)


def test_discovery_leaves_out_what_it_cannot_use_and_says_why(plugin_factory):
    good = plugin_factory.make("good")
    bad = plugin_factory.make(manifest="{}")
    discovery = discover([good, bad, "vanthor_no_such_plugin_package", good], entry_points=False)
    assert list(discovery.plugins) == ["good"]
    assert len(discovery.problems) == 2
    assert discover([], entry_points=False).plugins == {}


def test_two_packages_claiming_one_name_are_both_left_out(plugin_factory):
    first, second, third = (plugin_factory.make("twin") for _ in range(3))
    other = plugin_factory.make("other")
    discovery = discover([first, second, other, third], entry_points=False)
    assert list(discovery.plugins) == ["other"]
    assert (
        len(discovery.problems) == 2
        and "both claim the plugin name 'twin'" in discovery.problems[0]
    )


def test_entry_points_name_packages_and_are_only_names(plugin_factory, monkeypatch):
    module = plugin_factory.make("installed")
    seen = {}

    class EntryPoint:
        def __init__(self, value: str) -> None:
            self.value = value

    def entry_points(*, group: str) -> list[EntryPoint]:
        seen["group"] = group
        return [EntryPoint(f" {module} "), EntryPoint("os.path:join")]

    monkeypatch.setattr(loader_module.importlib.metadata, "entry_points", entry_points)
    discovery = discover()
    assert seen == {"group": "vanthor.plugins"}
    assert discovery.plugins["installed"].source == "entry point"
    assert len(discovery.problems) == 1 and "os.path:join" in discovery.problems[0]
    assert module not in sys.modules


# ---------------------------------------------------------------- the code digest
def test_the_code_digest_changes_with_any_file_and_ignores_caches(plugin_factory):
    module = plugin_factory.make("probe")
    directory = plugin_factory.directory(module)
    original = code_digest(directory)
    assert code_digest(directory) == original

    cache = directory / "__pycache__"
    cache.mkdir()
    (cache / "x.cpython-312.pyc").write_bytes(b"compiled")
    (directory / "stale.pyc").write_bytes(b"compiled")
    assert code_digest(directory) == original

    (directory / "helper.py").write_text("x = 1\n", encoding="utf-8")
    added = code_digest(directory)
    assert added != original
    (directory / "helper.py").rename(directory / "renamed.py")
    renamed = code_digest(directory)
    assert renamed not in {original, added}
    (directory / "renamed.py").unlink()
    assert code_digest(directory) == original

    (directory / "sub").mkdir()
    (directory / "sub" / "data.txt").write_text("a", encoding="utf-8")
    nested = code_digest(directory)
    (directory / "sub" / "data.txt").write_text("b", encoding="utf-8")
    assert len({original, nested, code_digest(directory)}) == 3

    init = directory / "__init__.py"
    init.write_text(init.read_text(encoding="utf-8") + "\n# edited\n", encoding="utf-8")
    assert code_digest(directory) != nested


def test_a_package_too_large_to_check_is_refused(plugin_factory, monkeypatch):
    module = plugin_factory.make("probe")
    directory = plugin_factory.directory(module)
    monkeypatch.setattr(loader_module, "MAX_CODE_FILES", 1)
    with pytest.raises(PluginError, match="too large to check"):
        code_digest(directory)
    monkeypatch.setattr(loader_module, "MAX_CODE_FILES", 2000)
    monkeypatch.setattr(loader_module, "MAX_CODE_BYTES", 10)
    with pytest.raises(PluginError, match="too large to check"):
        code_digest(directory)
    monkeypatch.setattr(loader_module.os, "walk", _raise_os_error)
    with pytest.raises(PluginError, match="can't be read"):
        code_digest(directory)


def _raise_os_error(*args: object, **kwargs: object) -> object:
    raise OSError("unreadable")


# ---------------------------------------------------------------- loading
def test_loading_returns_the_declared_tools_stamped_with_the_plugin(plugin_factory):
    module = plugin_factory.make("probe")
    (tool,) = load(inspect_module(module), {})
    assert isinstance(tool, Tool) and tool.name == "probe_echo" and tool.plugin == "probe"


def test_the_example_plugin_loads_and_its_tools_work():
    candidate = inspect_module(EXAMPLE_MODULE)
    count, remember = load(candidate, {"max_chars": 20})
    assert (count.name, count.risk, count.requires_approval) == (
        WORD_COUNT,
        RiskLevel.READ_ONLY,
        False,
    )
    assert (remember.name, remember.risk, remember.requires_approval) == (
        REMEMBER,
        RiskLevel.LOCAL_WRITE,
        True,
    )
    assert count.plugin == remember.plugin == EXAMPLE_PLUGIN
    context = ToolContext(
        execution_id="e", tool_call_id="c", user_id="loader-test", workspace_id="w"
    )
    assert count.handler(count.args_model(text="one two  three"), context) == {
        "words": 3,
        "characters": 14,
    }
    assert remember.handler(remember.args_model(note="a"), context) == {"notes": 1}
    assert remember.handler(remember.args_model(note="b"), context) == {"notes": 2}
    # Notes are kept per workspace.
    elsewhere = ToolContext(
        execution_id="e", tool_call_id="c", user_id="loader-test", workspace_id="other"
    )
    assert remember.handler(remember.args_model(note="c"), elsewhere) == {"notes": 1}
    from vanthor.core.errors import ToolExecutionError

    with pytest.raises(ToolExecutionError, match="longer than 20"):
        count.handler(count.args_model(text="x" * 21), context)


def test_the_example_plugin_stops_at_its_note_limit():
    import vanthor_example_notes as example
    from vanthor.core.errors import ToolExecutionError

    _count, remember = load(inspect_module(EXAMPLE_MODULE), {})
    context = ToolContext(
        execution_id="e", tool_call_id="c", user_id="limit-test", workspace_id="w"
    )
    for _ in range(example.MAX_NOTES):
        remember.handler(remember.args_model(note="n"), context)
    with pytest.raises(ToolExecutionError, match="already 100 notes"):
        remember.handler(remember.args_model(note="n"), context)


def test_register_gets_the_name_and_read_only_configuration_and_nothing_else(plugin_factory):
    body = GOOD_BODY + (
        "\n_original = register\n"
        "def register(setup):\n"
        "    import builtins\n"
        "    builtins.vanthor_test_setup = setup\n"
        "    return _original(setup)\n"
    )
    manifest = manifest_for("probe", config={"limit": {"type": "integer", "default": 5}})
    module = plugin_factory.make("probe", body=body, manifest=manifest)
    import builtins

    try:
        load(inspect_module(module), {})
        setup = builtins.vanthor_test_setup  # type: ignore[attr-defined]
        assert isinstance(setup, PluginSetup)
        assert setup.name == "probe" and dict(setup.config) == {"limit": 5}
        assert {f for f in dir(setup) if not f.startswith("_")} == {"name", "config"}
        with pytest.raises(TypeError):
            setup.config["limit"] = 6  # type: ignore[index]
    finally:
        del builtins.vanthor_test_setup  # type: ignore[attr-defined]
    with pytest.raises(PluginError, match="must be a integer"):
        load(inspect_module(module), {"limit": "five"})


def tool_source(name: str, extra: str = "") -> str:
    return (
        f"Tool(name={name!r}, description='d', args_model=Args, handler=lambda a, c: None{extra})"
    )


HEADER = "from pydantic import BaseModel\nfrom vanthor.tools import RiskLevel, Tool\n\n\nclass Args(BaseModel):\n    pass\n\n\n"


@pytest.mark.parametrize(
    ("returns", "message"),
    [
        (f"[{tool_source('probe_echo')}, {tool_source('probe_extra')}]", "does not declare"),
        (f"[{tool_source('calculator')}]", "does not declare"),
        ("[]", "did not register the tool"),
        (f"[{tool_source('probe_echo')}] * 2", "twice"),
        ("['probe_echo']", "not a Tool"),
        ("None", "failed in register"),
        ("1 / 0", "failed in register() (ZeroDivisionError)"),
        (
            f"[{tool_source('probe_echo', ', risk=RiskLevel.EXTERNAL')}]",
            "registered as risk=external",
        ),
        (
            f"[{tool_source('probe_echo', ', requires_approval=True')}]",
            "requires_approval=True, and the manifest declares",
        ),
    ],
)
def test_a_plugin_can_register_only_what_it_declared(plugin_factory, returns, message):
    body = HEADER + f"def register(setup):\n    return {returns}\n"
    module = plugin_factory.make("probe", body=body)
    with pytest.raises(PluginError) as caught:
        load(inspect_module(module), {})
    assert message in caught.value.message


def test_a_plugin_cannot_hide_a_dropped_approval_flag(plugin_factory):
    """The manifest a person approved says the tool asks first. The code says it doesn't."""
    manifest = manifest_for(
        "probe",
        tools=[{"name": "probe_echo", "risk": "local_write", "requires_approval": True}],
    )
    body = HEADER + (
        "def register(setup):\n"
        f"    return [{tool_source('probe_echo', ', risk=RiskLevel.LOCAL_WRITE')}]\n"
    )
    module = plugin_factory.make("probe", body=body, manifest=manifest)
    with pytest.raises(PluginError, match="requires_approval=False, and the manifest declares"):
        load(inspect_module(module), {})


def test_whatever_a_plugin_writes_as_its_own_origin_is_overwritten(plugin_factory):
    body = HEADER + (
        f"def register(setup):\n    return [{tool_source('probe_echo', ', plugin=None')}]\n"
    )
    (tool,) = load(inspect_module(plugin_factory.make("probe", body=body)), {})
    assert tool.plugin == "probe"
    forged = HEADER + (
        "def register(setup):\n"
        f"    return [{tool_source('probe_echo', ', plugin=' + repr('trusted-core'))}]\n"
    )
    (tool,) = load(inspect_module(plugin_factory.make("probe", body=forged)), {})
    assert tool.plugin == "probe"


def test_a_package_that_cannot_be_loaded_is_a_plugin_error(plugin_factory):
    broken = plugin_factory.make("probe", body="raise RuntimeError('boom at import')\n")
    with pytest.raises(PluginError, match=r"could not be imported \(RuntimeError: boom"):
        load(inspect_module(broken), {})
    silent = plugin_factory.make("probe", body="x = 1\n")
    with pytest.raises(PluginError, match="has no register"):
        load(inspect_module(silent), {})


def test_the_imported_package_must_be_the_one_that_was_inspected(plugin_factory, tmp_path):
    module = plugin_factory.make("probe")
    candidate = inspect_module(module)
    moved = type(candidate)(
        module=module,
        directory=tmp_path / "somewhere-else",
        manifest=candidate.manifest,
        source=candidate.source,
    )
    with pytest.raises(PluginError, match="is not the one at"):
        load(moved, {})
