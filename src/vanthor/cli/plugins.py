"""``vanthor plugins``: see what is available and decide what this workspace trusts (ADR-0018).

``list`` and ``show`` read manifests. ``enable`` and ``disable`` change the
workspace's policy. **None of these four imports a plugin's code.** A plugin
runs for the first time in the next ``vanthor run`` (or ``vanthor tools``) of
a workspace where a person enabled it.

Enabling is the approval FOUNDATION §15 asks for before an untrusted plugin
is installed. The person is shown what the manifest declares and told, in
plain words, the part no manifest can change: the plugin's code will run
inside VANTHOR with everything this OS account can do.
"""

from __future__ import annotations

import argparse
import json
from typing import TextIO

from vanthor.cli import security
from vanthor.cli.approval import confirm
from vanthor.config.settings import Settings
from vanthor.core.errors import PluginError, StorageError
from vanthor.memory.audit import PLUGIN_DISABLED, PLUGIN_ENABLED
from vanthor.memory.forge import FILE_TOOLS
from vanthor.observability.events import terminal_safe
from vanthor.plugins import CAPABILITIES, PluginCandidate, discover, prefix_conflict
from vanthor.security.workspace import PluginGrant, ToolRule, WorkspacePolicy
from vanthor.tools.base import PLUGIN_NAME_PATTERN, RiskLevel

EXIT_OK, EXIT_FAILED, EXIT_USAGE = 0, 1, 2


# What a person is told before they are asked, by where the plugin's code
# will run (ADR-0019). Neither says "sandbox", because neither is one.
_ENFORCED = (
    "The list above is what it declares, not a limit VANTHOR enforces\non its code. "
    "What VANTHOR does enforce: the model can reach only the tools listed, only\nin "
    "this workspace, and only as the workspace's policy allows."
)
_TRUST = {
    "process": (
        "\nEnabling a plugin means trusting its code. It runs in a process of its own, as "
        "you. That\nkeeps it out of VANTHOR's memory and environment (it is not handed "
        "your API keys) and\nlets VANTHOR end a tool that hangs. It is not a sandbox: the "
        "plugin can still do what\nthis account can, reading and writing your files and "
        "using the network included.\n" + _ENFORCED
    ),
    "in_process": (
        "\nEnabling a plugin means trusting its code. With VANTHOR_PLUGIN_ISOLATION="
        "in_process it runs\ninside VANTHOR, as you, and can do anything this account "
        "can: read files, use the network,\nread environment variables (API keys "
        "included).\n" + _ENFORCED
    ),
}


def add_parser(sub: argparse._SubParsersAction[argparse.ArgumentParser]) -> None:
    plugins = sub.add_parser(
        "plugins", help="list, show, enable and disable plugins for this workspace"
    )
    actions = plugins.add_subparsers(dest="action", required=True)

    listing = actions.add_parser("list", help="available plugins and their state here")
    listing.add_argument("--json", action="store_true", help="print JSON")

    show = actions.add_parser("show", help="what one plugin declares, without running it")
    show.add_argument("name")
    show.add_argument("--json", action="store_true", help="print JSON")

    enable = actions.add_parser(
        "enable",
        help="trust a plugin in this workspace (asks first; approves it again after a change)",
    )
    enable.add_argument("name")
    enable.add_argument(
        "--set",
        action="append",
        default=[],
        metavar="KEY=VALUE",
        dest="config",
        help="a configuration value the plugin declares (repeatable; not for secrets)",
    )
    enable.add_argument(
        "--yes",
        action="store_true",
        help="approve without being asked (needed when there is no terminal)",
    )

    disable = actions.add_parser("disable", help="stop trusting a plugin in this workspace")
    disable.add_argument("name")


