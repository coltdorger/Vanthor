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

*(The next paragraph was replaced on 2026-12-15. See the amendment at the end.)*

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

## Amendment, 2026-12-15: the check belongs to Forge

Accepted by the founder on 2026-12-15, after the independent review of
Phase 1 (finding R1). The rule above stands: a stage runs only at the agent
revision Forge stored when it queued the task. What changed is where the
rule is enforced.

### What was wrong

The first version put the comparison inside the task queue
(`memory/sqlite_agents.py`), as a query on `forge_stages`. That had three
costs.

- **It crossed a module boundary.** The queue is generic: it knows agents,
  tasks and leases. Since slice 3 an invariant test has said that no
  statement of the queue names a Forge table, so that Forge's state machine
  can be read in one place. The query broke that rule, one invariant test
  was edited to allow it, and two others stayed red.
- **The statement was built at run time**, in a local variable, where every
  other statement of the queue is a named constant.
- **A blocked stage waited for ever.** The queue could refuse the claim but
  could not end the assignment, because only Forge moves a stage. The task
  stayed queued, every worker round reported the same problem and exited
  with an error, and the only way out was two manual cancels.

### What it is now

`forge_run.prepare`, which already decides whether a claimed stage task may
run (repository still registered, checkout not moved, sandbox mark, cost
limit), asks the Forge store for the revision of the stage
(`SQLiteForgeStore.stage_revision`) and compares it with the agent of the
claim. If they differ, or the stage has no stored revision, the run is
refused with the existing reason `agents_changed`:

- the refusal is recorded (`forge.refused`), and a `planning` or `working`
  assignment fails in the same write (`forge.stage.failed`), like every
  other refused run;
- a `reviewing` assignment becomes `ready` with no verdict and the reason
  `run_refused`, which is the existing rule for a review that could not be
  made (ADR-0021, decision 36). A person then decides at the push gate
  without a reviewer's opinion, and can see why there is none;
- no model is asked and no tool is built.

The queue has no Forge query any more, and the worker has no early check.

### Why this is still safe against an edit between check and run

The first version argued that only a check under the claim's write lock is
free of a race. That is true for a check made *before* the claim. This one
is made *after* it, and compares two values that can no longer change:

- the stage's revision is written once per task. A fix round replaces the
  task and the revision together, so for one task it never changes;
- the agent of the claim is the copy the queue returned when it granted the
  lease, having checked under its lock that the agent was at the revision
  the worker asked for. The run is built from that copy. An edit after the
  claim changes neither the copy nor the run.

So the comparison needs no lock, and nothing between it and the run can
make it stale.

### Tradeoffs

- A refused stage now uses one claim (the task is claimed, refused and
  failed), where the first version refused before claiming. Every other
  Forge refusal already works this way.
- `vanthor agents retry` accepts a failed stage task again. The retried
  task is refused when it is claimed (the assignment has failed, or the
  revision still differs). The first version refused the retry itself.
  One rule in one place was preferred to the same rule in three.
- The failed assignment keeps its checkout until a person cancels it, as
  every failed assignment does, so the work in it can be inspected first.

A more general design would give every task the revision of the agent it
was queued for and let the queue compare them for all tasks, with no
knowledge of Forge. That is a larger change (a migration, and a rule for
schedules, triggers and delegations) and is left for the Phase 2
restructuring.
