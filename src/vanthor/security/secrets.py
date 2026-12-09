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
conversation or anywhere else (:func:`redact`). The whole result is searched
*before* it is cut to size, so a secret can't survive as the half that fell
before the cut. A value is caught as it is, as JSON escapes it (once, and
twice: a cut result is JSON inside JSON, and also with the hex digits of a
``\\uXXXX`` escape in upper case and with ``/`` written ``\\/``), as a URL
percent-encodes it and as ``repr()`` writes it. It is not caught when the
plugin transformed it some other way (base64, split, reversed, HTML
entities, another Unicode normalization form), and nothing is done about a
plugin that sends the value somewhere itself: an enabled plugin is trusted
code. SECURITY.md has the list of what is not caught.

**A value shorter than** :data:`MIN_SECRET_CHARS` **is not handed out.**
Removing every copy of ``abc`` from a result would shred it and say little,
and leaving it in would be a leak, so such a value is refused instead: the
tool does not get it, and the run and ``vanthor secrets list`` say why.

Like the permission policy, a broker belongs to one user and workspace and
hands nothing to a call that names another.
"""

from __future__ import annotations

import json
import re
from collections.abc import Callable, Iterable, Mapping
from types import MappingProxyType
from typing import Protocol, runtime_checkable
from urllib.parse import quote, quote_plus

from vanthor.security.workspace import WorkspacePolicy
from vanthor.tools.base import NO_SECRETS, SecretValue, Tool

SECRETS_CAPABILITY = "secrets"
REDACTED = "[secret removed]"
# A variable the harness itself is configured through is never handed to a
# plugin as a secret. That is everything named VANTHOR_*, and everything in a
# model provider's own namespace: the key the harness calls the provider with
# (ANTHROPIC_API_KEY), and what a provider's SDK would also pick up by itself
# (ANTHROPIC_AUTH_TOKEN, ANTHROPIC_BASE_URL, OPENAI_ORG_ID, ...). A whole
# prefix and not a list of names, because the list is the provider's to grow.
# A test holds this against the settings and the gateway adapters: a variable
# one of them names must be reserved here.
RESERVED_VARIABLE_PREFIX = "VANTHOR_"
PROVIDER_VARIABLE_PREFIXES = ("ANTHROPIC_", "OPENAI_", "OLLAMA_")
RESERVED_VARIABLES = frozenset(
    {
        "ANTHROPIC_API_KEY",
        "ANTHROPIC_AUTH_TOKEN",
        "OPENAI_API_KEY",
        "OLLAMA_API_KEY",
        # Credentials for the same models through another door.
        "CLAUDE_CODE_OAUTH_TOKEN",
        "AZURE_OPENAI_API_KEY",
        # The Bedrock API key (ADR-0023).
        "AWS_BEARER_TOKEN_BEDROCK",
    }
)
MAX_SECRET_CHARS = 16_384
# Shorter than this and a value is refused: see the module docstring.
MIN_SECRET_CHARS = 8
# The shape of the name of a variable that holds a credential of the
# harness itself for an external system it writes to (ADR-0022, section 8:
# the token an engineering assignment's change set is pushed with). A
# person names such a variable, and the harness reads its value in one
# command at the moment of a call. A name of this shape is reserved like
# every ``VANTHOR_`` variable (no plugin is handed it), and **its value is
# removed from everything a run stores** (:func:`harness_tokens`), whether
# or not anything was ever pushed.
HARNESS_TOKEN_VARIABLE = re.compile(r"VANTHOR_[A-Z0-9_]{1,48}_TOKEN")
# The same for the key of an OpenAI-compatible endpoint (ADR-0024, section
# 4.4): a person names such a variable in the endpoints file, the harness
# reads it when it builds the provider, and its value is removed from
# everything a run stores, whether or not this run used that endpoint.
HARNESS_KEY_VARIABLE = re.compile(r"VANTHOR_[A-Z0-9_]{1,48}_API_KEY")


def harness_tokens(environ: Mapping[str, str]) -> frozenset[str]:
    """The values of the harness's own token variables that are set in
    ``environ``. For redaction only: the caller gets strings to remove,
    and no names."""
    return frozenset(
        value
        for name, value in environ.items()
        if (
            HARNESS_TOKEN_VARIABLE.fullmatch(name) is not None
            or HARNESS_KEY_VARIABLE.fullmatch(name) is not None
        )
        and MIN_SECRET_CHARS <= len(value) <= MAX_SECRET_CHARS
    )


def reserved_variable(name: str) -> bool:
    """Whether ``name`` is one of the harness's own variables."""
    upper = name.upper()
    return (
        upper in RESERVED_VARIABLES
        or upper.startswith(RESERVED_VARIABLE_PREFIX)
        or upper.startswith(PROVIDER_VARIABLE_PREFIXES)
    )


