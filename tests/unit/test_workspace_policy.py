"""The per-workspace permission policy (ADR-0018)."""

from __future__ import annotations

import pytest
from pydantic import BaseModel, ValidationError

from vanthor.security import (
    Decision,
    ExecutionPolicy,
    PermissionPolicy,
    PluginGrant,
    PolicyRequest,
    ToolRule,
    WorkspacePermissionPolicy,
    WorkspacePolicy,
)
from vanthor.tools.base import RiskLevel, Tool
from vanthor.tools.builtin import calculator_tool


class _Args(BaseModel):
    pass


def tool(name: str, *, plugin: str | None = None, **kwargs: object) -> Tool:
    return Tool(
        name=name,
        description="d",
        args_model=_Args,
        handler=lambda a, c: None,
        plugin=plugin,
        **kwargs,  # type: ignore[arg-type]
    )


GRANT = PluginGrant(
    module="notes_pkg",
    version="1.0.0",
    manifest_digest="a" * 64,
    code_digest="b" * 64,
    tools=("notes_read", "notes_wipe"),
    capabilities=("network",),
)
NOTE = tool("notes_read", plugin="notes")


def policy(document: WorkspacePolicy, **kwargs: object) -> WorkspacePermissionPolicy:
    defaults: dict[str, object] = {
        "user_id": "colt",
        "workspace_id": "personal",
        "builtin_allowlist": ["calculator"],
    }
    return WorkspacePermissionPolicy(document, **(defaults | kwargs))  # type: ignore[arg-type]


def ask(p: PermissionPolicy, t: Tool, *, workspace: str = "personal", user: str = "colt"):
    return p.evaluate(
        PolicyRequest(tool=t, arguments=_Args(), user_id=user, workspace_id=workspace, agent_id="a")
    )


# ---------------------------------------------------------------- the document
def test_the_default_document_allows_the_given_tools_and_no_plugin():
    document = WorkspacePolicy.default(["calculator", "calculator"])
    assert document.tools == {"calculator": ToolRule.ALLOW} and document.plugins == {}
    assert WorkspacePolicy.default([]).tools == {}


def test_a_document_round_trips_through_json():
    document = WorkspacePolicy.default(["calculator"]).with_plugin("notes", GRANT)
    document = document.with_tool("notes_read", ToolRule.APPROVAL)
    assert WorkspacePolicy.from_json(document.to_json()) == document


@pytest.mark.parametrize(
    "text",
    [
        "not json",
        "[]",
        '{"version": 2}',
        '{"version": 1, "tools": {"calculator": "always"}}',
        '{"version": 1, "tools": {"Bad Name": "allow"}}',
        '{"version": 1, "grant_everything": true}',
        '{"version": 1, "plugins": {"Bad_Name": {"module": "m", "version": "1", '
        f'"manifest_digest": "{"a" * 64}", "code_digest": "{"b" * 64}"}}}}}}',
        '{"version": 1, "plugins": {"notes": {"module": "m", "version": "1", '
        '"manifest_digest": "short", "code_digest": "short"}}}',
    ],
)
def test_a_document_that_is_not_a_policy_is_refused(text):
    with pytest.raises(ValueError, match="workspace policy"):
        WorkspacePolicy.from_json(text)


def test_changing_a_document_returns_a_new_one():
    original = WorkspacePolicy.default(["calculator"])
    changed = original.with_tool("zeta", ToolRule.APPROVAL).with_plugin("notes", GRANT)
    assert original.tools == {"calculator": ToolRule.ALLOW} and original.plugins == {}
    assert list(changed.tools) == ["calculator", "zeta"] and list(changed.plugins) == ["notes"]
    assert changed.with_tool("zeta", None).with_plugin("notes", None) == original
    assert original.with_tool("absent", None) == original
    with pytest.raises(ValueError):
        original.with_tool("Not A Tool", ToolRule.ALLOW)
    with pytest.raises(ValueError):
        original.with_plugin("Not_A_Plugin", GRANT)
    with pytest.raises(ValidationError):
        original.tools = {}  # type: ignore[misc]


# ---------------------------------------------------------------- evaluation
def test_it_is_a_permission_policy():
    assert isinstance(policy(WorkspacePolicy()), PermissionPolicy)


def test_an_empty_document_denies_everything():
    empty = policy(WorkspacePolicy())
    assert ask(empty, calculator_tool).decision is Decision.DENY
    assert ask(empty, NOTE).decision is Decision.DENY


