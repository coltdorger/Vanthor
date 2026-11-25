"""Per-workspace permission policy (ADR-0018).

A workspace's policy is one document: which tools have a rule, and which
plugins a person enabled there and with what. :class:`WorkspacePolicy` is the
document. :class:`WorkspacePermissionPolicy` is what the runtime asks.

Rules of the design:

* **Default deny, at every step.** A tool with no rule is denied. A plugin
  tool whose plugin is not enabled in *this* document is denied even if a
  rule for it exists.
* **A policy belongs to one scope.** The evaluator is built for one user and
  workspace and denies every request that names another. A policy object that
  finds its way into a run for a different workspace grants nothing there.
* **Evaluation is pure.** No I/O, no clock, no state. The document is loaded
  once, before the run, by the CLI. Nothing a model emits reaches it: this
  module has no function that takes text and returns a policy, other than
  :meth:`WorkspacePolicy.from_json`, which the CLI calls on what the policy
  store returned.
* **The document is only ever replaced, never edited in place.** The
  ``with_*`` methods return a new one, and storing it is the CLI's job,
  together with an audit record.
"""

from __future__ import annotations

from collections.abc import Iterable
from enum import StrEnum
from typing import Literal, Self

from pydantic import BaseModel, ConfigDict, Field, ValidationError

from vanthor.security.policy import Decision, PolicyDecision, PolicyRequest
from vanthor.tools.base import PLUGIN_NAME_PATTERN, TOOL_NAME_PATTERN, Tool

DIGEST_PATTERN = r"^[0-9a-f]{64}$"
ConfigValue = str | int | float | bool


class ToolRule(StrEnum):
    """What a workspace says about one tool. No rule at all means deny."""

    ALLOW = "allow"
    # Granted, and a human is asked for every call.
    APPROVAL = "approval"


class _Frozen(BaseModel):
    model_config = ConfigDict(frozen=True, extra="forbid")


class PluginGrant(_Frozen):
    """What a person approved when they enabled a plugin in a workspace.

    The two digests pin the approval to what was on disk at that moment. A
    plugin whose manifest or code has changed since is not the plugin that
    was approved, and it is not loaded until someone enables it again.
    """

    # The top-level Python package the plugin was found in.
    module: str = Field(pattern=r"^[A-Za-z_][A-Za-z0-9_]{0,63}$")
    version: str = Field(min_length=1, max_length=32)
    manifest_digest: str = Field(pattern=DIGEST_PATTERN)
    code_digest: str = Field(pattern=DIGEST_PATTERN)
    # The tools the approved manifest declares. A plugin's tool that is not
    # in this list was not part of what the person said yes to.
    tools: tuple[str, ...] = ()
    capabilities: tuple[str, ...] = ()
    config: dict[str, ConfigValue] = Field(default_factory=dict)


