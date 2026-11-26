"""The plugin manifest (ADR-0018).

A plugin describes itself in a JSON file, ``vanthor-plugin.json``, next to
its package's ``__init__.py``. The file is *data*: VANTHOR reads it to show a
person what a plugin wants before any of the plugin's code has run, and again
at every load to check that the plugin is still the one that was approved.

What the manifest declares, the loader enforces (:mod:`vanthor.plugins.loader`):
a plugin can register exactly the tools named here, with exactly this risk
and approval flag, and nothing else.

**Capabilities are a closed list.** A manifest that names one this version
doesn't know is refused, because granting it would be granting nothing
anyone can describe. In an in-process plugin a capability is a declaration a
person consents to and a key that host services check. It is not a sandbox:
see the ADR for what that would take.
"""

from __future__ import annotations

import hashlib
import json
import re
from collections.abc import Mapping
from types import MappingProxyType
from typing import Literal, Self

from pydantic import (
    BaseModel,
    ConfigDict,
    Field,
    ValidationError,
    field_validator,
    model_validator,
)

from vanthor.core.errors import PluginError
from vanthor.tools.base import (
    PLUGIN_NAME_PATTERN,
    SECRET_NAME_PATTERN,
    TOOL_NAME_PATTERN,
    RiskLevel,
)

MANIFEST_FILE_NAME = "vanthor-plugin.json"
MAX_MANIFEST_BYTES = 64 * 1024
MAX_TOOLS = 32
MAX_SECRETS = 16
CONFIG_KEY_PATTERN = re.compile(r"^[a-z][a-z0-9_]{0,39}$")
MAX_CONFIG_STRING_CHARS = 1000

# Every capability a manifest may ask for, with the sentence a person is
# shown when they are asked to grant it.
CAPABILITIES: Mapping[str, str] = MappingProxyType(
    {
        "network": "talks to other systems over the network",
        "filesystem.read": "reads files on this computer",
        "filesystem.write": "creates or changes files on this computer",
        "secrets": "is handed the secrets it names below, once you map them for this workspace",
    }
)

ConfigValue = str | int | float | bool
ConfigType = Literal["string", "integer", "number", "boolean"]


class _Frozen(BaseModel):
    model_config = ConfigDict(frozen=True, extra="forbid")


class ManifestTool(_Frozen):
    """One tool a plugin says it will register."""

    name: str = Field(max_length=64)
    risk: RiskLevel = RiskLevel.READ_ONLY
    requires_approval: bool = False
    description: str = Field(default="", max_length=300)


class ManifestSecret(_Frozen):
    """One secret a plugin asks to be handed (ADR-0018, slice 2).

    A name and a sentence, nothing else: which value it gets is decided by a
    person, per workspace, with ``vanthor secrets map``.
    """

    name: str = Field(max_length=40)
    description: str = Field(default="", max_length=300)


class ConfigField(_Frozen):
    """One configuration value a plugin accepts."""

    type: ConfigType
    description: str = Field(default="", max_length=300)
    default: ConfigValue | None = None
    required: bool = False

    @model_validator(mode="after")
    def _default_has_the_declared_type(self) -> Self:
        if self.default is not None and not _has_type(self.default, self.type):
            raise ValueError(f"the default is not a {self.type}")
        if self.required and self.default is not None:
            raise ValueError("a required value can't also have a default")
        return self


