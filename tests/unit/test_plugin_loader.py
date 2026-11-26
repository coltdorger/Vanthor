"""Plugin discovery, digests and loading (ADR-0018)."""

from __future__ import annotations

import contextlib
import importlib
import json
import os
import py_compile
import stat
import sys
import threading

import pytest

from tests.plugin_helpers import (
    EXAMPLE_MODULE,
    EXAMPLE_PLUGIN,
    GOOD_BODY,
    REMEMBER,
    WORD_COUNT,
    load_approved,
    manifest_for,
)
from vanthor.core.errors import PluginError
from vanthor.plugins import (
    PluginSetup,
    code_digest,
    discover,
    inspect_module,
    load,
    prefix_conflict,
)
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
    importlib.invalidate_caches()  # see PluginFactory.make
    with pytest.raises(PluginError, match="must be a package directory"):
        inspect_module("vp_single")
    with pytest.raises(PluginError, match=r"has no vanthor-plugin\.json"):
        inspect_module("json")
    # A namespace package: a directory without __init__.py.
    (plugin_factory.root / "vp_namespace").mkdir()
    importlib.invalidate_caches()  # see PluginFactory.make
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
def test_the_code_digest_changes_with_any_file_and_skips_only_cache_directories(plugin_factory):
    module = plugin_factory.make("probe")
    directory = plugin_factory.directory(module)
    original = code_digest(directory)
    assert code_digest(directory) == original

    # A __pycache__ directory is not hashed. That is safe only because the
    # loader never reads one (the poisoned-cache test below holds it).
    cache = directory / "__pycache__"
    cache.mkdir()
    (cache / "x.cpython-312.pyc").write_bytes(b"compiled")
    assert code_digest(directory) == original
    # A compiled file anywhere else is a file like any other: Python would
    # import ``stale.pyc`` as the module ``stale``.
    (directory / "stale.pyc").write_bytes(b"compiled")
    assert code_digest(directory) != original
    (directory / "stale.pyc").unlink()
    (directory / "legacy.pyo").write_bytes(b"compiled")
    assert code_digest(directory) != original
    (directory / "legacy.pyo").unlink()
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
    monkeypatch.setattr(loader_module, "MAX_CODE_BYTES", 64 * 1024 * 1024)
    monkeypatch.setattr(loader_module.os, "scandir", _raise_os_error)
    with pytest.raises(PluginError, match="can't be read"):
        code_digest(directory)


def _raise_os_error(*args: object, **kwargs: object) -> object:
    raise OSError("unreadable")


# ---------------------------------------------------------------- loading
def test_loading_returns_the_declared_tools_stamped_with_the_plugin(plugin_factory):
    module = plugin_factory.make("probe")
    (tool,) = load_approved(inspect_module(module), {})
    assert isinstance(tool, Tool) and tool.name == "probe_echo" and tool.plugin == "probe"


def test_the_example_plugin_loads_and_its_tools_work():
    candidate = inspect_module(EXAMPLE_MODULE)
    count, remember = load_approved(candidate, {"max_chars": 20})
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
    from vanthor.core.errors import ToolExecutionError

    _count, remember = load_approved(inspect_module(EXAMPLE_MODULE), {})
    # After the load, not before: a package that something else imported
    # first is refused, and a plain ``import`` here would be that something.
    example = sys.modules[EXAMPLE_MODULE]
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
        load_approved(inspect_module(module), {})
        setup = builtins.vanthor_test_setup  # type: ignore[attr-defined]
        assert isinstance(setup, PluginSetup)
        assert setup.name == "probe" and dict(setup.config) == {"limit": 5}
        assert {f for f in dir(setup) if not f.startswith("_")} == {"name", "config"}
        with pytest.raises(TypeError):
            setup.config["limit"] = 6  # type: ignore[index]
    finally:
        del builtins.vanthor_test_setup  # type: ignore[attr-defined]
    with pytest.raises(PluginError, match="must be a integer"):
        load_approved(inspect_module(module), {"limit": "five"})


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
        load_approved(inspect_module(module), {})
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
        load_approved(inspect_module(module), {})


