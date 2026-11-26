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
* **Secrets are named here, never held here.** A workspace maps a secret a
  plugin declares to the *name* of an environment variable. The document
  holds that name. No value is ever stored (ADR-0018, slice 2).
* **The document is only ever replaced, never edited in place.** The
  ``with_*`` methods return a new one, and storing it is the CLI's job,
  together with an audit record.
"""

from __future__ import annotations

import re
from collections.abc import Iterable
from enum import StrEnum
from typing import Literal, Self

from pydantic import (
    BaseModel,
    ConfigDict,
    Field,
    SerializerFunctionWrapHandler,
    ValidationError,
    model_serializer,
)

from vanthor.security.policy import Decision, PolicyDecision, PolicyRequest
from vanthor.tools.base import PLUGIN_NAME_PATTERN, SECRET_NAME_PATTERN, TOOL_NAME_PATTERN, Tool

DIGEST_PATTERN = r"^[0-9a-f]{64}$"
ConfigValue = str | int | float | bool
# The name of an environment variable a secret may be read from.
ENV_NAME_PATTERN = r"^[A-Za-z_][A-Za-z0-9_]{0,127}$"


class ToolRule(StrEnum):
    """What a workspace says about one tool. No rule at all means deny."""

    ALLOW = "allow"
    # Granted, and a human is asked for every call.
    APPROVAL = "approval"


class _Frozen(BaseModel):
    model_config = ConfigDict(frozen=True, extra="forbid")


class _WithOptionalSecrets(_Frozen):
    """Writes its ``secrets`` field only when there is something in it.

    The field arrived in slice 2. A document without secrets is then written
    exactly as slice 1 wrote it: the same text, the same policy hash in the
    audit log, readable by the version that stored it.
    """

    @model_serializer(mode="wrap")
    def _omit_empty_secrets(self, handler: SerializerFunctionWrapHandler) -> dict[str, object]:
        data: dict[str, object] = handler(self)
        if not data.get("secrets"):
            data.pop("secrets", None)
        return data


class PluginGrant(_WithOptionalSecrets):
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
    # The secrets the approved manifest names. The plugin can be handed
    # these and no others, and each only once a person has mapped it.
    secrets: tuple[str, ...] = ()


class WorkspacePolicy(_WithOptionalSecrets):
    """One workspace's policy document."""

    version: Literal[1] = 1
    tools: dict[str, ToolRule] = Field(default_factory=dict)
    plugins: dict[str, PluginGrant] = Field(default_factory=dict)
    # plugin -> secret name -> the environment variable it is read from.
    # Names of variables only: a value is never part of a policy.
    secrets: dict[str, dict[str, str]] = Field(default_factory=dict)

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
        for plugin, mapping in policy.secrets.items():
            if not PLUGIN_NAME_PATTERN.fullmatch(plugin):
                raise ValueError("a workspace policy maps secrets for an invalid plugin")
            for secret, variable in mapping.items():
                if not SECRET_NAME_PATTERN.fullmatch(secret):
                    raise ValueError("a workspace policy maps an invalid secret name")
                if re.fullmatch(ENV_NAME_PATTERN, variable) is None:
                    raise ValueError("a workspace policy maps a secret to an invalid variable")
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
        # A mapping lives exactly as long as the approval it was made under
        # covers it: gone when the plugin is disabled, and gone for a secret
        # the newly approved manifest no longer names. A plugin enabled
        # later under the same name never inherits one.
        kept = set(grant.secrets) if grant is not None else set()
        secrets = {key: value for key, value in self.secrets.items() if key != name}
        mapping = {k: v for k, v in self.secrets.get(name, {}).items() if k in kept}
        if mapping:
            secrets[name] = mapping
        return self.model_copy(
            update={
                "plugins": dict(sorted(plugins.items())),
                "secrets": dict(sorted(secrets.items())),
            }
        )

    def with_secret(self, plugin: str, secret: str, variable: str | None) -> Self:
        """A copy in which ``plugin``'s ``secret`` is read from the environment
        variable ``variable``, or is no longer mapped.

        Only a secret that the plugin's grant names can be mapped: a mapping
        for anything else would be a promise nobody approved.
        """
        grant = self.plugins.get(plugin)
        if variable is not None:
            if grant is None:
                raise ValueError(f"plugin {plugin!r} is not enabled in this workspace")
            if "secrets" not in grant.capabilities or secret not in grant.secrets:
                raise ValueError(
                    f"plugin {plugin!r} was not approved to be handed a secret named {secret!r}"
                )
            if re.fullmatch(ENV_NAME_PATTERN, variable) is None:
                raise ValueError(f"{variable!r} is not the name of an environment variable")
        mapping = {k: v for k, v in self.secrets.get(plugin, {}).items() if k != secret}
        if variable is not None:
            mapping[secret] = variable
        secrets = {key: value for key, value in self.secrets.items() if key != plugin}
        if mapping:
            secrets[plugin] = dict(sorted(mapping.items()))
        return self.model_copy(update={"secrets": dict(sorted(secrets.items()))})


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
