"""The experimental CLI bridge must stay contained (ADR-0015).

The bridge is a recorded exception to ADR-0010 ("development tools are not
runtime dependencies") and to the ban on starting processes from ``src/``.
The exception is only acceptable while these hold:

* ``vanthor`` never imports, names or ships the experimental package;
* the bridge starts processes in exactly one module, never through a shell;
* nothing outside ``experimental/`` and the tests refers to it as a provider.

``test_security_invariants.py`` still scans ``src/vanthor`` exactly as before.
"""

import ast
import tomllib
from pathlib import Path

ROOT = Path(__file__).resolve().parents[2]
SRC = ROOT / "src" / "vanthor"
BRIDGE = ROOT / "experimental" / "vanthor_cli_bridge"
EXPERIMENTAL_NAMES = ("vanthor_cli_bridge", "experimental")


def _imports(path: Path) -> list[str]:
    names: list[str] = []
    for node in ast.walk(ast.parse(path.read_text(encoding="utf-8"))):
        if isinstance(node, ast.Import):
            names += [alias.name for alias in node.names]
        elif isinstance(node, ast.ImportFrom) and node.module:
            names.append(node.module)
    return names


def test_vanthor_never_imports_the_experimental_package():
    offenders = [
        f"{path.relative_to(SRC)}: {name}"
        for path in sorted(SRC.rglob("*.py"))
        for name in _imports(path)
        if name.split(".")[0] in EXPERIMENTAL_NAMES
    ]
    assert offenders == []


def test_vanthor_source_does_not_even_name_the_bridge():
    # Catches importlib.import_module("vanthor_cli_bridge") and a factory entry,
    # which an import scan would miss.
    offenders = [
        str(path.relative_to(SRC))
        for path in sorted(SRC.rglob("*.py"))
        if "cli_bridge" in path.read_text(encoding="utf-8").lower()
    ]
    assert offenders == []


def test_the_experimental_package_is_outside_the_vanthor_package_and_the_wheel():
    assert BRIDGE.is_dir()
    assert SRC not in BRIDGE.parents
    assert not (ROOT / "src" / "vanthor_cli_bridge").exists()

    project = tomllib.loads((ROOT / "pyproject.toml").read_text(encoding="utf-8"))
    assert project["tool"]["hatch"]["build"]["targets"]["wheel"]["packages"] == ["src/vanthor"]
    # No console script points at it either.
    assert all("cli_bridge" not in target for target in project["project"]["scripts"].values())


def test_the_bridge_starts_processes_in_one_module_and_never_through_a_shell():
    spawning: set[str] = set()
    offenders: list[str] = []
    for path in sorted(BRIDGE.rglob("*.py")):
        tree = ast.parse(path.read_text(encoding="utf-8"))
        offenders += [
            f"{path.name}: import {name}"
            for name in _imports(path)
            if name.split(".")[0] in {"subprocess", "pty", "pickle", "ctypes", "runpy"}
        ]
        for node in ast.walk(tree):
            if not isinstance(node, ast.Call):
                continue
            called = node.func.attr if isinstance(node.func, ast.Attribute) else None
            if isinstance(node.func, ast.Name):
                called = node.func.id
            if called == "create_subprocess_exec":
                spawning.add(path.name)
            elif called in {"create_subprocess_shell", "system", "popen", "Popen", "eval", "exec"}:
                offenders.append(f"{path.name}:{node.lineno} {called}()")
            if any(keyword.arg == "shell" for keyword in node.keywords):
                offenders.append(f"{path.name}:{node.lineno} shell=")
    assert offenders == []
    assert spawning == {"process.py"}


def test_the_bridge_depends_only_on_vanthor_and_the_standard_library():
    import sys

    allowed = {"vanthor", "vanthor_cli_bridge", "__future__"} | set(sys.stdlib_module_names)
    offenders = [
        f"{path.name}: {name}"
        for path in sorted(BRIDGE.rglob("*.py"))
        for name in _imports(path)
        if name.split(".")[0] not in allowed
    ]
    assert offenders == []
