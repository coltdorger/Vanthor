"""Tool definitions (ADR-0005).

A :class:`Tool` bundles everything the harness needs to expose and execute a
capability safely:

* a unique, constrained **name**;
* a **description** for the model;
* a Pydantic **argument model**, which is both the JSON Schema sent to the
  model and the validator applied to whatever the model sends back;
* an async or sync **handler**;
* **security metadata**: the permission scope it needs, whether it requires
  human approval, and an execution timeout.
"""

from __future__ import annotations

import re
from collections.abc import Awaitable, Callable, Mapping
from dataclasses import dataclass, field
from enum import StrEnum
from types import MappingProxyType
from typing import Any, NoReturn, final

from pydantic import BaseModel

from vanthor.core.errors import ToolRegistrationError
from vanthor.gateway.provider import ToolSpec

TOOL_NAME_PATTERN = re.compile(r"^[a-z][a-z0-9_]{0,63}$")
# A plugin's name: lowercase words joined by single dashes, at most 40
# characters (ADR-0018). It is defined here, not in ``plugins/``, because a
# tool carries the name of the plugin it came from and ``tools`` must not
# import ``plugins``.
PLUGIN_NAME_PATTERN = re.compile(r"^(?=.{1,40}$)[a-z][a-z0-9]*(-[a-z0-9]+)*$")

# The name a plugin gives a secret it needs (``api_token``). It is the name in
# the manifest, in the workspace's mapping and in ``ToolContext.secrets``.
SECRET_NAME_PATTERN = re.compile(r"^[a-z][a-z0-9_]{0,39}$")
SECRET_MASK = "**********"  # noqa: S105 - what is shown instead of a secret

ToolOutput = BaseModel | dict[str, Any] | str | int | float | bool | None
ToolHandler = Callable[..., ToolOutput | Awaitable[ToolOutput]]


class RiskLevel(StrEnum):
    """A coarse risk classification used by permission policies and audits."""

    READ_ONLY = "read_only"  # no side effects (calculator, lookups)
    LOCAL_WRITE = "local_write"  # changes local state inside a sandbox
    EXTERNAL = "external"  # talks to an external system
    DESTRUCTIVE = "destructive"  # deletes or irreversibly changes things


@final
class SecretValue:
    """A secret a tool was handed for one call (ADR-0018, slice 2).

    The value is only reachable through :meth:`reveal`. Everything that turns
    an object into text by accident shows :data:`SECRET_MASK` instead:
    ``str()``, ``repr()``, an f-string, ``%s``, a log call, a traceback's
    locals, ``json.dumps(..., default=str)``. It can't be pickled or copied
    into another object, has no length and compares equal only to itself, so
    it can't be probed either.

    This guards against a secret being written down by mistake. It is not a
    vault: code that calls ``reveal()`` has the string.
    """

    __slots__ = ("__value",)

    def __init__(self, value: str) -> None:
        if not isinstance(value, str) or not value:
            raise ValueError("a secret value must be a non-empty string")
        self.__value = value

    def __init_subclass__(cls, **kwargs: object) -> NoReturn:
        # ``@final`` only tells a type checker. A subclass could override the
        # masking, so there is none at run time either.
        raise TypeError("SecretValue can't be subclassed")

    def reveal(self) -> str:
        """The secret itself. Call it where the value is used, and keep the
        result out of return values, error messages and logs."""
        return self.__value

    def __repr__(self) -> str:
        return f"SecretValue('{SECRET_MASK}')"

    def __str__(self) -> str:
        return SECRET_MASK

    def __format__(self, spec: str) -> str:
        return format(SECRET_MASK, spec)

    def __reduce__(self) -> NoReturn:
        raise TypeError("a SecretValue can't be pickled or copied")

    def __reduce_ex__(self, protocol: object) -> NoReturn:
        raise TypeError("a SecretValue can't be pickled or copied")

    def __getstate__(self) -> NoReturn:
        # The default for a class with slots returns the slots, value included.
        raise TypeError("a SecretValue can't be pickled or copied")

    def __copy__(self) -> NoReturn:
        raise TypeError("a SecretValue can't be pickled or copied")

    def __deepcopy__(self, memo: object) -> NoReturn:
        raise TypeError("a SecretValue can't be pickled or copied")