class PluginManifest(_Frozen):
    manifest_version: Literal[1]
    name: str
    version: str = Field(min_length=1, max_length=32, pattern=r"^[0-9A-Za-z][0-9A-Za-z.+_-]*$")
    description: str = Field(default="", max_length=500)
    tools: tuple[ManifestTool, ...] = Field(min_length=1, max_length=MAX_TOOLS)
    capabilities: tuple[str, ...] = ()
    # The secrets the plugin wants to be handed, by name. Only a plugin that
    # declares the ``secrets`` capability may name any, and one that declares
    # it must say which.
    secrets: tuple[ManifestSecret, ...] = Field(default=(), max_length=MAX_SECRETS)
    config: dict[str, ConfigField] = Field(default_factory=dict)

    @field_validator("manifest_version", mode="before")
    @classmethod
    def _version_is_an_integer(cls, value: object) -> object:
        # Literal[1] compares by equality, and True == 1 == 1.0 in Python.
        if type(value) is not int:
            raise ValueError("manifest_version must be the number 1")
        return value

    @model_validator(mode="after")
    def _consistent(self) -> Self:
        if not PLUGIN_NAME_PATTERN.fullmatch(self.name):
            raise ValueError(
                "name must be lowercase words joined by single dashes, at most 40 characters"
            )
        prefix = tool_prefix(self.name)
        names = [tool.name for tool in self.tools]
        if len(set(names)) != len(names):
            raise ValueError("a tool is declared twice")
        for tool in self.tools:
            if not TOOL_NAME_PATTERN.fullmatch(tool.name):
                raise ValueError(f"invalid tool name {tool.name!r}")
            # The prefix is what lets anyone tell from a tool's name which
            # plugin it belongs to, and what stops a plugin from choosing a
            # name that reads like a built-in ("calculator2").
            if not tool.name.startswith(prefix):
                raise ValueError(f"tool {tool.name!r} must start with {prefix!r}")
            if tool.risk is RiskLevel.DESTRUCTIVE and not tool.requires_approval:
                raise ValueError(f"destructive tool {tool.name!r} must require approval")
            if tool.risk is RiskLevel.EXTERNAL and "network" not in self.capabilities:
                raise ValueError(
                    f"tool {tool.name!r} has risk 'external' but the plugin does not "
                    "declare the 'network' capability"
                )
        if len(set(self.capabilities)) != len(self.capabilities):
            raise ValueError("a capability is declared twice")
        for capability in self.capabilities:
            if capability not in CAPABILITIES:
                raise ValueError(
                    f"unknown capability {capability!r} (known: {', '.join(sorted(CAPABILITIES))})"
                )
        for key in self.config:
            if not CONFIG_KEY_PATTERN.fullmatch(key):
                raise ValueError(f"invalid configuration key {key!r}")
        secret_names = [secret.name for secret in self.secrets]
        if len(set(secret_names)) != len(secret_names):
            raise ValueError("a secret is declared twice")
        for secret_name in secret_names:
            if not SECRET_NAME_PATTERN.fullmatch(secret_name):
                raise ValueError(f"invalid secret name {secret_name!r}")
        if secret_names and "secrets" not in self.capabilities:
            raise ValueError(
                "the plugin names secrets but does not declare the 'secrets' capability"
            )
        if "secrets" in self.capabilities and not secret_names:
            raise ValueError(
                "the plugin declares the 'secrets' capability but names no secret: a person "
                "can't be asked to grant secrets nobody can list"
            )
        return self

    def digest(self) -> str:
        """SHA-256 of the manifest's meaning, not of the file's bytes.

        Reformatting the file or reordering its keys doesn't change it.
        Changing anything a person was shown does.
        """
        data = self.model_dump(mode="json")
        if not self.secrets:
            # The field arrived after plugins had been approved. A manifest
            # without secrets keeps the digest it had, so those approvals
            # stay valid.
            del data["secrets"]
        canonical = json.dumps(data, sort_keys=True, separators=(",", ":"), ensure_ascii=True)
        return hashlib.sha256(canonical.encode("ascii")).hexdigest()

    def tool_names(self) -> frozenset[str]:
        return frozenset(tool.name for tool in self.tools)

    def secret_names(self) -> tuple[str, ...]:
        return tuple(sorted(secret.name for secret in self.secrets))

    # ---------------------------------------------------------------- config
    def parse_config(self, raw: Mapping[str, str]) -> dict[str, ConfigValue]:
        """Turn ``key=value`` text from the command line into typed values."""
        typed: dict[str, ConfigValue] = {}
        for key, text in raw.items():
            field = self.config.get(key)
            if field is None:
                known = ", ".join(sorted(self.config)) or "none"
                raise PluginError(
                    f"plugin {self.name} has no configuration value {key!r} (it has: {known})"
                )
            typed[key] = _parse(key, text, field.type)
        return self.complete_config(typed)

    def complete_config(self, values: Mapping[str, ConfigValue]) -> dict[str, ConfigValue]:
        """``values`` checked against the schema, with the defaults filled in."""
        for key in values:
            if key not in self.config:
                raise PluginError(f"plugin {self.name} has no configuration value {key!r}")
        complete: dict[str, ConfigValue] = {}
        for key, field in sorted(self.config.items()):
            value = values.get(key, field.default)
            if value is None:
                if field.required:
                    raise PluginError(
                        f"plugin {self.name} needs the configuration value {key!r} "
                        f"(--set {key}=...)"
                    )
                continue
            if not _has_type(value, field.type):
                raise PluginError(
                    f"configuration value {key!r} of plugin {self.name} must be a {field.type}"
                )
            complete[key] = value
        return complete


