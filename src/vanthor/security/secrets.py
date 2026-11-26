"""The secrets broker (ADR-0018, slice 2).

A tool never reads the environment for a secret. It is *handed* the secrets
its plugin was approved for, by the harness, for one call at a time, as
:class:`~vanthor.tools.base.SecretValue` objects in ``ToolContext.secrets``.
This module decides which.

A secret reaches a tool only when all of these hold, and each is decided by a
person, not by the model and not by the plugin:

1. The call was allowed by the workspace's policy, and the decision carries
   the ``secrets`` capability. Only a policy can put a capability on a
   decision, and it does so only for a plugin whose grant lists it.
2. The plugin's grant, the thing a person approved with the manifest in front
   of them, names the secret.
3. A person mapped that name to an environment variable for this workspace
   (``vanthor secrets map``).
4. The variable is set, and is not empty, in the environment of this process.

Anything else yields no secret, silently for the tool: the name is simply
absent from what it is handed.

**What is stored is a variable's name.** The value is read from the
environment at the moment of the call, wrapped, handed over and kept nowhere
by the harness, except in the per-run redaction list described below.

**Redaction.** A plugin that has a secret can still write it into its result
by mistake (an error message from a server that echoes the request). The
runtime remembers every value it handed out during a run and replaces it in
every tool result of that run before the result is put in an event, in the
conversation or anywhere else (:func:`redact`). This catches the value as it
is, and as JSON would escape it. It does not catch a value the plugin
transformed (encoded, split, reversed), and it does nothing about a plugin
that sends the value somewhere itself: an enabled plugin is trusted code.

Like the permission policy, a broker belongs to one user and workspace and
hands nothing to a call that names another.
"""

from __future__ import annotations

import json
import re
from collections.abc import Iterable, Mapping
from types import MappingProxyType
from typing import Protocol, runtime_checkable

from vanthor.security.workspace import WorkspacePolicy
from vanthor.tools.base import NO_SECRETS, SecretValue, Tool

SECRETS_CAPABILITY = "secrets"
REDACTED = "[secret removed]"
# A variable the harness itself is configured through is never handed to a
# plugin as a secret: not the provider's API key, and nothing named VANTHOR_*.
RESERVED_VARIABLE_PREFIX = "VANTHOR_"
RESERVED_VARIABLES = frozenset({"ANTHROPIC_API_KEY", "OPENAI_API_KEY"})
MAX_SECRET_CHARS = 16_384


def reserved_variable(name: str) -> bool:
    """Whether ``name`` is one of the harness's own variables."""
    upper = name.upper()
    return upper in RESERVED_VARIABLES or upper.startswith(RESERVED_VARIABLE_PREFIX)


@runtime_checkable
class SecretBroker(Protocol):
    """What the runtime asks for before it runs a tool."""

    def names_for(
        self, tool: Tool, *, capabilities: frozenset[str], user_id: str, workspace_id: str
    ) -> tuple[str, ...]:
        """The names of the secrets this call would be handed if their
        variables are set. Reads no value."""
        ...

    def resolve(
        self, tool: Tool, *, capabilities: frozenset[str], user_id: str, workspace_id: str
    ) -> Mapping[str, SecretValue]:
        """The secrets for one call of ``tool``. Never raises: a secret that
        can't be handed over is left out."""
        ...


class EnvironmentSecretBroker:
    """Resolves a workspace's secret mappings from environment variables.

    ``document`` is the workspace's policy, loaded once before the run.
    ``environ`` is the environment to read (the CLI passes ``os.environ``).
    It is read at each call, so a variable is looked up when it is needed
    and its value is not held between calls.
    """

    def __init__(
        self,
        document: WorkspacePolicy,
        *,
        user_id: str,
        workspace_id: str,
        environ: Mapping[str, str],
    ) -> None:
        self._user_id = user_id
        self._workspace_id = workspace_id
        self._environ = environ
        # plugin -> name -> variable, for what the grants and the mappings
        # agree on. Decided here, once, from the document alone.
        granted: dict[str, Mapping[str, str]] = {}
        for plugin, grant in document.plugins.items():
            if SECRETS_CAPABILITY not in grant.capabilities:
                continue
            mapping = {
                name: variable
                for name, variable in sorted(document.secrets.get(plugin, {}).items())
                if name in grant.secrets and not reserved_variable(variable)
            }
            if mapping:
                granted[plugin] = MappingProxyType(mapping)
        self._granted: Mapping[str, Mapping[str, str]] = MappingProxyType(granted)

    def _mapping(
        self, tool: Tool, capabilities: frozenset[str], user_id: str, workspace_id: str
    ) -> Mapping[str, str]:
        if (user_id, workspace_id) != (self._user_id, self._workspace_id):
            return {}
        if tool.plugin is None or SECRETS_CAPABILITY not in capabilities:
            return {}
        return self._granted.get(tool.plugin, {})

    def names_for(
        self, tool: Tool, *, capabilities: frozenset[str], user_id: str, workspace_id: str
    ) -> tuple[str, ...]:
        return tuple(self._mapping(tool, capabilities, user_id, workspace_id))

    def resolve(
        self, tool: Tool, *, capabilities: frozenset[str], user_id: str, workspace_id: str
    ) -> Mapping[str, SecretValue]:
        found: dict[str, SecretValue] = {}
        for name, variable in self._mapping(tool, capabilities, user_id, workspace_id).items():
            value = self._environ.get(variable)
            if value and len(value) <= MAX_SECRET_CHARS:
                found[name] = SecretValue(value)
        return MappingProxyType(found) if found else NO_SECRETS


def redact(text: str, values: Iterable[str]) -> str:
    """``text`` with every one of ``values`` replaced by :data:`REDACTED`.

    Longest first, so that a secret that contains another is removed whole.
    Each value is looked for as it is and in the two ways JSON writes it
    (escaped, with and without non-ASCII characters kept), because a tool's
    result is JSON text by the time it gets here.
    """
    forms: set[str] = set()
    for value in values:
        if not value:
            continue
        forms.add(value)
        forms.add(json.dumps(value)[1:-1])
        forms.add(json.dumps(value, ensure_ascii=False)[1:-1])
    if not forms:
        return text
    # One pass over the text, so that a short secret can't be "found" inside
    # a marker this function has just written.
    pattern = re.compile("|".join(re.escape(form) for form in sorted(forms, key=len, reverse=True)))
    return pattern.sub(REDACTED, text)
