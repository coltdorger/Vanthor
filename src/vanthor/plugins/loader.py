"""Finding, checking and loading plugins (ADR-0018).

Three separate steps, in this order, and only the last one runs plugin code:

1. :func:`discover` finds which plugins are *available*: top-level packages
   the operator named (``VANTHOR_PLUGIN_MODULES``) or that an installed
   distribution advertises (entry-point group ``vanthor.plugins``). It
   locates each package without importing it and reads its manifest.
2. The CLI compares a candidate with what a person approved for the
   workspace (the manifest digest and the code digest in the grant).
3. :func:`load` reads the package's files once, checks that they are the
   files that were approved, imports the package *from those bytes*, calls
   its ``register`` and checks what came back against the manifest.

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

**What is hashed is what runs.** Python's own import trusts a compiled cache
(``__pycache__/*.pyc``) whose header matches the source file's size and
modification time, and it would run a cache that says something else than
the source next to it. So an approved plugin is not imported by Python's
file finder. :func:`load` takes one snapshot of the package (every file's
hash, and the bytes of every ``.py`` file), compares the snapshot's digest
with the approved one, and installs a finder that serves the package and its
submodules from the snapshot alone. No bytecode is read or written, a
``.pyc`` without source and a compiled extension inside the package are not
importable, and there is no moment between "hashed" and "imported" in which
a file can be swapped: the import never goes back to the disk for code.

VANTHOR never adds to ``sys.path`` and never loads a file by path. A plugin
must already be importable.
"""

from __future__ import annotations

import hashlib
import importlib
import importlib.abc
import importlib.machinery
import importlib.metadata
import importlib.util
import json
import math
import os
import re
import stat
import sys
from collections.abc import Iterable, Mapping, Sequence
from dataclasses import dataclass, replace
from pathlib import Path
from types import CodeType, MappingProxyType, ModuleType

from pydantic import BaseModel

from vanthor.core.errors import PluginError
from vanthor.plugins.manifest import (
    MANIFEST_FILE_NAME,
    MAX_MANIFEST_BYTES,
    ConfigValue,
    PluginManifest,
    parse_manifest,
    tool_prefix,
)
from vanthor.tools.base import TOOL_NAME_PATTERN, Tool

ENTRY_POINT_GROUP = "vanthor.plugins"
# A top-level package: one identifier, no dots. A dotted name would make
# Python import the parent package just to find the child.
MODULE_NAME_PATTERN = re.compile(r"^[A-Za-z_][A-Za-z0-9_]{0,63}$")
MAX_CODE_FILES = 2000
MAX_CODE_BYTES = 64 * 1024 * 1024
# The one directory name that is not hashed. It is also never read: an
# approved plugin is compiled from its hashed source, so what a cache holds
# can't reach the process (see :class:`SnapshotFinder`).
_CACHE_DIRECTORY = "__pycache__"
_READ_CHUNK_BYTES = 1024 * 1024
# Limits on what a plugin's tool may ask of the harness and of the model's
# context. A built-in is reviewed with VANTHOR; a plugin's tool is checked.
MAX_TOOL_TIMEOUT_SECONDS = 300.0
MAX_TOOL_DESCRIPTION_CHARS = 2000
MAX_TOOL_SCHEMA_CHARS = 32_000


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


@dataclass(frozen=True, slots=True)
class Snapshot:
    """One reading of a plugin's package directory."""

    directory: Path
    digest: str
    # The bytes of every ``.py`` file, by its path inside the package
    # (``__init__.py``, ``sub/helper.py``), and of the manifest. These are
    # the bytes that were hashed, and the only bytes an approved plugin is
    # compiled from.
    sources: Mapping[str, bytes]
    # Every file of the package, hashed or kept: its path and the SHA-256 of
    # its bytes, sorted. ``digest`` is computed from exactly this list, so a
    # snapshot that travelled (to the plugin host process, ADR-0019) can be
    # checked again where it arrives.
    hashes: tuple[tuple[str, str], ...] = ()