class WorkspacePolicy(_Frozen):
    """One workspace's policy document."""

    version: Literal[1] = 1
    tools: dict[str, ToolRule] = Field(default_factory=dict)
    plugins: dict[str, PluginGrant] = Field(default_factory=dict)

    @classmethod
    def default(cls, allowed_tools: Iterable[str]) -> WorkspacePolicy:
        """The policy of a workspace that has never stored one: the given
        tools are allowed and no plugin is enabled."""
        return cls(tools={name: ToolRule.ALLOW for name in sorted(set(allowed_tools))})

    @classmethod
    def from_json(cls, document: str) -> WorkspacePolicy:
        """Validate a stored document. Raises ``ValueError`` if it isn't one."""
        try:
            policy = cls.model_validate_json(document)
        except ValidationError as exc:
            raise ValueError(
                f"not a valid workspace policy ({exc.error_count()} problem(s))"
            ) from exc
        for name in policy.tools:
            if not TOOL_NAME_PATTERN.fullmatch(name):
                raise ValueError("a workspace policy names an invalid tool")
        for name in policy.plugins:
            if not PLUGIN_NAME_PATTERN.fullmatch(name):
                raise ValueError("a workspace policy names an invalid plugin")
        return policy

    def to_json(self) -> str:
        return self.model_dump_json()

    def with_tool(self, name: str, rule: ToolRule | None) -> Self:
        """A copy with ``name`` given ``rule``, or with its rule removed."""
        if not TOOL_NAME_PATTERN.fullmatch(name):
            raise ValueError(f"invalid tool name {name!r}")
        tools = {key: value for key, value in self.tools.items() if key != name}
        if rule is not None:
            tools[name] = rule
        return self.model_copy(update={"tools": dict(sorted(tools.items()))})

    def with_plugin(self, name: str, grant: PluginGrant | None) -> Self:
        """A copy with plugin ``name`` enabled under ``grant``, or disabled."""
        if not PLUGIN_NAME_PATTERN.fullmatch(name):
            raise ValueError(f"invalid plugin name {name!r}")
        plugins = {key: value for key, value in self.plugins.items() if key != name}
        if grant is not None:
            plugins[name] = grant
        return self.model_copy(update={"plugins": dict(sorted(plugins.items()))})


class WorkspacePermissionPolicy:
    """A :class:`~vanthor.security.policy.PermissionPolicy` for one workspace.

    ``builtin_allowlist`` is the operator's process-wide allowlist of built-in
    tools (``VANTHOR_ALLOWED_TOOLS``). A built-in tool needs to be in it *and*
    to have a rule in the document, so narrowing the allowlist is never
    undone by a stored policy. It says nothing about plugin tools: those are
    granted only by the workspace's own document.

    ``denied`` removes tools for one run (``--deny-tool``), whatever else says.
    """

    def __init__(
        self,
        document: WorkspacePolicy,
        *,
        user_id: str,
        workspace_id: str,
        builtin_allowlist: Iterable[str],
        denied: Iterable[str] = (),
    ) -> None:
        self._document = document
        self._user_id = user_id
        self._workspace_id = workspace_id
        self._builtin = frozenset(builtin_allowlist)
        self._denied = frozenset(denied)

    @property
    def document(self) -> WorkspacePolicy:
        return self._document

    def evaluate(self, request: PolicyRequest) -> PolicyDecision:
        if (request.user_id, request.workspace_id) != (self._user_id, self._workspace_id):
            # Not a rule lookup that came up empty: the wrong policy entirely.
            return PolicyDecision(Decision.DENY, "this policy belongs to another workspace")
        return self.decide(request.tool)

    def decide(self, tool: Tool) -> PolicyDecision:
        """The decision for ``tool`` in this policy's own workspace."""
        name = tool.name
        if name in self._denied:
            return PolicyDecision(Decision.DENY, f"tool {name!r} is denied for this run")
        capabilities: frozenset[str] = frozenset()
        if tool.plugin is None:
            if name not in self._builtin:
                return PolicyDecision(Decision.DENY, f"tool {name!r} is not granted by policy")
        else:
            grant = self._document.plugins.get(tool.plugin)
            if grant is None:
                return PolicyDecision(
                    Decision.DENY, f"plugin {tool.plugin!r} is not enabled in this workspace"
                )
            if name not in grant.tools:
                return PolicyDecision(
                    Decision.DENY,
                    f"tool {name!r} is not one of the tools plugin {tool.plugin!r} "
                    "was approved with",
                )
            capabilities = frozenset(grant.capabilities)
        rule = self._document.tools.get(name)
        if rule is None:
            return PolicyDecision(Decision.DENY, f"tool {name!r} is not granted by policy")
        if tool.requires_approval or rule is ToolRule.APPROVAL:
            return PolicyDecision(
                Decision.REQUIRE_APPROVAL, f"tool {name!r} requires approval", capabilities
            )
        return PolicyDecision(Decision.ALLOW, f"tool {name!r} is granted by policy", capabilities)
