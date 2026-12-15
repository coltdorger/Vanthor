# ADR-0027 — Bind a Forge stage to the agent revision it queued

Accepted 2026-12-14 by the founder for Phase 1, B02.

## Context

The [Phase 0 probe](../development/phase-0-baseline.md#5-defect-register)
approved a coder with a limit of 16 calls. An edit raised it to 99. The
worker fetched that new revision and the queue accepted it. The worker and
the database agreed with each other, but the person had approved a different
configuration.

## Decision

Migration 25 adds `forge_stages.agent_revision`. Forge stores the revision
with the task in the transaction that queues it. The requirement gate binds
the planner, the plan and fix gates bind the coder, and automatic review
binds the reviewer selected when work settles. A fix round replaces the task
and revision together. The review continues to use the existing automatic
selection rule from ADR-0022. It has no separate human approval gate.

The queue may perform one scoped lookup on `forge_stages` by user, workspace
and task. It checks the revision under the write lock before granting a
lease or accepting a manual retry. Forge alone writes the stages and decides
their transitions. A worker checks earlier too, so it can report the blocked
task and continue with other work before opening a provider for that task.
The early check alone would allow an edit between inspection and claim.

Every revision change invalidates the stage, including a tighter limit or
disabling and re-enabling the agent. This sometimes costs an extra approval.
It avoids having to rank changes to models, tools and instructions by their
effect on authority. Ordinary tasks keep their existing revision rules.

## Upgrade and recovery

Stop old workers before upgrading. Read-only access to an old database does
not migrate it. A writer adds the column with an empty value for existing
rows. A current agent record cannot prove what someone approved previously.
Completed stages remain readable. A queued stage with no revision cannot run.

Use the [recovery steps](../runbooks/forge-with-claude-code.md#fresh-approval-for-a-blocked-stage)
to cancel and replace a blocked assignment. This repeats the existing gates
and preserves the old history. There is no in-place approval override.

The check governs each new lease. It does not terminate an existing run,
pin external provider settings, or protect against direct database edits.