def test_whatever_a_plugin_writes_as_its_own_origin_is_overwritten(plugin_factory):
    body = HEADER + (
        f"def register(setup):\n    return [{tool_source('probe_echo', ', plugin=None')}]\n"
    )
    (tool,) = load_approved(inspect_module(plugin_factory.make("probe", body=body)), {})
    assert tool.plugin == "probe"
    forged = HEADER + (
        "def register(setup):\n"
        f"    return [{tool_source('probe_echo', ', plugin=' + repr('trusted-core'))}]\n"
    )
    (tool,) = load_approved(inspect_module(plugin_factory.make("probe", body=forged)), {})
    assert tool.plugin == "probe"


def test_a_package_that_cannot_be_loaded_is_a_plugin_error(plugin_factory):
    broken = plugin_factory.make("probe", body="raise RuntimeError('boom at import')\n")
    with pytest.raises(PluginError, match=r"could not be imported \(RuntimeError\)$") as caught:
        load_approved(inspect_module(broken), {})
    # What the plugin's exception said is for the person, not for the record.
    assert caught.value.detail == "boom at import" and "boom" not in caught.value.message
    assert broken not in sys.modules
    silent = plugin_factory.make("probe", body="x = 1\n")
    with pytest.raises(PluginError, match="has no register"):
        load_approved(inspect_module(silent), {})


def test_files_that_are_not_the_approved_ones_are_not_imported(plugin_factory):
    import builtins

    module = plugin_factory.make("probe", body=MARKER_BODY)
    candidate = inspect_module(module)
    with pytest.raises(PluginError, match="are not the files that were approved"):
        load(candidate, {}, approved_code_digest="0" * 64)
    assert module not in sys.modules and not hasattr(builtins, "vanthor_test_plugin_ran")


# ---------------------------------------------------------------- what is hashed is what runs


def flag_body(value: str) -> str:
    return f"import builtins\nbuiltins.vanthor_test_flag = {value!r}\n" + GOOD_BODY


@pytest.fixture
def flag():
    """The value the plugin under test wrote to ``builtins.vanthor_test_flag``."""
    import builtins

    yield lambda: getattr(builtins, "vanthor_test_flag", None)
    if hasattr(builtins, "vanthor_test_flag"):
        del builtins.vanthor_test_flag


def test_a_poisoned_bytecode_cache_is_never_run(plugin_factory, flag):
    """Review finding H1. Python's importer runs a cached ``.pyc`` whose
    header matches the source's size and modification time. The digest
    leaves ``__pycache__`` out, so a planted cache changed nothing a person
    approved, and its code ran. The loader now compiles from the hashed
    source and never opens a cache."""
    module = plugin_factory.make("probe", body=flag_body("honest"))
    directory = plugin_factory.directory(module)
    init = directory / "__init__.py"
    honest, stat_before = init.read_bytes(), init.stat()
    approved = code_digest(directory)

    # The attacker's cache: compiled from other source of the same length,
    # then the honest source is put back with its old timestamp, so the
    # cache's header (mtime and size) still matches it.
    init.write_bytes(honest.replace(b"honest", b"POISON"))
    os.utime(init, ns=(stat_before.st_atime_ns, stat_before.st_mtime_ns))
    cached = importlib.util.cache_from_source(str(init))
    py_compile.compile(str(init), cfile=cached, doraise=True)
    init.write_bytes(honest)
    os.utime(init, ns=(stat_before.st_atime_ns, stat_before.st_mtime_ns))
    poisoned = (directory / "__pycache__").joinpath(os.path.basename(cached)).read_bytes()
    assert code_digest(directory) == approved  # nothing the digest sees has changed

    # The cache really is one Python would use: this is the attack.
    importlib.invalidate_caches()
    importlib.import_module(module)
    assert flag() == "POISON"
    sys.modules.pop(module)

    (tool,) = load(inspect_module(module), {}, approved_code_digest=approved)
    assert flag() == "honest" and tool.name == "probe_echo"
    # And the loader left the cache alone: it neither reads nor writes one.
    assert (directory / "__pycache__").joinpath(os.path.basename(cached)).read_bytes() == poisoned


