"""``vanthor policy``: read and change this workspace's tool rules (ADR-0018).

These commands, and ``vanthor plugins enable | disable``, are the only way a
policy changes. They are run by a person. Nothing the model produces reaches
them: no tool edits policy and no code path leads from a run to this module.

A change that *widens* what the model may do (a tool gets its first rule, or
goes from "approval" to "allow") is confirmed first: typed on a terminal, or
``--yes`` where there is none. A change that narrows it is not asked about.
Every change is written to the audit log in the same transaction as the
policy itself.
"""

from __future__ import annotations

import argparse
import json
from typing import TextIO

from vanthor.cli import locality, security
from vanthor.cli.approval import confirm
from vanthor.config.settings import Settings, env_name
from vanthor.core.errors import PluginError, StorageError
from vanthor.memory.agents import BUILTIN_ORIGIN
from vanthor.memory.audit import POLICY_CHANGED
from vanthor.memory.delegation import DELEGATE_TOOL
from vanthor.memory.forge import FILE_TOOLS, WRITE_TOOL
from vanthor.memory.sqlite_marks import write_local_only
from vanthor.observability.events import terminal_safe
from vanthor.plugins import discover
from vanthor.security.workspace import ToolRule, WorkspacePolicy
from vanthor.tools.base import TOOL_NAME_PATTERN
from vanthor.tools.builtin import builtin_registry

EXIT_OK, EXIT_FAILED, EXIT_USAGE = 0, 1, 2
_RULE_OF_ACTION = {"allow": ToolRule.ALLOW, "require-approval": ToolRule.APPROVAL, "deny": None}


def add_parser(sub: argparse._SubParsersAction[argparse.ArgumentParser]) -> None:
    policy = sub.add_parser("policy", help="show and change this workspace's tool rules")
    actions = policy.add_subparsers(dest="action", required=True)

    show = actions.add_parser("show", help="the policy in effect for this workspace")
    show.add_argument("--json", action="store_true", help="print JSON")

    allow = actions.add_parser("allow", help="let the model call a tool without asking")
    approval = actions.add_parser(
        "require-approval", help="let the model call a tool only after a person says yes"
    )
    deny = actions.add_parser("deny", help="remove a tool's rule: the model can't call it")
    for parser in (allow, approval, deny):
        parser.add_argument("tool")
    for parser in (allow, approval):
        parser.add_argument(
            "--yes",
            action="store_true",
            help="confirm without being asked (needed when there is no terminal)",
        )
    providers = actions.add_parser(
        "providers",
        help="where this workspace's content may be sent: any provider, or only a model "
        "on this machine",
    )
    providers.add_argument(
        "mode",
        choices=("show", "local-only", "any"),
        help="show: what is stored. local-only: refuse every run, chat and embedding that "
        "is not the mock provider or Ollama on this machine. any: clear that mark",
    )
    providers.add_argument(
        "--yes",
        action="store_true",
        help="confirm clearing the mark without being asked (needed when there is no terminal)",
    )


def run(
    args: argparse.Namespace, settings: Settings, out: TextIO, err: TextIO, stdin: TextIO
) -> int:
    try:
        if args.action == "show":
            return _show(args, settings, out)
        if args.action == "providers":
            return _providers(args, settings, out, err, stdin)
        return _change(args, settings, out, err, stdin)
    except (StorageError, PluginError) as exc:
        print(terminal_safe(f"error: {exc.message}"), file=err)
        return EXIT_FAILED


