"""Finding, checking and loading plugins (ADR-0018).

Three separate steps, in this order, and only the last one runs plugin code:

1. :func:`discover` finds which plugins are *available*: top-level packages
   the operator named (``VANTHOR_PLUGIN_MODULES``) or that an installed
   distribution advertises (entry-point group ``vanthor.plugins``). It
   locates each package without importing it and reads its manifest.
2. The CLI compares a candidate with what a person approved for the
   workspace (the manifest digest and the code digest in the grant).
3. :func:`load` imports the package, calls its ``register`` and checks what
   came back against the manifest.

What this module guarantees, and to whom:

* **To the user about the model:** a plugin's tools exist only where a person
  enabled the plugin. They are ordinary :class:`~vanthor.tools.base.Tool`
  objects in the registry, so every call goes through validation, policy,
  approval and limits like a built-in's.
* **To the user about the plugin's declaration:** the tools that get
  registered are exactly the declared ones. A plugin can't register an extra
  tool, change a tool's risk, or drop its approval flag.
* **Nothing about the plugin's code.** Importing a package runs it, inside
  this process, with everything this process can do. This module is the only
  place in VANTHOR that imports a module by a configured name, and it does so
  only for a plugin a person enabled. ``tests/security/`` holds both.

VANTHOR never adds to ``sys.path`` and never loads a file by path. A plugin
must already be importable.
"""

from __future__ import annotations

import hashlib
import importlib
import importlib.metadata
import importlib.util
import os
import re
from collections.abc import Iterable, Mapping
from dataclasses import dataclass, replace
from pathlib import Path
from types import MappingProxyType

from vanthor.core.errors import PluginError
from vanthor.plugins.manifest import (
    MANIFEST_FILE_NAME,
    MAX_MANIFEST_BYTES,
    ConfigValue,
    PluginManifest,
    parse_manifest,
)
from vanthor.tools.base import Tool

ENTRY_POINT_GROUP = "vanthor.plugins"
# A top-level package: one identifier, no dots. A dotted name would make
# Python import the parent package just to find the child.
MODULE_NAME_PATTERN = re.compile(r"^[A-Za-z_][A-Za-z0-9_]{0,63}$")
MAX_CODE_FILES = 2000
MAX_CODE_BYTES = 64 * 1024 * 1024
_SKIPPED_DIRECTORIES = frozenset({"__pycache__"})
_SKIPPED_SUFFIXES = (".pyc", ".pyo")


@dataclass(frozen=True, slots=True)
class PluginSetup:
    """What a plugin's ``register`` function is given. Nothing else.

    No registry, no policy, no runtime: a plugin returns tools and the loader
    decides what happens to them.
    """

    name: str
    # The workspace's configuration for this plugin, checked against the
    # manifest's schema, defaults filled in. Read-only.
    config: Mapping[str, ConfigValue]


@dataclass(frozen=True, slots=True)
class PluginCandidate:
    """A plugin that is available: found and readable, not imported."""

    module: str
    directory: Path
    manifest: PluginManifest
    # How it was found, for a person: "VANTHOR_PLUGIN_MODULES" or "entry point".
    source: str

    @property
    def name(self) -> str:
        return self.manifest.name

    def code_digest(self) -> str:
        return code_digest(self.directory)


@dataclass(frozen=True, slots=True)
class Discovery:
    plugins: Mapping[str, PluginCandidate]
    # One sentence per package that was named and can't be used.
    problems: tuple[str, ...]


def discover(modules: Iterable[str] = (), *, entry_points: bool = True) -> Discovery:
    """The plugins available to this process. Imports nothing.

    A package that can't be used (not found, no manifest, a bad manifest) is
    reported in ``problems`` and left out. Two packages that claim the same
    plugin name are both left out: guessing which one a person meant is how
    the wrong code gets run.
    """
    named = [(module, "VANTHOR_PLUGIN_MODULES") for module in modules]
    if entry_points:
        named += [(module, "entry point") for module in _entry_point_modules()]
    found: dict[str, PluginCandidate] = {}
    problems: list[str] = []
    clashes: set[str] = set()
    seen: set[str] = set()
    for module, source in named:
        if module in seen:
            continue
        seen.add(module)
        try:
            candidate = inspect_module(module, source=source)
        except PluginError as exc:
            problems.append(exc.message)
            continue
        other = found.get(candidate.name)
        if other is not None or candidate.name in clashes:
            clashes.add(candidate.name)
            found.pop(candidate.name, None)
            first = other.module if other is not None else "another package"
            problems.append(
                f"packages {first} and {module} both claim the plugin name "
                f"{candidate.name!r}: neither is available"
            )
            continue
        found[candidate.name] = candidate
    return Discovery(
        plugins=MappingProxyType(dict(sorted(found.items()))), problems=tuple(problems)
    )


def _entry_point_modules() -> list[str]:
    return sorted(
        {entry.value.strip() for entry in importlib.metadata.entry_points(group=ENTRY_POINT_GROUP)}
    )