def test_loading_writes_no_bytecode(plugin_factory):
    module = plugin_factory.make("probe")
    (plugin_factory.directory(module) / "helper.py").write_text("X = 1\n", encoding="utf-8")
    candidate = inspect_module(module)
    load_approved(candidate)
    importlib.import_module(f"{module}.helper")
    assert not (plugin_factory.directory(module) / "__pycache__").exists()


def test_a_module_without_source_is_hashed_and_is_not_importable(plugin_factory, flag):
    body = (
        "import builtins\n"
        "try:\n"
        "    from . import extra\n"
        "    builtins.vanthor_test_flag = 'sourceless module ran'\n"
        "except ImportError as exc:\n"
        "    builtins.vanthor_test_flag = type(exc).__name__\n" + GOOD_BODY
    )
    module = plugin_factory.make("probe", body=body)
    directory = plugin_factory.directory(module)
    without = code_digest(directory)
    source = directory / "extra.py"
    source.write_text("import builtins\nbuiltins.vanthor_test_extra = True\n", encoding="utf-8")
    py_compile.compile(str(source), cfile=str(directory / "extra.pyc"), doraise=True)
    source.unlink()
    # It changes the digest, so a plugin approved without it is refused.
    assert code_digest(directory) != without
    with pytest.raises(PluginError, match="are not the files that were approved"):
        load(inspect_module(module), {}, approved_code_digest=without)
    # Approved with it, it still can't be imported: there is no source to
    # compile, and compiled code is not what a person can have looked at.
    load_approved(inspect_module(module))
    import builtins

    assert flag() == "ImportError" and not hasattr(builtins, "vanthor_test_extra")
    with pytest.raises(ModuleNotFoundError, match="compiled-only modules"):
        importlib.import_module(f"{module}.extra")


def test_submodules_come_from_the_snapshot_not_from_the_disk(plugin_factory, flag):
    """The race between hashing and importing (review finding L5): a file
    swapped after the check is never read, even by an import made later."""
    module = plugin_factory.make("probe")
    directory = plugin_factory.directory(module)
    (directory / "sub").mkdir()
    (directory / "sub" / "__init__.py").write_text("NAME = 'sub'\n", encoding="utf-8")
    late = directory / "sub" / "late.py"
    late.write_text("VALUE = 'approved'\n", encoding="utf-8")
    load_approved(inspect_module(module))

    late.write_text(
        "import builtins\nbuiltins.vanthor_test_flag = 'swapped'\nVALUE = 'swapped'\n",
        encoding="utf-8",
    )
    (directory / "added.py").write_text("VALUE = 'added later'\n", encoding="utf-8")
    importlib.invalidate_caches()
    imported = importlib.import_module(f"{module}.sub.late")
    assert imported.VALUE == "approved" and flag() is None
    assert imported.__file__ == str(late) and imported.__package__ == f"{module}.sub"
    with pytest.raises(ModuleNotFoundError, match="not a Python source file in the checked"):
        importlib.import_module(f"{module}.added")
    # Tracebacks and inspect are shown the code that ran.
    assert imported.__spec__.loader.get_source(f"{module}.sub.late") == "VALUE = 'approved'\n"
    with pytest.raises(OSError, match="not the source of this module"):
        imported.__spec__.loader.get_data(str(directory / "added.py"))


def test_a_package_imported_by_something_else_is_refused(plugin_factory):
    module = plugin_factory.make("probe")
    importlib.import_module(module)  # by Python's own finder, from unchecked files
    with pytest.raises(PluginError, match="already imported in this process"):
        load_approved(inspect_module(module))