def tool_prefix(plugin_name: str) -> str:
    """The prefix every tool of ``plugin_name`` carries: ``my-notes`` owns ``my_notes_*``."""
    return plugin_name.replace("-", "_") + "_"


def parse_manifest(text: str, *, where: str) -> PluginManifest:
    """Validate manifest JSON. ``where`` names the file in error messages.

    Strictly, because a person approves what the manifest says:

    * **A value has the type it is written as.** ``"requires_approval":
      "no"`` is not quietly read as ``false``, and ``"false"`` in quotes is
      not a boolean either. A flag that is not the JSON ``true`` or ``false``
      is an error.
    * **A key appears once.** JSON parsers keep the last of two equal keys,
      so a file could show ``"requires_approval": true`` near the top and
      take it back further down, where a reader has stopped looking.
    """
    try:
        json.loads(text, object_pairs_hook=_no_duplicate_keys, parse_constant=_no_constant)
    except _ManifestProblem as exc:
        raise PluginError(f"the plugin manifest {where} is not valid: {exc}") from exc
    except (ValueError, RecursionError) as exc:
        raise PluginError(f"the plugin manifest {where} is not valid: it is not JSON") from exc
    try:
        return PluginManifest.model_validate_json(text, strict=True)
    except ValidationError as exc:
        problems = "; ".join(
            f"{'.'.join(str(part) for part in error['loc']) or 'manifest'}: {error['msg']}"
            for error in exc.errors()[:5]
        )
        raise PluginError(f"the plugin manifest {where} is not valid: {problems}") from exc


class _ManifestProblem(ValueError):
    pass


def _no_duplicate_keys(pairs: list[tuple[str, object]]) -> dict[str, object]:
    seen: dict[str, object] = {}
    for key, value in pairs:
        if key in seen:
            raise _ManifestProblem(f"the key {key[:60]!r} appears twice in one object")
        seen[key] = value
    return seen


def _no_constant(name: str) -> object:
    raise _ManifestProblem(f"{name} is not a JSON value")


def _has_type(value: object, kind: ConfigType) -> bool:
    # bool is an int in Python, and "true" must not pass for the number 1.
    if kind == "boolean":
        return isinstance(value, bool)
    if isinstance(value, bool):
        return False
    if kind == "string":
        return isinstance(value, str) and len(value) <= MAX_CONFIG_STRING_CHARS
    if kind == "integer":
        return isinstance(value, int)
    return isinstance(value, int | float) and value == value and abs(value) != float("inf")


def _parse(key: str, text: str, kind: ConfigType) -> ConfigValue:
    problem = PluginError(f"configuration value {key!r} must be a {kind}")
    if kind == "string":
        if len(text) > MAX_CONFIG_STRING_CHARS:
            raise problem
        return text
    if kind == "boolean":
        if text.lower() in {"true", "false"}:
            return text.lower() == "true"
        raise problem
    try:
        value: ConfigValue = int(text) if kind == "integer" else float(text)
    except ValueError:
        raise problem from None
    if not _has_type(value, kind):
        raise problem
    return value