def run(
    args: argparse.Namespace, settings: Settings, out: TextIO, err: TextIO, stdin: TextIO
) -> int:
    try:
        if args.action == "list":
            return _list(args, settings, out, err)
        if PLUGIN_NAME_PATTERN.fullmatch(args.name) is None:
            print(terminal_safe(f"error: {args.name!r} is not a plugin name"), file=err)
            return EXIT_USAGE
        if args.action == "show":
            return _show(args, settings, out, err)
        if args.action == "enable":
            return _enable(args, settings, out, err, stdin)
        return _disable(args, settings, out, err)
    except (StorageError, PluginError) as exc:
        print(terminal_safe(f"error: {exc.message}"), file=err)
        return EXIT_FAILED


def _state(name: str, candidate: PluginCandidate | None, document: WorkspacePolicy) -> str:
    grant = document.plugins.get(name)
    if grant is None:
        return "available"
    if candidate is None:
        return "missing"
    return "enabled" if security.grant_problem(name, grant, candidate) is None else "changed"


def _list(args: argparse.Namespace, settings: Settings, out: TextIO, err: TextIO) -> int:
    discovery = discover(settings.plugin_modules)
    document = security.load_policy(settings).document
    names = sorted(set(discovery.plugins) | set(document.plugins))
    rows = []
    for name in names:
        candidate = discovery.plugins.get(name)
        grant = document.plugins.get(name)
        rows.append(
            {
                "name": name,
                "state": _state(name, candidate, document),
                "version": candidate.manifest.version if candidate else None,
                "approved_version": grant.version if grant else None,
                "module": candidate.module if candidate else (grant.module if grant else None),
                "tools": [tool.name for tool in candidate.manifest.tools] if candidate else [],
            }
        )
    scope = settings.scope()
    if args.json:
        document_json = {
            "user_id": scope.user_id,
            "workspace_id": scope.workspace_id,
            "plugins": rows,
            "problems": list(discovery.problems),
        }
        print(json.dumps(document_json, indent=2), file=out)
        return EXIT_OK
    print(terminal_safe(f"[PLUGIN] Workspace: {scope}"), file=err)
    for problem in discovery.problems:
        print(terminal_safe(f"[PLUGIN] Not available: {problem}"), file=err)
    if not rows:
        print("No plugins are available or enabled.", file=out)
        return EXIT_OK
    for row in rows:
        version = str(row["version"] or f"(approved {row['approved_version']})")
        count = len(discovery.plugins[str(row["name"])].manifest.tools) if row["version"] else 0
        line = f"{row['name']!s:<24} {row['state']!s:<10} {version:<12} {count} tool(s)"
        print(terminal_safe(line), file=out)
    return EXIT_OK


def _find(settings: Settings, name: str, err: TextIO) -> PluginCandidate | None:
    discovery = discover(settings.plugin_modules)
    candidate = discovery.plugins.get(name)
    if candidate is None:
        print(terminal_safe(f"error: no plugin named {name} is available"), file=err)
        for problem in discovery.problems:
            print(terminal_safe(f"  not available: {problem}"), file=err)
        print(
            "  A plugin is available when its package is named in VANTHOR_PLUGIN_MODULES "
            "or installed with a 'vanthor.plugins' entry point.",
            file=err,
        )
    return candidate


def _describe(candidate: PluginCandidate) -> list[str]:
    manifest = candidate.manifest
    lines = [
        f"Plugin {manifest.name} {manifest.version}",
        f"  {manifest.description}" if manifest.description else "  (no description)",
        f"  package:  {candidate.module} at {candidate.directory} (found by {candidate.source})",
        "  tools:",
    ]
    for tool in manifest.tools:
        approval = ", asks a human for every call" if tool.requires_approval else ""
        lines.append(f"    {tool.name}  (risk: {tool.risk.value}{approval})")
        if tool.description:
            lines.append(f"      {tool.description}")
    if manifest.capabilities:
        lines.append("  declares that it:")
        lines += [f"    {name}: {CAPABILITIES[name]}" for name in manifest.capabilities]
    else:
        lines.append("  declares no capabilities (no network, no files, no secrets)")
    if manifest.secrets:
        lines.append(
            "  asks to be handed these secrets (each only after you map it with "
            "`vanthor secrets map`):"
        )
        for secret in manifest.secrets:
            lines.append(f"    {secret.name}  {secret.description}".rstrip())
    if manifest.config:
        lines.append("  configuration:")
        for key, field in sorted(manifest.config.items()):
            default = "required" if field.required else f"default {field.default!r}"
            lines.append(f"    {key} ({field.type}, {default}) {field.description}".rstrip())
    return lines