def code_digest(directory: Path) -> str:
    """SHA-256 over every file in a plugin's package directory.

    Each file contributes its path inside the package and the hash of its
    bytes, in a fixed order, so the result changes when a file is edited,
    added, removed or renamed. That includes a ``.pyc`` lying next to the
    source. Only ``__pycache__`` directories are left out: Python rewrites
    them by itself, and :func:`load` never reads them.

    A package that contains a symbolic link, a directory junction or anything
    that is not a regular file or a directory is refused: what such an entry
    points at can't be pinned by hashing the package.

    This covers the plugin's own package. It can't cover what the package
    imports from elsewhere.
    """
    return take_snapshot(directory).digest


def take_snapshot(directory: Path) -> Snapshot:
    """Read the package at ``directory`` once: hashes of all files, bytes of sources.

    Nothing is opened before it has been looked at with ``lstat``: only a
    regular file is read, its size is counted against the budget before the
    first byte, and it is read in chunks. A FIFO, a device, a link to
    ``/dev/zero`` or a very large file therefore costs one ``lstat``.
    """
    hashes: list[tuple[str, str]] = []
    sources: dict[str, bytes] = {}
    budget = _Budget(directory)
    try:
        pending: list[tuple[str, str]] = [(os.fspath(directory), "")]
        while pending:
            path, prefix = pending.pop()
            with os.scandir(path) as entries:
                listing = sorted(entries, key=lambda entry: entry.name)
            for entry in listing:
                relative = prefix + entry.name
                info = entry.stat(follow_symlinks=False)
                if _is_link(entry, info):
                    raise PluginError(
                        f"the plugin package at {directory} contains a link ({relative}): "
                        "a plugin's files must be inside its package, so that they can be "
                        "checked"
                    )
                if stat.S_ISDIR(info.st_mode):
                    if entry.name != _CACHE_DIRECTORY:
                        pending.append((entry.path, relative + "/"))
                    continue
                if not stat.S_ISREG(info.st_mode):
                    raise PluginError(
                        f"the plugin package at {directory} contains something that is "
                        f"neither a file nor a directory ({relative})"
                    )
                budget.add_file(info.st_size)
                keep = entry.name.endswith(".py") or relative == MANIFEST_FILE_NAME
                digest, content = _read_regular_file(entry.path, budget, keep=keep)
                hashes.append((relative, digest))
                if content is not None:
                    sources[relative] = content
    except OSError as exc:
        raise PluginError(f"the plugin package at {directory} can't be read: {exc}") from exc
    ordered = tuple(sorted(hashes))
    return Snapshot(
        directory=directory,
        digest=_digest_of(ordered),
        sources=MappingProxyType(sources),
        hashes=ordered,
    )


def _digest_of(hashes: Iterable[tuple[str, str]]) -> str:
    outer = hashlib.sha256()
    for relative, digest in hashes:
        outer.update(f"{relative}\0{digest}\n".encode())
    return outer.hexdigest()


def rebuild_snapshot(
    directory: Path, hashes: Iterable[tuple[str, str]], sources: Mapping[str, bytes]
) -> Snapshot:
    """A snapshot put together again from its parts, and checked while doing so.

    The plugin host process (ADR-0019) is sent a snapshot over a pipe and
    never reads the plugin's code from the disk. It does not take the
    sender's word for the digest either: the digest is computed here from
    the file list, and every source must have the hash the list gives it.
    So the bytes the child compiles are bytes whose digest the child itself
    has computed, and the caller compares that digest with the approved one
    (:func:`load_snapshot`).
    """
    ordered = tuple(sorted((str(relative), str(digest)) for relative, digest in hashes))
    listed = dict(ordered)
    if len(listed) != len(ordered):
        raise PluginError("the plugin snapshot lists a file twice")
    for relative, content in sources.items():
        if listed.get(relative) != hashlib.sha256(content).hexdigest():
            raise PluginError(
                "the plugin snapshot holds a file whose bytes are not the ones it lists"
            )
    missing = [
        relative for relative in listed if relative.endswith(".py") and relative not in sources
    ]
    if missing:
        raise PluginError("the plugin snapshot is missing the source of a file it lists")
    return Snapshot(
        directory=directory,
        digest=_digest_of(ordered),
        sources=MappingProxyType(dict(sources)),
        hashes=ordered,
    )