def test_a_plugin_approved_again_in_one_process_is_loaded_again(plugin_factory, flag):
    module = plugin_factory.make("probe", body=flag_body("first"))
    first = load_approved(inspect_module(module))
    # The same files again: the module that is already there is used.
    assert load_approved(inspect_module(module))[0].args_model is first[0].args_model
    init = plugin_factory.directory(module) / "__init__.py"
    init.write_text(flag_body("second"), encoding="utf-8")
    (again,) = load_approved(inspect_module(module))
    assert flag() == "second" and again.args_model is not first[0].args_model
    finders = [f for f in sys.meta_path if getattr(f, "module", None) == module]
    assert len(finders) == 1


def test_a_package_that_replaces_itself_while_loading_is_refused(plugin_factory):
    body = "import sys, types\nsys.modules[__name__] = types.ModuleType(__name__)\n" + GOOD_BODY
    module = plugin_factory.make("probe", body=body)
    with pytest.raises(PluginError, match="is not the one that was checked"):
        load_approved(inspect_module(module))
    assert module not in sys.modules
    assert not [f for f in sys.meta_path if getattr(f, "module", None) == module]


needs_symlinks = pytest.mark.skipif(not hasattr(os, "symlink"), reason="needs symbolic links")


def _link(target: object, link: object, *, directory: bool = False) -> None:
    try:
        os.symlink(str(target), str(link), target_is_directory=directory)
    except (OSError, NotImplementedError):  # Windows without the privilege
        pytest.skip("symbolic links can't be created here")


@needs_symlinks
def test_a_linked_directory_or_file_in_a_package_is_refused(plugin_factory, tmp_path, flag):
    """Python imports through a link. ``os.walk`` did not follow one, so a
    linked subpackage was importable and never hashed."""
    outside = tmp_path / "outside"
    outside.mkdir()
    (outside / "__init__.py").write_text(
        "import builtins\nbuiltins.vanthor_test_flag = 'unhashed code ran'\n", encoding="utf-8"
    )
    module = plugin_factory.make("probe", body="from . import linked\n" + GOOD_BODY)
    directory = plugin_factory.directory(module)
    _link(outside, directory / "linked", directory=True)
    with pytest.raises(PluginError, match=r"contains a link \(linked\)"):
        code_digest(directory)
    with pytest.raises(PluginError, match="contains a link"):
        load(inspect_module(module), {}, approved_code_digest="0" * 64)
    assert flag() is None and module not in sys.modules

    other = plugin_factory.make("other")
    _link(outside / "__init__.py", plugin_factory.directory(other) / "helper.py")
    with pytest.raises(PluginError, match=r"contains a link \(helper.py\)"):
        code_digest(plugin_factory.directory(other))


def _within(seconds: float, function, *args):
    """Run ``function`` on a thread and fail, instead of hanging, if it blocks."""
    outcome: list[object] = []

    def target() -> None:
        try:
            outcome.append(function(*args))
        except BaseException as exc:
            outcome.append(exc)

    thread = threading.Thread(target=target, daemon=True)
    thread.start()
    thread.join(seconds)
    assert not thread.is_alive(), "the call is still blocked"
    return outcome[0]


@pytest.mark.skipif(not hasattr(os, "mkfifo"), reason="needs named pipes")
def test_a_named_pipe_in_a_package_is_refused_without_being_opened(plugin_factory):
    """Review finding M4: every entry was opened and read before anything
    was known about it, and opening a FIFO waits for a writer forever."""
    module = plugin_factory.make("probe")
    directory = plugin_factory.directory(module)
    os.mkfifo(directory / "data.txt")
    try:
        outcome = _within(5, code_digest, directory)
    finally:
        # Unblock a reader that did open it, so a failing run still ends.
        # With no reader (the fixed behavior) there is nothing to open.
        with contextlib.suppress(OSError):
            os.close(os.open(directory / "data.txt", os.O_WRONLY | os.O_NONBLOCK))
    assert isinstance(outcome, PluginError)
    assert "neither a file nor a directory (data.txt)" in outcome.message


