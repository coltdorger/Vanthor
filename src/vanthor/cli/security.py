"""The security wiring of one workspace (ADR-0018).

This is where the pieces that must not know about each other meet: the
policy store (``memory``), the policy's meaning (``security``) and plugins
(``plugins``). The runtime is handed the result: a registry, a policy and an
audit log, all fixed before the model is called.

* **Reading never creates anything.** A workspace with no stored policy has
  the default one, built from ``VANTHOR_ALLOWED_TOOLS``, and finding that out
  opens no database for writing.
* **Every change is a person's, and is recorded.** :func:`change_policy` is
  the only function in VANTHOR that stores a policy. It is called by the
  ``plugins`` and ``policy`` commands and by nothing else, and it writes the
  audit record in the same transaction.
* **Plugin code is started only here, and only if approved.**
  :func:`build_registry` loads the plugins the workspace's policy has
  enabled, after checking that each is still the plugin that was approved.
  By default each runs in a host process of its own (ADR-0019), and this
  process holds only proxies for its tools. :func:`close_plugin_hosts` ends
  those processes when the command is over.
"""

from __future__ import annotations

import contextlib
import getpass
import hashlib
from collections.abc import Callable, Iterable, Mapping
from dataclasses import dataclass
from pathlib import Path

from vanthor.cli.audit_key import load_argument_key
from vanthor.config.settings import Settings
from vanthor.core.errors import PluginError, StorageError, ToolRegistrationError
from vanthor.memory import (
    NO_REVISION,
    AuditEntry,
    AuditRecord,
    SQLiteSecurityStore,
    StoredPolicy,
    read_stored_policy,
)
from vanthor.memory.audit import PLUGIN_REFUSED
from vanthor.memory.forge import FILE_TOOLS
from vanthor.observability.events import terminal_safe
from vanthor.plugins import PluginCandidate, discover, load, prefix_conflict
from vanthor.plugins.host_process import close_all, load_hosted
from vanthor.security.policy import Decision
from vanthor.security.workspace import (
    PluginGrant,
    WorkspacePermissionPolicy,
    WorkspacePolicy,
)
from vanthor.tools.base import Tool
from vanthor.tools.builtin import builtin_registry
from vanthor.tools.registry import ToolRegistry

MAX_ACTOR_NAME_CHARS = 60
MAX_DETAIL_CHARS = 500
# The field of a policy-changing audit record that holds the hash of the
# policy document the change produced.
POLICY_HASH_FIELD = "policy_sha256"


def actor() -> str:
    """Who the audit log names for a change made at the command line.

    The OS account name, as the environment reports it. It is recorded, not
    verified: on a machine the user controls, it says whatever they set it
    to. What it is good for is telling apart the accounts of a shared
    machine that did not go out of their way to lie.
    """
    try:
        name = getpass.getuser()
    except Exception:  # no usable account name: a container with a bare UID, a stripped env
        name = ""
    cleaned = "".join(ch for ch in name if ch.isprintable() and not ch.isspace())
    return f"os:{cleaned[:MAX_ACTOR_NAME_CHARS] or 'unknown'}"


def open_argument_key(path: Path) -> bytes:
    """The key this database's argument digests are made with, created if needed."""
    return load_argument_key(path)


def open_store(path: Path) -> SQLiteSecurityStore:
    """The one place the CLI chooses the audit and policy backend."""
    return SQLiteSecurityStore(path)


@dataclass(frozen=True)
class LoadedPolicy:
    document: WorkspacePolicy
    # None when the workspace has never stored a policy: ``document`` is then
    # the default one.
    stored: StoredPolicy | None

    @property
    def revision(self) -> str:
        return NO_REVISION if self.stored is None else self.stored.revision


def load_policy(settings: Settings) -> LoadedPolicy:
    """The workspace's policy: the stored one, or the default. Creates nothing.

    A stored document that doesn't validate is an error, never a reason to
    fall back to the default: the default might allow what the document
    didn't.
    """
    scope = settings.scope()
    stored = read_stored_policy(settings.database_path(), scope)
    if stored is None:
        # The default allows the built-in tools the operator named in
        # VANTHOR_ALLOWED_TOOLS. Never one of an assignment's file tools
        # (ADR-0022, section 17.11, M1): those need a rule a person stored
        # with `vanthor policy allow`, which asks and is audited. Naming
        # them in an environment variable is necessary and not enough.
        named = (name for name in settings.allowed_tools if name not in FILE_TOOLS)
        return LoadedPolicy(WorkspacePolicy.default(named), None)
    try:
        return LoadedPolicy(WorkspacePolicy.from_json(stored.document), stored)
    except ValueError as exc:
        raise StorageError(f"the stored policy for {scope} can't be used: {exc}") from exc