def _show(args: argparse.Namespace, settings: Settings, out: TextIO, err: TextIO) -> int:
    candidate = _find(settings, args.name, err)
    if candidate is None:
        return EXIT_FAILED
    document = security.load_policy(settings).document
    state = _state(args.name, candidate, document)
    grant = document.plugins.get(args.name)
    if args.json:
        shown = {
            "state": state,
            "module": candidate.module,
            "directory": str(candidate.directory),
            "source": candidate.source,
            "manifest": candidate.manifest.model_dump(mode="json"),
            "manifest_digest": candidate.manifest.digest(),
            "code_digest": candidate.code_digest(),
            "approved": grant.model_dump(mode="json") if grant else None,
        }
        print(json.dumps(shown, indent=2), file=out)
        return EXIT_OK
    for line in _describe(candidate):
        print(terminal_safe(line), file=out)
    print(f"  manifest: sha256 {candidate.manifest.digest()}", file=out)
    print(f"  files:    sha256 {candidate.code_digest()}", file=out)
    print(terminal_safe(f"  state in {settings.scope()}: {state}"), file=out)
    if state == "changed" and grant is not None:
        problem = security.grant_problem(args.name, grant, candidate)
        print(terminal_safe(f"  {problem}"), file=out)
    return EXIT_OK


def default_rule(risk: RiskLevel, requires_approval: bool) -> ToolRule:
    """The rule a plugin's tool starts with: only a read-only tool that
    doesn't ask for approval itself runs without a human."""
    if risk is RiskLevel.READ_ONLY and not requires_approval:
        return ToolRule.ALLOW
    return ToolRule.APPROVAL