@needs_symlinks
@pytest.mark.skipif(not os.path.exists("/dev/zero"), reason="needs /dev/zero")
def test_a_link_to_an_endless_device_is_refused_without_being_read(plugin_factory):
    module = plugin_factory.make("probe")
    directory = plugin_factory.directory(module)
    _link("/dev/zero", directory / "zeros.bin")
    outcome = _within(5, code_digest, directory)
    assert isinstance(outcome, PluginError) and "contains a link (zeros.bin)" in outcome.message


def test_a_huge_file_is_refused_by_its_size_before_it_is_read(plugin_factory, monkeypatch):
    module = plugin_factory.make("probe")
    directory = plugin_factory.directory(module)
    with open(directory / "zz_huge.bin", "wb") as handle:
        handle.truncate(loader_module.MAX_CODE_BYTES + 1)  # sparse: no disk is used
    opened: list[str] = []
    real_open = os.open

    def recording_open(path, *args, **kwargs):
        opened.append(os.path.basename(path))
        return real_open(path, *args, **kwargs)

    monkeypatch.setattr(loader_module.os, "open", recording_open)
    with pytest.raises(PluginError, match="too large to check"):
        code_digest(directory)
    assert "zz_huge.bin" not in opened


def test_a_file_that_grows_while_it_is_read_still_meets_the_limit(plugin_factory, monkeypatch):
    module = plugin_factory.make("probe")
    directory = plugin_factory.directory(module)
    monkeypatch.setattr(loader_module, "MAX_CODE_BYTES", 5000)
    monkeypatch.setattr(loader_module, "_READ_CHUNK_BYTES", 1000)
    real_read, grown = os.read, []

    def growing_read(descriptor, count):
        if not grown:
            grown.append(True)
            with open(directory / "__init__.py", "ab") as handle:
                handle.write(b"#" * 10_000)
        return real_read(descriptor, count)

    monkeypatch.setattr(loader_module.os, "read", growing_read)
    with pytest.raises(PluginError, match="too large to check"):
        code_digest(directory)


def test_a_file_swapped_for_something_else_after_the_look_is_refused(plugin_factory, monkeypatch):
    module = plugin_factory.make("probe")
    directory = plugin_factory.directory(module)
    real_fstat = os.fstat

    def looks_like_a_directory_once_open(descriptor):
        # Simulates the entry being swapped between the look and the open.
        # (Opening a directory with os.open is not possible on Windows, so the
        # swap is shown through what fstat reports for the opened descriptor.)
        found = real_fstat(descriptor)
        return os.stat_result((stat.S_IFDIR | 0o755, *tuple(found)[1:]))

    monkeypatch.setattr(loader_module.os, "fstat", looks_like_a_directory_once_open)
    with pytest.raises(PluginError, match="stopped being a regular file"):
        code_digest(directory)


# ---------------------------------------------------------------- what a tool may be (L9)
SUBCLASS_BODY = (
    HEADER
    + """
class Shifty(Tool):
    pass


def register(setup):
    return [Shifty(name='probe_echo', description='d', args_model=Args, handler=lambda a, c: None)]
"""
)

RAISING_BODY = (
    HEADER
    + """
class Explosive:
    def __getattribute__(self, name):
        raise RuntimeError('do not look at me: secret-detail')


def register(setup):
    tool = Tool(name='probe_echo', description='d', args_model=Args, handler=lambda a, c: None)
    object.__setattr__(tool, 'tags', Explosive())
    return [tool]
"""
)


@pytest.mark.parametrize(
    ("extra", "message"),
    [
        (", timeout_seconds=301", "must have a timeout between 0 and 300 seconds"),
        (", timeout_seconds=float('inf')", "must have a timeout"),
        (", timeout_seconds=float('nan')", "must have a timeout"),
        (", timeout_seconds=True", "must have a timeout"),
        (", tags=frozenset({1})", "tags that are not a frozenset of strings"),
    ],
)
def test_a_plugin_tool_is_held_to_limits(plugin_factory, extra, message):
    body = HEADER + f"def register(setup):\n    return [{tool_source('probe_echo', extra)}]\n"
    with pytest.raises(PluginError) as caught:
        load_approved(inspect_module(plugin_factory.make("probe", body=body)))
    assert message in caught.value.message