NO_SECRETS: Mapping[str, SecretValue] = MappingProxyType({})


@dataclass(frozen=True, slots=True)
class ToolContext:
    """Information about the execution a tool runs within.

    Tools receive identity context, never the runtime itself, so a tool cannot
    reach into the harness to change its own permissions or limits.
    """

    execution_id: str
    tool_call_id: str
    user_id: str
    workspace_id: str
    # What the workspace's policy granted the plugin this tool came from
    # (ADR-0018). Set by the runtime from the policy decision for this call,
    # never by the tool or the model. Host services that hand something out
    # (the secrets broker) check it. Empty for built-in tools.
    capabilities: frozenset[str] = frozenset()
    # The secrets this call was handed, by the name the plugin's manifest
    # gives them (ADR-0018, slice 2). Resolved by the harness's broker just
    # before the call, for a plugin the workspace granted ``secrets`` and
    # only for names a person mapped there. Read-only, and empty for every
    # other tool. A name that is declared but not mapped, or whose variable
    # is not set, is simply absent. A tool never reads the environment for
    # a secret: this is the only road one arrives by.
    secrets: Mapping[str, SecretValue] = NO_SECRETS


@dataclass(frozen=True, slots=True)
class Tool:
    name: str
    description: str
    args_model: type[BaseModel]
    handler: ToolHandler
    risk: RiskLevel = RiskLevel.READ_ONLY
    requires_approval: bool = False
    timeout_seconds: float = 10.0
    tags: frozenset[str] = field(default_factory=frozenset)
    # The plugin this tool came from, or None for a built-in. The plugin
    # loader sets it after checking the tool against the plugin's manifest;
    # whatever a plugin put here itself is overwritten (ADR-0018).
    plugin: str | None = None
    # For a tool that changes something: a second call after one whose
    # outcome is not known does no harm, because the tool itself refuses a
    # change that no longer fits (``repo_write`` writes only over the exact
    # bytes it was shown) or because doing it twice is the same as doing it
    # once. Such a tool is exempt from the rule that a tool whose call
    # ended without an answer is not run again on a model's word
    # (ADR-0031). It is a claim about the handler, made in its source by
    # whoever wrote it: a plugin can't make it (the loader clears it).
    repeat_safe: bool = False

    def __post_init__(self) -> None:
        if not TOOL_NAME_PATTERN.fullmatch(self.name):
            raise ToolRegistrationError(
                f"invalid tool name {self.name!r}: must match {TOOL_NAME_PATTERN.pattern}"
            )
        if not self.description.strip():
            raise ToolRegistrationError(f"tool {self.name!r} needs a description")
        if self.timeout_seconds <= 0:
            raise ToolRegistrationError(f"tool {self.name!r} timeout must be positive")
        if self.plugin is not None and not PLUGIN_NAME_PATTERN.fullmatch(self.plugin):
            raise ToolRegistrationError(
                f"tool {self.name!r} names an invalid plugin: must match "
                f"{PLUGIN_NAME_PATTERN.pattern}"
            )
        if self.risk is RiskLevel.DESTRUCTIVE and not self.requires_approval:
            raise ToolRegistrationError(
                f"destructive tool {self.name!r} must require human approval"
            )

    @property
    def changes_something(self) -> bool:
        """Whether a call of this tool can leave something changed, by what
        the tool declares of itself: every risk but ``read_only``."""
        return self.risk is not RiskLevel.READ_ONLY

    def spec(self) -> ToolSpec:
        """The model-facing description of this tool."""
        return ToolSpec(
            name=self.name,
            description=self.description,
            input_schema=self.args_model.model_json_schema(),
        )