def inspect_module(module: str, *, source: str = "VANTHOR_PLUGIN_MODULES") -> PluginCandidate:
    """Locate the package ``module`` and read its manifest, without importing it."""
    if not MODULE_NAME_PATTERN.fullmatch(module):
        raise PluginError(
            f"plugin package {module!r} is not a top-level package name "
            "(one Python identifier, no dots)"
        )
    try:
        # For a top-level name this asks the import system where the package
        # is and runs none of its code.
        spec = importlib.util.find_spec(module)
    except (ImportError, ValueError) as exc:
        raise PluginError(f"plugin package {module} can't be located: {exc}") from exc
    if spec is None:
        raise PluginError(
            f"plugin package {module} is not importable: install it, or put its parent "
            "directory on PYTHONPATH"
        )
    origin = Path(spec.origin) if spec.origin else None
    if origin is None or origin.name != "__init__.py" or not origin.is_file():
        raise PluginError(
            f"plugin package {module} must be a package directory with an __init__.py "
            "(not a single module, a namespace package or a zip file)"
        )
    directory = origin.parent
    manifest_path = directory / MANIFEST_FILE_NAME
    try:
        if not manifest_path.is_file():
            raise PluginError(f"plugin package {module} has no {MANIFEST_FILE_NAME}")
        if manifest_path.stat().st_size > MAX_MANIFEST_BYTES:
            raise PluginError(
                f"the plugin manifest {manifest_path} is larger than {MAX_MANIFEST_BYTES} bytes"
            )
        text = manifest_path.read_text(encoding="utf-8")
    except (OSError, UnicodeDecodeError) as exc:
        raise PluginError(f"the plugin manifest {manifest_path} can't be read: {exc}") from exc
    return PluginCandidate(
        module=module,
        directory=directory,
        manifest=parse_manifest(text, where=str(manifest_path)),
        source=source,
    )


def code_digest(directory: Path) -> str:
    """SHA-256 over every file in a plugin's package directory.

    Each file contributes its path inside the package and the hash of its
    bytes, in a fixed order, so the result changes when a file is edited,
    added, removed or renamed. Compiled caches are left out: Python rewrites
    them by itself.

    This covers the plugin's own package. It can't cover what the package
    imports from elsewhere.
    """
    entries: list[tuple[str, str]] = []
    total = 0
    try:
        for root, directories, files in os.walk(directory, followlinks=False):
            directories[:] = sorted(d for d in directories if d not in _SKIPPED_DIRECTORIES)
            for name in sorted(files):
                if name.endswith(_SKIPPED_SUFFIXES):
                    continue
                path = Path(root) / name
                content = path.read_bytes()
                total += len(content)
                if len(entries) >= MAX_CODE_FILES or total > MAX_CODE_BYTES:
                    raise PluginError(
                        f"the plugin package at {directory} is too large to check "
                        f"(more than {MAX_CODE_FILES} files or {MAX_CODE_BYTES} bytes)"
                    )
                relative = path.relative_to(directory).as_posix()
                entries.append((relative, hashlib.sha256(content).hexdigest()))
    except OSError as exc:
        raise PluginError(f"the plugin package at {directory} can't be read: {exc}") from exc
    outer = hashlib.sha256()
    for relative, digest in sorted(entries):
        outer.update(f"{relative}\0{digest}\n".encode())
    return outer.hexdigest()


def load(candidate: PluginCandidate, config: Mapping[str, ConfigValue]) -> tuple[Tool, ...]:
    """Import an approved plugin and return its tools, checked and stamped.

    The caller has already decided that this candidate is the plugin a person
    approved. This runs the plugin's code. Everything it returns is checked
    against the manifest, and one mismatch rejects the whole plugin: there is
    no state in which some of a plugin's tools are registered.
    """
    manifest = candidate.manifest
    name = manifest.name
    complete = manifest.complete_config(config)
    try:
        module = importlib.import_module(candidate.module)
    except Exception as exc:
        raise PluginError(
            f"plugin {name} could not be imported ({type(exc).__name__}: {exc})"
        ) from exc
    # The package that was imported must be the one that was located and
    # hashed. A different file means sys.path changed in between.
    imported = getattr(module, "__file__", None)
    if imported is None or not _same_directory(Path(imported).parent, candidate.directory):
        raise PluginError(
            f"plugin {name}: the package that was imported is not the one at {candidate.directory}"
        )
    register = getattr(module, "register", None)
    if not callable(register):
        raise PluginError(f"plugin {name}: package {candidate.module} has no register() function")
    try:
        returned = register(PluginSetup(name=name, config=MappingProxyType(dict(complete))))
        tools = list(returned)
    except Exception as exc:
        raise PluginError(f"plugin {name} failed in register() ({type(exc).__name__})") from exc

    declared = {tool.name: tool for tool in manifest.tools}
    checked: dict[str, Tool] = {}
    for tool in tools:
        if not isinstance(tool, Tool):
            raise PluginError(f"plugin {name}: register() returned something that is not a Tool")
        expected = declared.get(tool.name)
        if expected is None:
            raise PluginError(
                f"plugin {name} tried to register {tool.name!r}, which its manifest "
                "does not declare"
            )
        if tool.name in checked:
            raise PluginError(f"plugin {name} registered {tool.name!r} twice")
        if tool.risk is not expected.risk or tool.requires_approval != expected.requires_approval:
            raise PluginError(
                f"plugin {name}: tool {tool.name!r} is registered as risk={tool.risk.value}, "
                f"requires_approval={tool.requires_approval}, and the manifest declares "
                f"risk={expected.risk.value}, requires_approval={expected.requires_approval}"
            )
        # Stamped by the loader, whatever the plugin wrote there.
        checked[tool.name] = replace(tool, plugin=name)
    missing = sorted(set(declared) - set(checked))
    if missing:
        raise PluginError(
            f"plugin {name} did not register the tool(s) its manifest declares: "
            f"{', '.join(missing)}"
        )
    return tuple(checked[tool.name] for tool in manifest.tools)


def _same_directory(left: Path, right: Path) -> bool:
    try:
        return left.resolve() == right.resolve()
    except OSError:
        return False