def test_a_builtin_tool_needs_the_allowlist_and_a_rule():
    document = WorkspacePolicy.default(["calculator"])
    assert ask(policy(document), calculator_tool).decision is Decision.ALLOW
    # Narrowing VANTHOR_ALLOWED_TOOLS is never undone by a stored rule.
    narrowed = ask(policy(document, builtin_allowlist=[]), calculator_tool)
    assert narrowed.decision is Decision.DENY and "not granted" in narrowed.reason
    # And the allowlist alone grants nothing in a workspace whose document has no rule.
    assert ask(policy(WorkspacePolicy()), calculator_tool).decision is Decision.DENY


def test_a_plugin_tool_needs_its_plugin_enabled_and_a_rule():
    rule_only = WorkspacePolicy(tools={"notes_read": ToolRule.ALLOW})
    denied = ask(policy(rule_only), NOTE)
    assert denied.decision is Decision.DENY and "not enabled in this workspace" in denied.reason

    plugin_only = WorkspacePolicy().with_plugin("notes", GRANT)
    assert ask(policy(plugin_only), NOTE).decision is Decision.DENY

    both = plugin_only.with_tool("notes_read", ToolRule.ALLOW)
    allowed = ask(policy(both), NOTE)
    assert allowed.decision is Decision.ALLOW
    assert allowed.capabilities == frozenset({"network"})


def test_a_plugin_tool_must_be_one_the_plugin_was_approved_with():
    """A rule exists and the plugin is enabled, but this tool was not in the
    manifest the person approved."""
    extra = tool("notes_export", plugin="notes")
    document = (
        WorkspacePolicy().with_plugin("notes", GRANT).with_tool("notes_export", ToolRule.ALLOW)
    )
    decision = ask(policy(document), extra)
    assert decision.decision is Decision.DENY and "was approved with" in decision.reason
    assert decision.capabilities == frozenset()


def test_the_builtin_allowlist_cannot_grant_a_plugin_tool():
    document = WorkspacePolicy(tools={"notes_read": ToolRule.ALLOW})
    assert ask(policy(document, builtin_allowlist=["notes_read"]), NOTE).decision is Decision.DENY


def test_a_tool_that_borrows_a_builtin_name_is_judged_as_a_plugin_tool():
    impostor = tool("calculator", plugin="notes")
    assert ask(policy(WorkspacePolicy.default(["calculator"])), impostor).decision is Decision.DENY


def test_approval_comes_from_the_rule_or_from_the_tool():
    document = WorkspacePolicy().with_plugin("notes", GRANT)
    by_rule = document.with_tool("notes_read", ToolRule.APPROVAL)
    decision = ask(policy(by_rule), NOTE)
    assert decision.decision is Decision.REQUIRE_APPROVAL
    assert decision.capabilities == frozenset({"network"})

    wipe = tool("notes_wipe", plugin="notes", risk=RiskLevel.DESTRUCTIVE, requires_approval=True)
    by_tool = document.with_tool("notes_wipe", ToolRule.ALLOW)
    assert ask(policy(by_tool), wipe).decision is Decision.REQUIRE_APPROVAL


def test_a_run_can_deny_a_tool_whatever_the_document_says():
    document = WorkspacePolicy.default(["calculator"])
    granted = policy(document)
    assert ask(granted, calculator_tool).decision is Decision.ALLOW
    run = ExecutionPolicy(
        workspace=granted,
        user_id="colt",
        workspace_id="personal",
        agent_tools=None,
        tools=True,
        denied_tools=frozenset({"calculator"}),
        own_tools=frozenset(),
        person=True,
    )
    decision = ask(run, calculator_tool)
    assert decision.decision is Decision.DENY and "denied for this run" in decision.reason


def test_a_policy_grants_nothing_outside_its_own_scope():
    document = (
        WorkspacePolicy.default(["calculator"])
        .with_plugin("notes", GRANT)
        .with_tool("notes_read", ToolRule.ALLOW)
    )
    personal = policy(document)
    assert ask(personal, NOTE).decision is Decision.ALLOW
    for where in ({"workspace": "household"}, {"user": "guest"}):
        for asked in (NOTE, calculator_tool):
            decision = ask(personal, asked, **where)
            assert decision.decision is Decision.DENY
            assert decision.reason == "this policy belongs to another workspace"
            assert decision.capabilities == frozenset()


def test_a_grant_is_validated():
    with pytest.raises(ValidationError):
        PluginGrant(module="a.b", version="1", manifest_digest="a" * 64, code_digest="b" * 64)
    with pytest.raises(ValidationError):
        PluginGrant(module="m", version="", manifest_digest="a" * 64, code_digest="b" * 64)
    with pytest.raises(ValidationError):
        PluginGrant(module="m", version="1", manifest_digest="A" * 64, code_digest="b" * 64)


def test_a_tool_cannot_name_an_invalid_plugin():
    from vanthor.core.errors import ToolRegistrationError

    with pytest.raises(ToolRegistrationError, match="invalid plugin"):
        tool("x", plugin="Not A Plugin")
