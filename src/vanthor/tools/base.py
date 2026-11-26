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
from collections.abc import Awaitable, Callable
from dataclasses import dataclass, field
from enum import StrEnum
from typing import Any

from pydantic import BaseModel

from vanthor.core.errors import ToolRegistrationError
from vanthor.gateway.provider import ToolSpec

TOOL_NAME_PATTERN = re.compile(r"^[a-z][a-z0-9_]{0,63}$")
# A plugin's name: lowercase words joined by single dashes, at most 40
# characters (ADR-0018). It is defined here, not in ``plugins/``, because a
# tool carries the name of the plugin it came from and ``tools`` must not
# import ``plugins``.
PLUGIN_NAME_PATTERN = re.compile(r"^(?=.{1,40}$)[a-z][a-z0-9]*(-[a-z0-9]+)*$")

ToolOutput = BaseModel | dict[str, Any] | str | int | float | bool | None
ToolHandler = Callable[..., ToolOutput | Awaitable[ToolOutput]]


class RiskLevel(StrEnum):
    """A coarse risk classification used by permission policies and audits."""

    READ_ONLY = "read_only"  # no side effects (calculator, lookups)
    LOCAL_WRITE = "local_write"  # changes local state inside a sandbox
    EXTERNAL = "external"  # talks to an external system
    DESTRUCTIVE = "destructive"  # deletes or irreversibly changes things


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
    # (a secret, later) check it. Empty for built-in tools.
    capabilities: frozenset[str] = frozenset()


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

    def spec(self) -> ToolSpec:
        """The model-facing description of this tool."""
        return ToolSpec(
            name=self.name,
            description=self.description,
            input_schema=self.args_model.model_json_schema(),
        )