def too_short(value: str) -> bool:
    """Whether ``value`` is set and too short to be handed out as a secret."""
    return 0 < len(value) < MIN_SECRET_CHARS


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

    def too_short(
        self, tool: Tool, *, capabilities: frozenset[str], user_id: str, workspace_id: str
    ) -> tuple[str, ...]:
        """The names this call is not handed because their values are shorter
        than :data:`MIN_SECRET_CHARS`. Says nothing else about a value."""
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
            if value and MIN_SECRET_CHARS <= len(value) <= MAX_SECRET_CHARS:
                found[name] = SecretValue(value)
        return MappingProxyType(found) if found else NO_SECRETS

    def known_values(self) -> frozenset[str]:
        """Every value this broker could hand to any tool of its workspace,
        read from the environment now.

        For redaction only: what a background run stores about itself (its
        event log, its answer) is cleaned of all of them, also of one no
        tool happened to be handed in that run. Nothing is told apart here:
        the caller gets strings to remove and no names.
        """
        return frozenset(
            value
            for mapping in self._granted.values()
            for variable in mapping.values()
            if (value := self._environ.get(variable))
            and MIN_SECRET_CHARS <= len(value) <= MAX_SECRET_CHARS
        )

    def too_short(
        self, tool: Tool, *, capabilities: frozenset[str], user_id: str, workspace_id: str
    ) -> tuple[str, ...]:
        return tuple(
            name
            for name, variable in self._mapping(tool, capabilities, user_id, workspace_id).items()
            if too_short(self._environ.get(variable) or "")
        )


_PERCENT_ESCAPE = re.compile(r"%[0-9A-F]{2}")


_UNICODE_ESCAPE = re.compile(r"\\u[0-9a-f]{4}")


def _inside_json(text: str) -> set[str]:
    """``text`` as JSON writes it inside a string: with and without non-ASCII
    characters kept, and in the two other spellings some encoders use for
    the same string. ``\\u00E4`` for ``\\u00e4`` (the hex digits of an
    escape in upper case, as .NET and Java write them), and ``\\/`` for
    ``/`` (PHP's default, and what a server does to keep ``</script>`` out
    of a page). Each alone and both together."""
    written = {json.dumps(text)[1:-1], json.dumps(text, ensure_ascii=False)[1:-1]}
    written |= {
        _UNICODE_ESCAPE.sub(lambda match: "\\u" + match.group(0)[2:].upper(), form)
        for form in written
    }
    return written | {form.replace("/", "\\/") for form in written}


def _percent_encoded(value: str) -> tuple[str, ...]:
    try:
        # surrogateescape: an environment value that is not valid UTF-8 is
        # encoded as the bytes it was read from.
        return (
            quote(value, safe="", errors="surrogateescape"),
            quote(value, errors="surrogateescape"),
            quote_plus(value, errors="surrogateescape"),
        )
    except UnicodeError:
        return ()


def secret_forms(value: str) -> set[str]:
    """The ways ``value`` is looked for in a tool's result.

    * as it is;
    * as JSON escapes it, because a result is JSON text: also with upper
      case hex in a ``\\uXXXX`` escape and with ``/`` written as ``\\/``,
      which other encoders write for the same string;
    * as JSON escapes *that*, because a result that was cut to size is JSON
      inside JSON, and a tool may return a JSON document as a string;
    * percent-encoded, as it appears in a URL a server echoes back;
    * as ``repr()`` and ``ascii()`` write it, as in an exception's message.
    """
    written = {value, repr(value)[1:-1], ascii(value)[1:-1]}
    written.add(value.encode("unicode_escape").decode("ascii"))
    for encoded in _percent_encoded(value):
        written.add(encoded)
        written.add(_PERCENT_ESCAPE.sub(lambda match: match.group(0).lower(), encoded))
    # Each of those, as it is and inside one and two layers of JSON: an
    # exception's message that quotes a ``repr()`` ends up in a JSON result.
    forms = set(written)
    for form in written:
        once = _inside_json(form)
        forms |= once
        for inner in once:
            forms |= _inside_json(inner)
    forms.discard("")
    return forms


def redact(text: str, values: Iterable[str]) -> str:
    """``text`` with every one of ``values`` replaced by :data:`REDACTED`.

    Longest first, so that a secret that contains another is removed whole.
    Each value is looked for in every form :func:`secret_forms` knows.
    """
    return redactor(values)(text)


def redactor(values: Iterable[str]) -> Callable[[str], str]:
    """:func:`redact` for one set of values, prepared once: for a caller
    that cleans many texts of the same secrets."""
    forms: set[str] = set()
    for value in values:
        if value:
            forms |= secret_forms(value)
    if not forms:
        return _unchanged
    # One pass over the text, so that a short secret can't be "found" inside
    # a marker this function has just written.
    pattern = re.compile("|".join(re.escape(form) for form in sorted(forms, key=len, reverse=True)))
    return lambda text: pattern.sub(REDACTED, text)


def _unchanged(text: str) -> str:
    return text