def change_policy(
    settings: Settings,
    change: Callable[[WorkspacePolicy], WorkspacePolicy],
    *,
    event: str,
    data: dict[str, object],
) -> tuple[WorkspacePolicy, AuditRecord]:
    """Apply ``change`` to the workspace's policy and store it, with its record.

    The first change stores a document that starts from the default, so that
    nothing is granted or revoked merely because a document now exists.
    """
    loaded = load_policy(settings)
    updated = change(loaded.document)
    document = updated.to_json()
    try:
        # The record names the document it produced. `audit verify` compares
        # the newest such hash with the stored policy, so a policy edited in
        # the file, with no command and no record, is noticed.
        entry = AuditEntry(
            type=event, actor=actor(), data={**data, POLICY_HASH_FIELD: policy_hash(document)}
        )
    except ValueError as exc:
        # No record, no change: a policy is never stored without one.
        raise StorageError("this change can't be described in one audit record") from exc
    store = open_store(settings.database_path())
    _stored, record = store.put_policy(
        settings.scope(), document, expected_revision=loaded.revision, audit=entry
    )
    return updated, record


def policy_hash(document: str) -> str:
    """SHA-256 of a policy document, as the text that is stored."""
    return hashlib.sha256(document.encode("utf-8")).hexdigest()


# ---------------------------------------------------------------- plugins
def grant_problem(name: str, grant: PluginGrant, candidate: PluginCandidate | None) -> str | None:
    """Why an enabled plugin must not be loaded, or None if it is the one approved."""
    fix = (
        f"Look at it with `vanthor plugins show {name}`, then approve it again with "
        f"`vanthor plugins enable {name}` or turn it off with `vanthor plugins disable {name}`."
    )
    if candidate is None:
        return (
            f"plugin {name} is enabled in this workspace but is not available: its package "
            f"{grant.module} is not named in VANTHOR_PLUGIN_MODULES or installed, or its "
            f"manifest can't be read. Make it available, or run "
            f"`vanthor plugins disable {name}`."
        )
    if candidate.module != grant.module:
        return (
            f"plugin {name} was approved as package {grant.module} and is now offered by "
            f"package {candidate.module}. {fix}"
        )
    if candidate.manifest.digest() != grant.manifest_digest:
        return (
            f"plugin {name} has a different manifest from the one that was approved "
            f"(now version {candidate.manifest.version}). {fix}"
        )
    if candidate.code_digest() != grant.code_digest:
        return f"the files of plugin {name} have changed since it was approved. {fix}"
    return None


def error_text(error: StorageError | PluginError) -> str:
    """What a person is told about ``error``: its message, and for a plugin
    that failed in its own code, what the plugin's exception said."""
    detail = getattr(error, "detail", "")
    if not detail:
        return error.message
    # One line, whatever the plugin put in it: its text must not be able to
    # start a line that looks like one of the harness's own.
    shown = terminal_safe(detail[:MAX_DETAIL_CHARS])
    return f"{error.message}\n  the plugin's own error text: {shown}"


@dataclass(frozen=True)
class LoadedPlugin:
    name: str
    version: str
    tools: tuple[Tool, ...]