def _show(args: argparse.Namespace, settings: Settings, out: TextIO) -> int:
    loaded = security.load_policy(settings)
    document, scope = loaded.document, settings.scope()
    source = "stored" if loaded.stored is not None else "default"
    if args.json:
        shown = {
            "user_id": scope.user_id,
            "workspace_id": scope.workspace_id,
            "source": source,
            "database": str(settings.database_path()),
            "builtin_allowlist": sorted(settings.allowed_tools),
            "policy": document.model_dump(mode="json"),
        }
        print(json.dumps(shown, indent=2), file=out)
        return EXIT_OK
    print(terminal_safe(f"Policy for {scope}: {source}"), file=out)
    if loaded.stored is None:
        print(
            "  (nothing is stored for this workspace: these are the built-in tools "
            "named in VANTHOR_ALLOWED_TOOLS)",
            file=out,
        )
    else:
        print(
            terminal_safe(
                f"  stored in {settings.database_path()}, last changed "
                f"{loaded.stored.updated_at:%Y-%m-%d %H:%M} UTC"
            ),
            file=out,
        )
    print("Tools (a tool with no rule is denied):", file=out)
    builtin = {*builtin_registry().names(), DELEGATE_TOOL, *FILE_TOOLS}
    dormant = switched_off_tools(settings)
    for name, rule in sorted(document.tools.items()):
        note = ""
        if name in dormant:
            # A rule from a time the switch was on. Said, not hidden: the
            # document is what is stored.
            note = f"  (no effect here: {env_name('forge_runs')} is not set)"
        elif name in builtin and name not in settings.allowed_tools:
            note = "  (denied anyway: not in VANTHOR_ALLOWED_TOOLS)"
        print(terminal_safe(f"  {name:<40} {rule.value}{note}"), file=out)
    if not document.tools:
        print("  (none)", file=out)
    print("Plugins enabled here:", file=out)
    for name, grant in sorted(document.plugins.items()):
        capabilities = ", ".join(grant.capabilities) or "no capabilities"
        print(terminal_safe(f"  {name:<24} {grant.version:<12} {capabilities}"), file=out)
    if not document.plugins:
        print("  (none)", file=out)
    return EXIT_OK


