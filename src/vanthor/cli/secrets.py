"""``vanthor secrets``: which secret a plugin is handed, per workspace (ADR-0018, slice 2).

A plugin's manifest names the secrets it needs (``api_token``). It can only
name any if it declares the ``secrets`` capability, which a person sees and
approves at ``plugins enable``. These commands decide where each name's
*value* comes from in this workspace: the name of an environment variable.

    vanthor secrets map weather api_token WEATHER_TOKEN
    WEATHER_TOKEN=... vanthor run "..."

At each call of one of the plugin's tools, the harness reads the variable and
hands the tool the value, wrapped so that it can't be printed by accident.
The tool does not read the environment, and a value is never stored: not in
the policy (which holds the variable's *name*), not in the audit log, not in
events, not in a session.

``list`` shows names and whether the variable is set. It never shows a value,
and neither does anything else here.

Mapping a secret lets a plugin have something it did not have, so it is
confirmed first, on a terminal or with ``--yes``, and recorded in the audit
log with the policy change. Unmapping only takes away and is not asked about.
The harness's own variables (``VANTHOR_*`` and the providers' API keys) can't
be mapped to a plugin.
"""

from __future__ import annotations

import argparse
import json
import os
import re
from collections.abc import Callable, Mapping
from typing import TextIO

from vanthor.cli import security
from vanthor.cli.approval import confirm
from vanthor.config.settings import Settings
from vanthor.core.errors import PluginError, StorageError
from vanthor.memory.audit import SECRET_MAPPED, SECRET_UNMAPPED
from vanthor.observability.events import terminal_safe
from vanthor.security.secrets import (
    MIN_SECRET_CHARS,
    RESERVED_VARIABLES,
    SECRETS_CAPABILITY,
    EnvironmentSecretBroker,
    harness_tokens,
    redactor,
    reserved_variable,
    too_short,
)
from vanthor.security.workspace import ENV_NAME_PATTERN, WorkspacePolicy
from vanthor.tools.base import PLUGIN_NAME_PATTERN, SECRET_NAME_PATTERN

EXIT_OK, EXIT_FAILED, EXIT_USAGE = 0, 1, 2


def broker(settings: Settings, document: WorkspacePolicy) -> EnvironmentSecretBroker | None:
    """The broker for one run of this workspace, or None when no plugin there
    may be handed anything. The one place the environment is given to it."""
    if not any(SECRETS_CAPABILITY in grant.capabilities for grant in document.plugins.values()):
        return None
    scope = settings.scope()
    return EnvironmentSecretBroker(
        document, user_id=scope.user_id, workspace_id=scope.workspace_id, environ=os.environ
    )


def stored_text_secrets(
    settings: Settings,
    broker: EnvironmentSecretBroker | None,
    endpoint_keys: frozenset[str] = frozenset(),
) -> Callable[[], frozenset[str]]:
    """What must never be in anything a background run stores about itself
    (ADR-0020, slice 3): asked for each time something is about to be
    stored, so that no value is held between two writes.

    Every secret the workspace's broker could hand to a tool, and the
    harness's own credentials: a provider's error message can quote the key
    it was called with. The values are read here, where the environment may
    be read, and go to :func:`vanthor.security.secrets.redactor` and nowhere
    else.
    """

    def values() -> frozenset[str]:
        found = set(broker.known_values()) if broker is not None else set()
        found |= {os.environ.get(name, "") for name in RESERVED_VARIABLES}
        # The token Forge pushes with (ADR-0022, section 8), if it is in
        # this process's environment: no run is handed it, and nothing a
        # run stores may hold it.
        found |= harness_tokens(os.environ)
        # The keys this run's OpenAI-compatible endpoints are called with
        # (ADR-0024, section 4.4): one of them may have come from .env and
        # not be in the environment at all.
        found |= endpoint_keys
        # A provider's own key as the settings hold it, which need not be
        # what this process's environment says now (Anthropic's, and since
        # ADR-0023 Bedrock's).
        for key in (settings.anthropic_api_key, settings.bedrock_api_key):
            if key is not None:
                found.add(key.get_secret_value())
        return frozenset(value for value in found if len(value) >= MIN_SECRET_CHARS)

    return values


def workspace_cleaner(
    settings: Settings, endpoint_keys: frozenset[str] = frozenset()
) -> Callable[[str], str]:
    """Resolve known credentials without importing plugins or starting a run."""
    mapped = broker(settings, security.load_policy(settings).document)
    return redactor(stored_text_secrets(settings, mapped, endpoint_keys)())


def add_parser(sub: argparse._SubParsersAction[argparse.ArgumentParser]) -> None:
    secrets = sub.add_parser(
        "secrets", help="choose which environment variable a plugin's named secret comes from"
    )
    actions = secrets.add_subparsers(dest="action", required=True)

    listing = actions.add_parser(
        "list", help="the secrets plugins here may be handed, and whether each is set (no values)"
    )
    listing.add_argument("--json", action="store_true", help="print JSON")

    mapping = actions.add_parser(
        "map", help="hand a plugin's named secret the value of an environment variable (asks first)"
    )
    unmapping = actions.add_parser("unmap", help="stop handing a plugin one of its secrets")
    for parser in (mapping, unmapping):
        parser.add_argument("plugin")
        parser.add_argument("name", help="the secret's name, as the plugin's manifest declares it")
    mapping.add_argument("variable", help="the NAME of an environment variable, never a value")
    mapping.add_argument(
        "--yes",
        action="store_true",
        help="confirm without being asked (needed when there is no terminal)",
    )