def build_registry(
    settings: Settings,
    document: WorkspacePolicy,
    *,
    interactive: bool = False,
    environ: Mapping[str, str] | None = None,
) -> tuple[ToolRegistry, tuple[LoadedPlugin, ...]]:
    """The tools that exist in this workspace: built-ins and its enabled plugins.

    Only a foreground terminal can load trusted code (ADR-0030).
    Otherwise nothing is discovered and nothing is imported: the
    registry is the built-in one, as before plugins existed.

    Raises :class:`PluginError` if an enabled plugin is missing, has changed
    since it was approved, or misbehaves while loading. The run then does not
    start: a workspace quietly running without a plugin its owner enabled, or
    with one they never saw, are both worse than a clear error. The refusal
    is written to the audit log, in the harness's words only: what a
    plugin's exception said is shown to the person and not recorded.

    Each plugin runs in a host process of its own unless
    ``VANTHOR_PLUGIN_ISOLATION=in_process`` (ADR-0019). ``environ`` is the
    environment a host process's short allowlist of variables is copied
    from: the caller passes ``os.environ``, and with none the child gets no
    variable from this process at all. Whoever calls this also calls
    :func:`close_plugin_hosts` when the tools are no longer needed.

    ``grant_problem`` gives the readable reason for a plugin that changed.
    ``load`` then reads the package once more, compares that reading with the
    grant and imports from it, so the check that decides is the one made on
    the bytes that run.
    """
    registry = builtin_registry()
    if not interactive or not document.plugins:
        return registry, ()
    discovery = discover(settings.plugin_modules)
    known = set(discovery.plugins) | set(document.plugins)
    loaded: list[LoadedPlugin] = []
    for name, grant in sorted(document.plugins.items()):
        candidate = discovery.plugins.get(name)
        try:
            problem = grant_problem(name, grant, candidate)
            if problem is not None or candidate is None:
                raise PluginError(problem or f"plugin {name} is not available")
            conflict = prefix_conflict(candidate.manifest, known)
            if conflict is not None:
                raise PluginError(
                    f"{conflict}. Disable one of the two plugins, or make the other unavailable."
                )
            if settings.plugin_isolation == "in_process":
                tools = load(candidate, grant.config, approved_code_digest=grant.code_digest)
            else:
                tools = load_hosted(
                    candidate,
                    grant.config,
                    approved_code_digest=grant.code_digest,
                    capabilities=grant.capabilities,
                    environ=environ,
                )
            for tool in tools:
                try:
                    registry.register(tool)
                except ToolRegistrationError as exc:
                    raise PluginError(f"plugin {name}: {exc.message}") from exc
        except PluginError as exc:
            _record_refusal(settings, name, exc.message)
            raise
        loaded.append(LoadedPlugin(name=name, version=candidate.manifest.version, tools=tools))
    return registry, tuple(loaded)


def close_plugin_hosts() -> None:
    """End every plugin host process this process started. Safe to call twice."""
    close_all()


def _record_refusal(settings: Settings, name: str, reason: str) -> None:
    # Best effort: the refusal itself is already the safe outcome, and its
    # error is what the person needs to see, not a second one about the log.
    # ``reason`` is a PluginError's message: the harness's sentence, with at
    # most the *type* of an exception the plugin raised, never its text.
    with contextlib.suppress(StorageError, ValueError):
        open_store(settings.database_path()).append(
            settings.scope(),
            AuditEntry(
                type=PLUGIN_REFUSED,
                actor="runtime",
                data={"plugin": name, "reason": reason[:500]},
            ),
        )


def withheld_tools(document: WorkspacePolicy, registry: ToolRegistry) -> frozenset[str]:
    """The tools of the workspace's enabled plugins that ``registry`` does
    not have: what a person approved with a plugin and this run was not
    given, because its plugins were not loaded (ADR-0030) or one of them
    could not be. From the stored grants alone: no plugin is discovered,
    read or imported to answer."""
    approved = {name for grant in document.plugins.values() for name in grant.tools}
    return frozenset(approved - set(registry.names()))


def workspace_policy(
    settings: Settings, document: WorkspacePolicy, *, denied: Iterable[str] = ()
) -> WorkspacePermissionPolicy:
    scope = settings.scope()
    return WorkspacePermissionPolicy(
        document,
        user_id=scope.user_id,
        workspace_id=scope.workspace_id,
        builtin_allowlist=settings.allowed_tools,
        denied=denied,
    )


def tool_status(policy: WorkspacePermissionPolicy, tool: Tool) -> str:
    """``granted``, ``approval`` or ``denied``: what a call of ``tool`` would meet."""
    decision = policy.decide(tool).decision
    if decision is Decision.ALLOW:
        return "granted"
    return "approval" if decision is Decision.REQUIRE_APPROVAL else "denied"