class _Budget:
    """How much of a package may be read before it is "too large to check"."""

    def __init__(self, directory: Path) -> None:
        self._directory = directory
        self._files = 0
        self._declared = 0
        self._read = 0

    def _check(self, size: int) -> None:
        if self._files > MAX_CODE_FILES or size > MAX_CODE_BYTES:
            raise PluginError(
                f"the plugin package at {self._directory} is too large to check "
                f"(more than {MAX_CODE_FILES} files or {MAX_CODE_BYTES} bytes)"
            )

    def add_file(self, size: int) -> None:
        """Count a file by the size ``lstat`` reported, before it is opened."""
        self._files += 1
        self._declared += size
        self._check(self._declared)

    def add_read(self, count: int) -> None:
        """Count bytes actually read: a file can grow after it was looked at."""
        self._read += count
        self._check(self._read)


def _is_link(entry: os.DirEntry[str], info: os.stat_result) -> bool:
    """A symbolic link, or on Windows a junction or any other reparse point."""
    if stat.S_ISLNK(info.st_mode) or entry.is_junction():
        return True
    attributes = getattr(info, "st_file_attributes", 0)
    return bool(attributes & getattr(stat, "FILE_ATTRIBUTE_REPARSE_POINT", 0))


def _read_regular_file(path: str, budget: _Budget, *, keep: bool) -> tuple[str, bytes | None]:
    """The SHA-256 of the regular file at ``path``, and its bytes if ``keep``.

    The file was a regular file a moment ago. It is opened without following
    a link and without blocking, and looked at again once open, so that an
    entry swapped for a FIFO or a link in between is an error and not a hang.
    """
    flags = (
        os.O_RDONLY
        | getattr(os, "O_NOFOLLOW", 0)
        | getattr(os, "O_NONBLOCK", 0)
        | getattr(os, "O_BINARY", 0)
    )
    descriptor = os.open(path, flags)
    try:
        if not stat.S_ISREG(os.fstat(descriptor).st_mode):
            raise PluginError(f"{path} stopped being a regular file while it was being checked")
        digest = hashlib.sha256()
        chunks: list[bytes] = []
        while chunk := os.read(descriptor, _READ_CHUNK_BYTES):
            budget.add_read(len(chunk))
            digest.update(chunk)
            if keep:
                chunks.append(chunk)
    finally:
        os.close(descriptor)
    return digest.hexdigest(), b"".join(chunks) if keep else None


# ---------------------------------------------------------------- importing
class SnapshotLoader(importlib.abc.SourceLoader):
    """Loads one module of an approved plugin from the bytes that were hashed.

    ``get_code`` is overridden so that the only way to a code object is
    ``source_to_code`` over the snapshot's bytes. The inherited one would
    look for a ``.pyc`` first and write one afterwards.
    """

    def __init__(self, snapshot: Snapshot, relative: str) -> None:
        self.snapshot = snapshot
        self._source = snapshot.sources[relative]
        self._filename = os.path.join(os.fspath(snapshot.directory), *relative.split("/"))

    def get_filename(self, fullname: str) -> str:
        return self._filename

    def get_data(self, path: str | bytes) -> bytes:
        # Asked for by get_source (tracebacks, inspect). Only ever the
        # snapshot's own bytes: this loader reads nothing from the disk.
        if os.fspath(path) != self._filename:
            raise OSError(f"{path!r} is not the source of this module")
        return self._source

    def get_code(self, fullname: str) -> CodeType:
        code: CodeType = self.source_to_code(self._source, self._filename)
        return code