def _providers(
    args: argparse.Namespace, settings: Settings, out: TextIO, err: TextIO, stdin: TextIO
) -> int:
    """The local-only mark of this workspace (ADR-0024, section 9.4).

    Setting it narrows, so it is not asked about. Clearing it widens where
    a conversation and a workspace's knowledge may go, so it is confirmed:
    typed on a terminal, or ``--yes`` where there is none. Both are audited
    in the write that changes the row. No setting and no model can do
    either."""
    scope, path = settings.scope(), settings.database_path()
    marked = locality.is_local_only(settings)
    if args.mode == "show":
        if marked:
            print(terminal_safe(f"Providers for {scope}: local-only."), file=out)
            print(
                "  Runs, the assistant and embeddings are refused unless the model is the "
                "mock provider or Ollama at a loopback address. `vanthor policy providers "
                "any` clears it.",
                file=out,
            )
        else:
            print(terminal_safe(f"Providers for {scope}: any."), file=out)
            print(
                "  A run uses whatever provider it is configured with. `vanthor policy "
                "providers local-only` keeps this workspace's content on this machine.",
                file=out,
            )
        return EXIT_OK
    wanted = args.mode == "local-only"
    if wanted == marked:
        print(
            terminal_safe(f"Nothing to change: {scope} is already {args.mode}."),
            file=out,
        )
        return EXIT_OK
    method = "not_required"
    if not wanted:
        approved, method = confirm(
            f"Clear the local-only mark of {scope}? Its conversations, knowledge and tasks "
            "may then be sent to whatever provider a run is configured with.",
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
    write_local_only(path, scope, wanted, actor=security.actor())
    print(terminal_safe(f"Providers for {scope}: {args.mode}."), file=out)
    if wanted:
        print(
            "  From now on nothing in this workspace starts with a model that is not on "
            "this machine. What was sent before the mark can't be taken back. VANTHOR "
            "can't see a local server that itself forwards to a hosted model.",
            file=out,
        )
    return EXIT_OK


def known_tools(settings: Settings, document: WorkspacePolicy) -> dict[str, bool]:
    """Every tool a rule may name here, and whether it asks for approval itself.

    Built-in tools, and the tools the workspace's enabled plugins were
    approved with. Read from the policy and from manifests: no plugin code
    runs to answer this. A plugin whose package has gone missing still has
    its tools listed (so their rules can be tightened), without the flag.
    """
    builtin = builtin_registry()
    known = {
        name: tool.requires_approval
        for name in builtin.names()
        if (tool := builtin.get(name)) is not None
    }
    # The tool a background run delegates with (ADR-0021). It is not in the
    # registry of `vanthor run`: the worker builds it for one claimed task
    # of an agent that may delegate. It is a tool like any other to the
    # policy, so a rule can name it, and without one it is denied.
    known[DELEGATE_TOOL] = False
    if not switched_off_tools(settings):
        # The file tools of an engineering assignment (ADR-0022, slice 3).
        # Like `delegate` they are in no registry of `vanthor run`: the
        # worker builds them for one claimed task of one assignment. A
        # rule or an agent can name one only where Forge's runs are
        # switched on (VANTHOR_FORGE_RUNS, off by default: decision 7 is
        # the founder's). Elsewhere the four names are not tools at all.
        known.update({name: name == WRITE_TOOL for name in FILE_TOOLS})
    if document.plugins:
        available = discover(settings.plugin_modules).plugins
        for name, grant in document.plugins.items():
            candidate = available.get(name)
            declared = (
                {tool.name: tool.requires_approval for tool in candidate.manifest.tools}
                if candidate is not None
                else {}
            )
            known.update({tool: declared.get(tool, False) for tool in grant.tools})
    return known


def switched_off_tools(settings: Settings) -> frozenset[str]:
    """The names that are tools only where Forge's runs are switched on,
    when they are not: the four file tools, or nothing. The one place this
    module asks the switch.

    An agent or a rule may still *hold* one of these names from a time the
    switch was on (review L6). That is tolerated and does nothing: the
    worker builds no file tool here, so the agent's other settings can be
    changed, and `policy show` says the rule has no effect. What stays
    refused with the switch off is *giving* one: a new tool for an agent,
    a new rule that allows."""
    return frozenset() if settings.forge_runs else frozenset(FILE_TOOLS)


SWITCHED_OFF_NOTE = (
    "is a file tool of an engineering assignment, and those exist only where Forge's runs "
    f"are switched on ({env_name('forge_runs')}, off by default: ADR-0022, decision 7)"
)


def tool_origins(document: WorkspacePolicy) -> dict[str, str]:
    """Where each tool of the workspace comes from: the name of the plugin
    it was enabled with, or ``BUILTIN_ORIGIN``. From the policy alone, like
    :func:`known_tools`, and in the same order of precedence."""
    # The file tools of an assignment are the harness's own, like
    # `delegate`. Naming where a tool comes from grants nothing: whether an
    # agent can be given one at all is `known_tools`' answer.
    origins = dict.fromkeys(
        [*builtin_registry().names(), DELEGATE_TOOL, *FILE_TOOLS], BUILTIN_ORIGIN
    )
    for name, grant in document.plugins.items():
        origins.update(dict.fromkeys(grant.tools, name))
    return origins


def _change(
    args: argparse.Namespace, settings: Settings, out: TextIO, err: TextIO, stdin: TextIO
) -> int:
    tool: str = args.tool
    scope = settings.scope()
    if TOOL_NAME_PATTERN.fullmatch(tool) is None:
        print(terminal_safe(f"error: {tool!r} is not a tool name"), file=err)
        return EXIT_USAGE
    target = _RULE_OF_ACTION[args.action]
    document = security.load_policy(settings).document
    current = document.tools.get(tool)
    if target is not None:
        known = known_tools(settings, document)
        if tool in switched_off_tools(settings):
            print(
                terminal_safe(f"error: {tool} {SWITCHED_OFF_NOTE}. Nothing was changed."), file=err
            )
            return EXIT_FAILED
        if tool not in known:
            # A rule for a tool that doesn't exist here is a typo today and
            # a surprise on the day a plugin registers that name.
            print(
                terminal_safe(
                    f"error: no tool named {tool} exists for {scope} (see `vanthor tools`). "
                    "A plugin's tools can be given rules once the plugin is enabled."
                ),
                file=err,
            )
            return EXIT_FAILED
        if target is ToolRule.ALLOW and known[tool]:
            print(
                terminal_safe(
                    f"note: {tool} asks for approval itself, so a person is still "
                    "asked for every call."
                ),
                file=err,
            )
    if current is target:
        state = current.value if current is not None else "denied (it has no rule)"
        print(terminal_safe(f"Nothing to change: {tool} is already {state}."), file=out)
        return EXIT_OK

    before = current.value if current is not None else "deny"
    after = target.value if target is not None else "deny"
    widening = target is not None and (current is None or target is ToolRule.ALLOW)
    method = "not_required"
    if widening:
        approved, method = confirm(
            f"Change {tool} from {before} to {after} for {scope}?",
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
        lambda stored: stored.with_tool(tool, target),
        event=POLICY_CHANGED,
        data={"tool": tool, "from": before, "to": after, "confirmation": method},
    )
    print(terminal_safe(f"{tool}: {before} -> {after} for {scope}."), file=out)
    print(f"  recorded as audit record {record.sequence}", file=out)
    return EXIT_OK
