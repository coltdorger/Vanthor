"""The application layer (ADR-0032): what it may reach, and who may reach it."""

from __future__ import annotations

import ast
from pathlib import Path

import vanthor

SRC = Path(vanthor.__file__).parent
FILES = sorted((SRC / "application").rglob("*.py"))
# The packages whose types a turn is made of. ``memory`` only by its
# protocols and plain types: never a SQLite adapter.
MAY_IMPORT = ("application", "context", "core", "gateway", "memory", "observability", "runtime")
MAY_IMPORT += ("security", "tools")


def _imports(path: Path) -> set[str]:
    found: set[str] = set()
    for node in ast.walk(ast.parse(path.read_text(encoding="utf-8"))):
        if isinstance(node, ast.Import):
            found.update(alias.name for alias in node.names)
        elif isinstance(node, ast.ImportFrom):
            assert not node.level, f"{path.name}: a relative import would not be seen here"
            found.add(node.module or "")
            found.update(f"{node.module}.{alias.name}" for alias in node.names)
    return found


def test_it_imports_what_a_turn_is_made_of_and_no_store_or_interface():
    assert FILES
    for path in FILES:
        for name in _imports(path):
            if name == "vanthor" or name.startswith("vanthor."):
                package = name.split(".")[1]
                assert package in MAY_IMPORT, (path.name, name)
                assert "sqlite" not in name, (path.name, name)


def test_it_touches_no_file_no_setting_no_process_and_no_terminal():
    modules = {
        name.split(".")[0]
        for path in FILES
        for name in _imports(path)
        if not name.startswith("vanthor")
    }
    # None of these opens anything. ``hashlib`` makes the anchor of a message.
    allowed = {"__future__", "asyncio", "collections", "dataclasses", "enum"}
    assert modules <= allowed | {"contextlib", "datetime", "hashlib", "typing"}
    for path in FILES:
        called = {
            node.func.id
            for node in ast.walk(ast.parse(path.read_text(encoding="utf-8")))
            if isinstance(node, ast.Call) and isinstance(node.func, ast.Name)
        }
        assert called.isdisjoint({"open", "print", "input", "exec", "eval", "__import__"})


def test_only_the_interfaces_import_it():
    for path in sorted(SRC.rglob("*.py")):
        if path.relative_to(SRC).parts[0] in {"cli", "application"}:
            continue
        assert not any(name.startswith("vanthor.application") for name in _imports_any(path)), path


# What a run is put together from, and the files that may do it: the turn,
# and the run that writes a summary. ``context`` and ``runtime/agent.py``
# define these classes and may name them.
TURN, SUMMARY = "application/turn.py", "application/assistant_memory.py"
BUILT_BY = {
    "AgentRuntime": {TURN, SUMMARY},
    "ExecutionPolicy": {TURN},
    "ContextBuilder": {TURN},
    "ChatContextBuilder": {TURN},
    "SummaryContextBuilder": {SUMMARY},
}
DEFINED_IN = ("context/", "runtime/agent.py", "security/execution.py")
# These two only hand the name on.
REEXPORTED = ("runtime/__init__.py", "security/__init__.py")


def _names(path: Path) -> set[str]:
    """Every name a file uses, also as ``module.Name`` or ``import Name as x``."""
    found: set[str] = set()
    for node in ast.walk(ast.parse(path.read_text(encoding="utf-8"))):
        if isinstance(node, ast.Name):
            found.add(node.id)
        elif isinstance(node, ast.Attribute):
            found.add(node.attr)
        elif isinstance(node, ast.ImportFrom):
            found.update(alias.name for alias in node.names)
    return found


def test_a_run_is_put_together_in_one_place():
    """Since item A6 no interface has wiring of its own. A copy loses a part
    without a sign: ``chat eval`` had one, and told the model about a tool
    that it did not offer."""
    used: dict[str, set[str]] = {name: set() for name in BUILT_BY}
    for path in sorted(SRC.rglob("*.py")):
        where = path.relative_to(SRC).as_posix()
        if where.startswith(DEFINED_IN) or where in REEXPORTED:
            continue
        for name in _names(path) & set(BUILT_BY):
            used[name].add(where)
    assert used == BUILT_BY


def _imports_any(path: Path) -> set[str]:
    return {
        node.module or ""
        for node in ast.walk(ast.parse(path.read_text(encoding="utf-8")))
        if isinstance(node, ast.ImportFrom)
    } | {
        alias.name
        for node in ast.walk(ast.parse(path.read_text(encoding="utf-8")))
        if isinstance(node, ast.Import)
        for alias in node.names
    }