def run(
    args: argparse.Namespace,
    settings: Settings,
    out: TextIO,
    err: TextIO,
    stdin: TextIO,
    environ: Mapping[str, str] | None = None,
) -> int:
    try:
        if args.action == "list":
            return _list(args, settings, out, os.environ if environ is None else environ)
        if PLUGIN_NAME_PATTERN.fullmatch(args.plugin) is None:
            print(terminal_safe(f"error: {args.plugin!r} is not a plugin name"), file=err)
            return EXIT_USAGE
        if SECRET_NAME_PATTERN.fullmatch(args.name) is None:
            print(terminal_safe(f"error: {args.name!r} is not a secret name"), file=err)
            return EXIT_USAGE
        if args.action == "map":
            return _map(args, settings, out, err, stdin)
        return _unmap(args, settings, out, err)
    except (StorageError, PluginError) as exc:
        print(terminal_safe(f"error: {exc.message}"), file=err)
        return EXIT_FAILED


def rows(document: WorkspacePolicy, environ: Mapping[str, str]) -> list[dict[str, object]]:
    """One row per secret an enabled plugin was approved to be handed.

    ``set`` says whether the mapped variable has a value right now, in this
    process's environment. That is all that is ever said about a value.
    """
    listed: list[dict[str, object]] = []
    for plugin, grant in sorted(document.plugins.items()):
        mapped = document.secrets.get(plugin, {})
        for name in sorted(grant.secrets):
            variable = mapped.get(name)
            value = environ.get(variable or "") or ""
            listed.append(
                {
                    "plugin": plugin,
                    "name": name,
                    "variable": variable,
                    "set": bool(variable) and bool(value),
                    # Set, and not handed out all the same. A length class
                    # and never a length.
                    "too_short": bool(variable) and too_short(value),
                }
            )
    return listed


def _list(
    args: argparse.Namespace, settings: Settings, out: TextIO, environ: Mapping[str, str]
) -> int:
    document, scope = security.load_policy(settings).document, settings.scope()
    listed = rows(document, environ)
    if args.json:
        shown = {"user_id": scope.user_id, "workspace_id": scope.workspace_id, "secrets": listed}
        print(json.dumps(shown, indent=2), file=out)
        return EXIT_OK
    if not listed:
        print(terminal_safe(f"No plugin enabled for {scope} asks for a secret."), file=out)
        return EXIT_OK
    for row in listed:
        if row["variable"] is None:
            state = "not mapped (vanthor secrets map ...)"
        elif row["too_short"]:
            state = (
                f"from {row['variable']}: too short (under {MIN_SECRET_CHARS} characters), "
                "so it is not handed out"
            )
        else:
            state = f"from {row['variable']}: {'set' if row['set'] else 'NOT SET in this shell'}"
        print(terminal_safe(f"{row['plugin']!s:<24} {row['name']!s:<24} {state}"), file=out)
    return EXIT_OK


def _map(
    args: argparse.Namespace, settings: Settings, out: TextIO, err: TextIO, stdin: TextIO
) -> int:
    plugin, name, variable = args.plugin, args.name, args.variable
    scope = settings.scope()
    if re.fullmatch(ENV_NAME_PATTERN, variable) is None:
        # Never echoed: the commonest mistake here is pasting the value.
        print(
            "error: the last argument must be the NAME of an environment variable (letters, "
            "digits and underscores). If you typed the secret itself, it is now in your "
            "shell history: remove it there.",
            file=err,
        )
        return EXIT_USAGE
    if reserved_variable(variable):
        print(
            terminal_safe(
                f"error: {variable} configures VANTHOR itself and is not handed to a plugin. "
                "Give the plugin a variable of its own."
            ),
            file=err,
        )
        return EXIT_USAGE
    document = security.load_policy(settings).document
    try:
        document.with_secret(plugin, name, variable)
    except ValueError as exc:
        print(terminal_safe(f"error: {exc}. See `vanthor secrets list`."), file=err)
        return EXIT_FAILED
    current = document.secrets.get(plugin, {}).get(name)
    if current == variable:
        print(
            terminal_safe(f"Nothing to change: {plugin} {name} already comes from {variable}."),
            file=out,
        )
        return EXIT_OK
    approved, method = confirm(
        f"Hand plugin {plugin} the value of {variable} as its secret {name!r}, in {scope}?",
        stdin=stdin,
        err=err,
        assume_yes=args.yes,
    )
    if not approved:
        reason = (
            "there is no terminal to ask on: use --yes to confirm"
            if method == "non_interactive"
            else "not confirmed"
        )
        print(f"Nothing was changed ({reason}).", file=err)
        return EXIT_FAILED
    _document, record = security.change_policy(
        settings,
        lambda stored: stored.with_secret(plugin, name, variable),
        event=SECRET_MAPPED,
        # The variable's name is configuration, not a secret. No value is
        # read by this command at all.
        data={"plugin": plugin, "secret": name, "variable": variable, "confirmation": method},
    )
    print(terminal_safe(f"{plugin} {name}: from {variable}, for {scope}."), file=out)
    print(f"  recorded as audit record {record.sequence}", file=out)
    return EXIT_OK


def _unmap(args: argparse.Namespace, settings: Settings, out: TextIO, err: TextIO) -> int:
    plugin, name = args.plugin, args.name
    scope = settings.scope()
    if name not in security.load_policy(settings).document.secrets.get(plugin, {}):
        print(
            terminal_safe(f"Nothing to change: {plugin} {name} is not mapped for {scope}."),
            file=out,
        )
        return EXIT_OK
    _document, record = security.change_policy(
        settings,
        lambda stored: stored.with_secret(plugin, name, None),
        event=SECRET_UNMAPPED,
        data={"plugin": plugin, "secret": name},
    )
    print(terminal_safe(f"{plugin} {name}: no longer mapped for {scope}."), file=out)
    print(f"  recorded as audit record {record.sequence}", file=out)
    return EXIT_OK