def _enable(
    args: argparse.Namespace, settings: Settings, out: TextIO, err: TextIO, stdin: TextIO
) -> int:
    raw: dict[str, str] = {}
    for item in args.config:
        key, separator, value = item.partition("=")
        if not separator or not key:
            print(terminal_safe(f"error: --set needs KEY=VALUE, not {item!r}"), file=err)
            return EXIT_USAGE
        raw[key] = value
    candidate = _find(settings, args.name, err)
    if candidate is None:
        return EXIT_FAILED
    manifest = candidate.manifest
    config = manifest.parse_config(raw)
    scope = settings.scope()
    # A tool's name says whose it is. Checked against every plugin that is
    # available or already enabled here, before anything is asked.
    others = set(discover(settings.plugin_modules).plugins)
    others |= set(security.load_policy(settings).document.plugins)
    conflict = prefix_conflict(manifest, others)
    if conflict is not None:
        raise PluginError(f"{conflict}: it can't be enabled while both are known here")
    # The names of the file tools of an engineering assignment are the
    # harness's (ADR-0022, decision 47), whether or not Forge's runs are
    # switched on here: a plugin's tool of that name would stand where a
    # person expects the tool that is confined to one checkout.
    reserved = sorted({tool.name for tool in manifest.tools} & set(FILE_TOOLS))
    if reserved:
        raise PluginError(
            f"plugin {manifest.name} declares a tool named {', '.join(reserved)}, which is "
            "the name of one of VANTHOR's own file tools: it can't be enabled"
        )

    for line in _describe(candidate):
        print(terminal_safe(line), file=err)
    print(_TRUST[settings.plugin_isolation], file=err)
    print("Plugin code runs only in interactive foreground commands. Workers omit it.", file=err)
    # Pinned before the question is asked: the approval is for what was on
    # disk when it was shown, not for what is there a moment later.
    grant = PluginGrant(
        module=candidate.module,
        version=manifest.version,
        manifest_digest=manifest.digest(),
        code_digest=candidate.code_digest(),
        tools=tuple(tool.name for tool in manifest.tools),
        capabilities=tuple(sorted(manifest.capabilities)),
        config=config,
        secrets=manifest.secret_names(),
    )
    approved, method = confirm(
        f"Enable {manifest.name} {manifest.version} for {scope}?",
        stdin=stdin,
        err=err,
        assume_yes=args.yes,
    )
    if not approved:
        reason = (
            "there is no terminal to ask on: use --yes to approve"
            if method == "non_interactive"
            else "not approved"
        )
        print(f"Nothing was changed ({reason}).", file=err)
        return EXIT_FAILED

    rules: dict[str, str] = {}

    def change(document: WorkspacePolicy) -> WorkspacePolicy:
        previous = document.plugins.get(manifest.name)
        same_manifest = previous is not None and previous.manifest_digest == grant.manifest_digest
        updated = _without_plugin(document, manifest.name).with_plugin(manifest.name, grant)
        for tool in manifest.tools:
            start = default_rule(tool.risk, tool.requires_approval)
            chosen = document.tools.get(tool.name)
            # A rule the person chose survives approving the same manifest
            # again (only the files changed). With a new manifest it survives
            # only if it is no more permissive than a new tool would start
            # with: an upgrade that turns a read-only tool into one that
            # writes must not inherit "allow".
            keep = chosen is not None and (
                same_manifest or not (chosen is ToolRule.ALLOW and start is ToolRule.APPROVAL)
            )
            rule = chosen if keep and chosen is not None else start
            updated = updated.with_tool(tool.name, rule)
            rules[tool.name] = rule.value
        return updated

    _document, record = security.change_policy(
        settings,
        change,
        event=PLUGIN_ENABLED,
        data={
            "plugin": manifest.name,
            "module": candidate.module,
            "version": manifest.version,
            "manifest_digest": grant.manifest_digest,
            "code_digest": grant.code_digest,
            "capabilities": list(grant.capabilities),
            # Names the plugin may be handed. Which variable each comes
            # from is a separate, separately recorded decision.
            "secrets": list(grant.secrets),
            "tools": rules,
            # Keys only. A configuration value could be something personal.
            "config_keys": sorted(config),
            "confirmation": method,
        },
    )
    print(terminal_safe(f"Enabled {manifest.name} {manifest.version} for {scope}."), file=out)
    for name, rule in sorted(rules.items()):
        print(f"  {name}: {rule}", file=out)
    print(f"  recorded as audit record {record.sequence}", file=out)
    return EXIT_OK


def _without_plugin(document: WorkspacePolicy, plugin: str) -> WorkspacePolicy:
    """``document`` without ``plugin`` and without the rules of its tools.

    "Its tools" are the ones its grant lists, which is exactly what a person
    approved. Not "every rule that starts with its prefix": the prefix of
    ``notes`` is also the start of every tool of a plugin called
    ``notes-extra``.
    """
    grant = document.plugins.get(plugin)
    for name in grant.tools if grant is not None else ():
        document = document.with_tool(name, None)
    return document.with_plugin(plugin, None)


def _disable(args: argparse.Namespace, settings: Settings, out: TextIO, err: TextIO) -> int:
    scope = settings.scope()
    name: str = args.name
    if name not in security.load_policy(settings).document.plugins:
        print(terminal_safe(f"error: plugin {name} is not enabled for {scope}"), file=err)
        return EXIT_FAILED
    # No question: this only takes trust away. It works for a plugin whose
    # package has gone missing too, which is when it is needed most.
    _document, record = security.change_policy(
        settings,
        lambda document: _without_plugin(document, name),
        event=PLUGIN_DISABLED,
        data={"plugin": name},
    )
    print(terminal_safe(f"Disabled {name} for {scope}."), file=out)
    print(f"  recorded as audit record {record.sequence}", file=out)
    return EXIT_OK