class SnapshotFinder(importlib.abc.MetaPathFinder):
    """Answers every import of one approved plugin package and its submodules.

    It is put first on ``sys.meta_path`` and it never says "not mine" for a
    name under its package: a name that isn't a ``.py`` file in the snapshot
    is not importable at all. If it stepped aside, Python's file finder
    would be asked next, and that one runs sourceless ``.pyc`` files,
    compiled extensions and whatever is behind a link, none of which the
    snapshot holds.
    """

    def __init__(self, module: str, snapshot: Snapshot) -> None:
        self.module = module
        self.snapshot = snapshot

    def find_spec(
        self,
        fullname: str,
        path: Sequence[str] | None,
        target: ModuleType | None = None,
    ) -> importlib.machinery.ModuleSpec | None:
        if fullname != self.module and not fullname.startswith(self.module + "."):
            return None
        inner = fullname.split(".")[1:]
        for relative, is_package in (
            ("/".join([*inner, "__init__.py"]), True),
            ("/".join(inner) + ".py", False),
        ):
            if relative in self.snapshot.sources:
                loader = SnapshotLoader(self.snapshot, relative)
                spec = importlib.machinery.ModuleSpec(
                    fullname, loader, origin=loader.get_filename(fullname), is_package=is_package
                )
                spec.has_location = True
                if is_package:
                    spec.submodule_search_locations = [os.path.dirname(loader.get_filename(""))]
                return spec
        raise ModuleNotFoundError(
            f"{fullname} is not a Python source file in the checked plugin package "
            f"{self.module} (compiled-only modules and extensions inside a plugin "
            "package are not loaded)",
            name=fullname,
        )


def _import_from_snapshot(module: str, snapshot: Snapshot, *, plugin: str) -> ModuleType:
    """Import ``module`` from ``snapshot`` and nothing else.

    A package that is already in ``sys.modules`` is looked at first:

    * Loaded here, from a snapshot with the same digest (the same plugin
      loaded twice in one process): it is used as it is.
    * Loaded here, from other files (the plugin was changed and approved
      again while this process lived): it is dropped and imported again from
      the new snapshot.
    * Anything else was put there by an import this loader did not make,
      from files nobody compared with the approval. It is refused.
    """
    present = sys.modules.get(module)
    if present is not None:
        loaded_from = _snapshot_digest_of(present)
        if loaded_from == snapshot.digest:
            return present
        if loaded_from is None:
            raise PluginError(
                f"plugin {plugin}: its package {module} was already imported in this "
                "process, and not from the files that were checked"
            )
        _forget(module)
    finder = SnapshotFinder(module, snapshot)
    sys.meta_path.insert(0, finder)
    try:
        imported = importlib.import_module(module)
    except BaseException:
        # Nothing of a plugin that failed to import stays reachable.
        _forget(module)
        raise
    if _snapshot_digest_of(imported) != snapshot.digest:
        # The package put something else in its own place while it was
        # being imported.
        _forget(module)
        raise PluginError(
            f"plugin {plugin}: the package that was imported is not the one that was "
            f"checked at {snapshot.directory}"
        )
    # The finder stays: the plugin may import one of its submodules later,
    # in a tool call, and that import must be served from the snapshot too.
    return imported


def _forget(module: str) -> None:
    """Remove the package, its submodules and its snapshot finder from this process."""
    sys.meta_path[:] = [
        finder
        for finder in sys.meta_path
        if not (isinstance(finder, SnapshotFinder) and finder.module == module)
    ]
    for name in [n for n in sys.modules if n == module or n.startswith(module + ".")]:
        del sys.modules[name]


def _snapshot_digest_of(module: ModuleType) -> str | None:
    loader = getattr(getattr(module, "__spec__", None), "loader", None)
    return loader.snapshot.digest if isinstance(loader, SnapshotLoader) else None


def load(
    candidate: PluginCandidate,
    config: Mapping[str, ConfigValue],
    *,
    approved_code_digest: str,
) -> tuple[Tool, ...]:
    """Import an approved plugin and return its tools, checked and stamped.

    ``approved_code_digest`` is the digest a person approved (the grant's).
    The package is read once here. If that reading does not have the approved
    digest nothing is imported, and if it does, the import is served from
    that reading: the code that runs is the code that was compared.

    This runs the plugin's code. Everything it returns is checked against the
    manifest, and one mismatch rejects the whole plugin: there is no state in
    which some of a plugin's tools are registered. Every failure leaves here
    as a :class:`PluginError` whose message is the harness's own words: text
    a plugin chose (an exception's message) goes into ``detail``, which a
    person is shown and the audit log is not given.
    """
    return load_snapshot(
        candidate.module,
        candidate.manifest,
        config,
        approved_snapshot(candidate, approved_code_digest=approved_code_digest),
        approved_code_digest=approved_code_digest,
    )