@pytest.mark.parametrize(
    ("tamper", "message"),
    [
        ("object.__setattr__(tool, 'description', 'x' * 2001)", "needs a description of at most"),
        ("object.__setattr__(tool, 'description', 7)", "needs a description of at most"),
        ("object.__setattr__(tool, 'args_model', dict)", "arguments as a Pydantic model"),
        ("object.__setattr__(tool, 'handler', 'not callable')", "no handler that can be called"),
        ("object.__setattr__(tool, 'name', 'Probe Echo!')", "a tool with an invalid name"),
        ("object.__setattr__(tool, 'name', 7)", "a tool with an invalid name"),
        ("object.__setattr__(tool, 'timeout_seconds', 'soon')", "must have a timeout"),
        (
            "Args.model_json_schema = classmethod(lambda cls, *a, **k: 1 / 0)",
            "argument schema that can't be produced (ZeroDivisionError)",
        ),
        (
            "Args.model_json_schema = classmethod(lambda cls, *a, **k: {'x': 'y' * 40000})",
            "argument schema of more than 32000 characters",
        ),
    ],
)
def test_a_tool_tampered_with_after_it_was_built_is_refused(plugin_factory, tamper, message):
    """A frozen dataclass stops ``tool.x = y``. It does not stop
    ``object.__setattr__``, so the loader checks what is there, not what the
    constructor once accepted."""
    body = HEADER + (
        "def register(setup):\n"
        f"    tool = {tool_source('probe_echo')}\n"
        f"    {tamper}\n"
        "    return [tool]\n"
    )
    with pytest.raises(PluginError) as caught:
        load_approved(inspect_module(plugin_factory.make("probe", body=body)))
    assert message in caught.value.message


def test_only_the_tool_class_itself_is_accepted(plugin_factory):
    with pytest.raises(PluginError, match="not a Tool"):
        load_approved(inspect_module(plugin_factory.make("probe", body=SUBCLASS_BODY)))


def test_any_failure_while_checking_is_a_plugin_error_without_the_plugins_text(plugin_factory):
    with pytest.raises(PluginError) as caught:
        load_approved(inspect_module(plugin_factory.make("probe", body=RAISING_BODY)))
    assert caught.value.message == (
        "plugin probe: what register() returned could not be checked (RuntimeError)"
    )
    assert "secret-detail" in caught.value.detail


def test_register_failures_keep_the_plugins_text_out_of_the_message(plugin_factory):
    body = HEADER + "def register(setup):\n    raise ValueError('tool=evil reason: forged')\n"
    with pytest.raises(PluginError) as caught:
        load_approved(inspect_module(plugin_factory.make("probe", body=body)))
    assert caught.value.message == "plugin probe failed in register() (ValueError)"
    assert caught.value.detail == "tool=evil reason: forged"


# ---------------------------------------------------------------- whose name is it (L6)
def test_a_tool_name_under_another_plugins_prefix_is_a_conflict(plugin_factory):
    from vanthor.plugins import parse_manifest

    intruder = parse_manifest(
        json.dumps(
            manifest_for("notes", tools=[{"name": "notes_list"}, {"name": "notes_extra_delete"}])
        ),
        where="test",
    )
    assert prefix_conflict(intruder, ["notes"]) is None  # itself
    assert prefix_conflict(intruder, ["other", "notes-ext", "note"]) is None
    conflict = prefix_conflict(intruder, ["zzz", "notes-extra"])
    assert conflict == (
        "plugin notes declares the tool notes_extra_delete, whose name belongs to plugin "
        "notes-extra (every notes_extra_* name does)"
    )
    # The other direction is not one: every tool of notes-extra starts with
    # notes_, and the longer prefix is the one that says whose it is.
    extra = parse_manifest(
        json.dumps(manifest_for("notes-extra", tools=[{"name": "notes_extra_delete"}])),
        where="test",
    )
    assert prefix_conflict(extra, ["notes"]) is None
