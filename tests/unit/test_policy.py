from tests.conftest import run
from vanthor.security.policy import (
    AllowlistPolicy,
    ApprovalRequest,
    Decision,
    DenyAllPolicy,
    DenyingApprover,
    PolicyRequest,
)
from vanthor.tools.base import Tool
from vanthor.tools.builtin.calculator import CalculatorArgs, calculate, calculator_tool

ARGS = CalculatorArgs.model_validate({"operation": "add", "a": 1, "b": 2})


def request(tool: Tool = calculator_tool) -> PolicyRequest:
    return PolicyRequest(tool=tool, arguments=ARGS, user_id="u", workspace_id="w", agent_id="a")


def test_empty_policy_denies_everything():
    assert AllowlistPolicy().evaluate(request()).decision is Decision.DENY
    assert DenyAllPolicy().evaluate(request()).decision is Decision.DENY


def test_explicit_grant_allows():
    assert AllowlistPolicy(["calculator"]).evaluate(request()).decision is Decision.ALLOW


def test_grant_is_exact_match_only():
    for near_miss in ["Calculator", "calculator ", "calc", "*"]:
        decision = AllowlistPolicy([near_miss]).evaluate(request())
        assert decision.decision is Decision.DENY


def test_policy_can_require_approval():
    policy = AllowlistPolicy(["calculator"], approval_required=["calculator"])
    assert policy.evaluate(request()).decision is Decision.REQUIRE_APPROVAL


def test_tool_declared_approval_overrides_a_plain_grant():
    tool = Tool(
        name="calculator",
        description="needs approval",
        args_model=CalculatorArgs,
        handler=calculate,
        requires_approval=True,
    )
    decision = AllowlistPolicy(["calculator"]).evaluate(request(tool))
    assert decision.decision is Decision.REQUIRE_APPROVAL


def test_default_approver_declines():
    req = ApprovalRequest(
        execution_id="e", tool_call_id="c", tool_name="t", arguments={}, reason="r"
    )
    assert run(DenyingApprover().request(req)) is False