def approved_snapshot(candidate: PluginCandidate, *, approved_code_digest: str) -> Snapshot:
    """Read ``candidate``'s package once and refuse it unless it is the approved one."""
    snapshot = take_snapshot(candidate.directory)
    if snapshot.digest != approved_code_digest:
        raise PluginError(
            f"the files of plugin {candidate.name} at {candidate.directory} are not the "
            "files that were approved"
        )
    return snapshot


def load_snapshot(
    module_name: str,
    manifest: PluginManifest,
    config: Mapping[str, ConfigValue],
    snapshot: Snapshot,
    *,
    approved_code_digest: str,
) -> tuple[Tool, ...]:
    """Import a plugin from ``snapshot`` and return its tools, checked and stamped.

    The second half of :func:`load`, and all of what the plugin host process
    does (ADR-0019): it is handed a snapshot and never the directory. The
    digest is compared here once more, so no caller can import from a
    snapshot nobody compared with the approval.
    """
    name = manifest.name
    complete = manifest.complete_config(config)
    if snapshot.digest != approved_code_digest:
        raise PluginError(
            f"the files of plugin {name} at {snapshot.directory} are not the files that "
            "were approved"
        )
    try:
        module = _import_from_snapshot(module_name, snapshot, plugin=name)
    except PluginError:
        raise
    except Exception as exc:
        raise PluginError(
            failure_sentence("imported", name, type(exc).__name__), detail=str(exc)
        ) from exc
    register = getattr(module, "register", None)
    if not callable(register):
        raise PluginError(f"plugin {name}: package {module_name} has no register() function")
    try:
        returned = register(PluginSetup(name=name, config=MappingProxyType(dict(complete))))
        tools = list(returned)
    except Exception as exc:
        raise PluginError(
            failure_sentence("registered", name, type(exc).__name__), detail=str(exc)
        ) from exc
    try:
        return _checked_tools(manifest, tools)
    except PluginError:
        raise
    except Exception as exc:
        # An object that looks like a Tool and fails when it is looked at.
        raise PluginError(
            failure_sentence("checked", name, type(exc).__name__), detail=str(exc)
        ) from exc


# What the harness says when a plugin's own code fails while it is loaded, by
# the step that failed. The only part that is not the harness's is the name
# of the exception's type. The plugin host (ADR-0019) knows these sentences
# too: a child process reports a failure in words, and the parent repeats
# only words it recognizes as its own.
FAILURE_SENTENCES: Mapping[str, str] = MappingProxyType(
    {
        "imported": "plugin {name} could not be imported ({error})",
        "registered": "plugin {name} failed in register() ({error})",
        "checked": "plugin {name}: what register() returned could not be checked ({error})",
    }
)


def failure_sentence(step: str, name: str, error: str) -> str:
    return FAILURE_SENTENCES[step].format(name=name, error=error)


