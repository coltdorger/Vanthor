# ADR-0008: Default-deny permissions and workspace isolation

- **Date:** 2026-11-24
- **Status:** Accepted (permission slice implemented; workspace enforcement planned for v0.4)

## Context

VANTHOR will act for multiple users across personal, household and enterprise contexts. A
compromised or confused model must not be able to do more than it was explicitly allowed.
FOUNDATION §15 requires least privilege, default deny, approvals and no self-escalation.

## Decision

- `PermissionPolicy.evaluate(PolicyRequest) -> PolicyDecision(ALLOW | DENY | REQUIRE_APPROVAL)`.
  `PolicyRequest` carries the validated arguments plus `user_id`, `workspace_id` and `agent_id`,
  so later policies can be scoped by identity and workspace without an interface change.
- `AllowlistPolicy` grants exact tool names only (no wildcards), and its empty form denies
  everything. `AgentRuntime` has **no default policy**: forgetting to configure security is a
  `TypeError`, not an open door.
- Approval is a separate `Approver` protocol. The default `DenyingApprover` declines.
- Policy, approver, limits and the exposed tool set are fixed per execution and unreachable from
  model output or tool handlers.
- Every execution carries `user_id` and `workspace_id` now. From v0.4, memory, tools and data
  access will be partitioned by workspace, and personal, household and enterprise workspaces will
  never share data or permissions.

## Consequences

- New capability = explicit grant, which keeps the audit trail clear.
- Policy evaluation is synchronous and pure today. A future policy engine (for example per-argument
  rules or spend limits) plugs into the same protocol.

## Security implications

This *is* the security boundary. `tests/security/` locks in the invariants: no implicit grants,
no exposure of unlisted tools, injection text can't change tools or policy.