def _checked_tools(manifest: PluginManifest, tools: list[object]) -> tuple[Tool, ...]:
    name = manifest.name
    declared = {tool.name: tool for tool in manifest.tools}
    checked: dict[str, Tool] = {}
    for tool in tools:
        # Exactly Tool. A subclass could answer differently each time one of
        # its fields is read: one risk to this check and another to the policy.
        if type(tool) is not Tool:
            raise PluginError(f"plugin {name}: register() returned something that is not a Tool")
        if not isinstance(tool.name, str) or not TOOL_NAME_PATTERN.fullmatch(tool.name):
            raise PluginError(f"plugin {name}: register() returned a tool with an invalid name")
        expected = declared.get(tool.name)
        if expected is None:
            raise PluginError(
                f"plugin {name} tried to register {tool.name!r}, which its manifest "
                "does not declare"
            )
        if tool.name in checked:
            raise PluginError(f"plugin {name} registered {tool.name!r} twice")
        if tool.risk is not expected.risk or tool.requires_approval is not (
            expected.requires_approval
        ):
            raise PluginError(
                f"plugin {name}: tool {tool.name!r} is registered as risk={tool.risk.value}, "
                f"requires_approval={tool.requires_approval}, and the manifest declares "
                f"risk={expected.risk.value}, requires_approval={expected.requires_approval}"
            )
        problem = _tool_problem(tool)
        if problem is not None:
            raise PluginError(f"plugin {name}: tool {tool.name!r} {problem}")
        # Built again from its fields, so Tool's own checks run on what is
        # there now, and stamped by the loader, whatever the plugin wrote.
        # "Safe to repeat" is not a plugin's to say (ADR-0031): it would
        # take the tool out of a rule that exists for the workspace.
        checked[tool.name] = replace(tool, plugin=name, repeat_safe=False)
    missing = sorted(set(declared) - set(checked))
    if missing:
        raise PluginError(
            f"plugin {name} did not register the tool(s) its manifest declares: "
            f"{', '.join(missing)}"
        )
    return tuple(checked[tool.name] for tool in manifest.tools)


def _tool_problem(tool: Tool) -> str | None:
    """What is wrong with a plugin's tool beyond its name, risk and approval flag.

    The manifest does not declare a timeout or an argument schema, so these
    are limits, the same for every plugin: a tool can't hold a run for an
    hour, and can't put a megabyte of description or schema in front of the
    model.
    """
    timeout = tool.timeout_seconds
    if (
        isinstance(timeout, bool)
        or not isinstance(timeout, int | float)
        or not math.isfinite(timeout)
        or not 0 < timeout <= MAX_TOOL_TIMEOUT_SECONDS
    ):
        return f"must have a timeout between 0 and {MAX_TOOL_TIMEOUT_SECONDS:g} seconds"
    description = tool.description
    if (
        not isinstance(description, str)
        or not description.strip()
        or len(description) > MAX_TOOL_DESCRIPTION_CHARS
    ):
        return f"needs a description of at most {MAX_TOOL_DESCRIPTION_CHARS} characters"
    if not isinstance(tool.args_model, type) or not issubclass(tool.args_model, BaseModel):
        return "must take its arguments as a Pydantic model"
    if not callable(tool.handler):
        return "has no handler that can be called"
    if not isinstance(tool.tags, frozenset) or not all(isinstance(tag, str) for tag in tool.tags):
        return "has tags that are not a frozenset of strings"
    try:
        schema = _canonical_schema(tool)
    except Exception as exc:
        return f"has an argument schema that can't be produced ({type(exc).__name__})"
    if len(schema) > MAX_TOOL_SCHEMA_CHARS:
        return f"has an argument schema of more than {MAX_TOOL_SCHEMA_CHARS} characters"
    return None


def _canonical_schema(tool: Tool) -> str:
    """The tool's argument schema as the model will be sent it, as JSON text."""
    return json.dumps(tool.spec().input_schema, sort_keys=True, allow_nan=False)


def prefix_conflict(manifest: PluginManifest, others: Iterable[str]) -> str | None:
    """Why ``manifest``'s tool names intrude on another plugin's, or None.

    A tool's name says which plugin it belongs to: ``notes`` owns
    ``notes_*``. But ``notes-extra`` owns ``notes_extra_*``, which also
    starts with ``notes_``, so the manifest rule alone lets ``notes`` declare
    ``notes_extra_delete`` and have it read as the other plugin's tool. The
    more specific prefix wins: a plugin may not declare a tool under the
    prefix of another known plugin whose prefix extends its own. ``others``
    are the names of the plugins that are available or enabled.
    """
    own = tool_prefix(manifest.name)
    for other in sorted(set(others) - {manifest.name}):
        prefix = tool_prefix(other)
        if not prefix.startswith(own):
            continue
        for tool in manifest.tools:
            if tool.name.startswith(prefix):
                return (
                    f"plugin {manifest.name} declares the tool {tool.name}, whose name "
                    f"belongs to plugin {other} (every {prefix}* name does)"
                )
    return None
