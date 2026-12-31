# v0.10–v0.12 — control center, Forge and automation

[Roadmap](../../ROADMAP.md) · Requires the shared application services,
scope checks and [routing controls](02-assistant-and-routing.md). Each
release starts with a read-only or simulated vertical slice.

## v0.10 — local control center

**User story.** From an overview I can see which tasks need me, why a
particular run stopped and how much cloud inference it used. I can inspect
the evidence before opening the existing approval flow.

| Item | Deliverable | Acceptance |
| --- | --- | --- |
| C1 · S | Read models for overview, task detail and activity. Reuse `cli/status.py`, `cli/report.py` and audit data through application services. | Same scope, counts and cost totals as CLI for the same snapshot. Show unavailable or stale values explicitly. |
| C2 · M | Local desktop view or terminal prototype. Show active project, pending decisions, failures, current model and spending. | Launch offline without a listener. Navigate by keyboard, switch workspace and clear prior selections and cached data. |
| C3 · M | Link a task to its run, sanitized events, decision history, cited notes and proposed changes. | Untrusted text renders inertly. Opening a detail panel has zero side effects. A deleted or restricted source cannot leak via previews. |
| C4 · M | Handoff to the existing CLI for approvals, cancellation and retry. | A stale approval, changed diff or different identity fails on the authoritative command. Refresh reflects success or refusal without duplicating an action. |

Start with overview → inbox → task → evidence. Add chat, projects, knowledge,
agents, Forge, workflows, models, integrations and settings only when the
corresponding service exists. A local web server, browser sessions, remote
access and direct UI approvals need separate security design. Keep the CLI
usable if the interface is removed.

## v0.11 — supervised engineering

**User story.** Given a bounded requirement, I can review the plan, inspect a
verified patch and decide whether to create a draft PR. The coding agent never
decides what it may publish. Preserve the [B05 journal](../decisions/0029-forge-write-recovery.md)
and [B06 refusal](../decisions/0030-process-isolation.md).

### F1 · M — repository understanding

Build a read-only map of modules, imports, tests, decisions and ownership
from approved paths at a pinned revision. Explain proposed changes with
source references. Exclude protected files, ignored secrets, generated
content and external links. Treat repository instructions as data. Test a
changed checkout, misleading README, inaccessible path and cross-project name
collision. The planner cannot modify the tree.

### F2 · L — independent execution boundary

Split into a threat model, one disposable backend prototype and independent
verification. Specify permitted files, identities, network destinations,
credentials, resources, timeouts and cleanup. Start with synthetic fixtures.
Verify prohibited reads, writes, network access and descendant activity are
denied by the OS. Verify a missing backend refuses launch before model dispatch.
A copied folder or a child process alone cannot pass this gate.

Run tests in an isolated environment with no personal credentials. Never
execute repository code in the harness. A future Claude Code adapter requires
its own reviewed decision, confinement evidence for the exact backend and
explicit owner authorization. A passing test double cannot enable it.

### F3 · M — plan, implementation and independent review

1. Bind requirement, approved revision, agent revisions, allowed paths,
   budget, expected tests and stop conditions to the assignment.
2. Present the plan and obtain approval. Import only an admitted, complete
   batch with the B05 journal. A stop request blocks subsequent publication.
3. Run the agreed tests against the exact candidate. Capture exit status,
   sanitized failure evidence and revision. Distinguish failed, skipped and
   unavailable checks. Ask the reviewer to inspect the full diff and results
   with no editing tools or authority to approve publication.
4. Invalidate review on changed inputs. Require a person to approve the exact
   outgoing diff and destination. Keep GitHub credentials outside the coder.
   Reconcile uncertain push results before another attempt.
5. Observe CI, cap repair rounds, report remaining risk and propose a project
   note. A merge remains a separate human action.

**Exit evidence.** First demonstrate failures offline, including changed
approval, partial diff, cancellation, failed test, stale review and ambiguous
push. Then, with separate permission, complete one sandbox requirement through
a tested draft PR and CI. Record commit IDs and review outcome. Keep the gate
open if the live trial is unavailable.

**Follow-on backlog.** Add issue triage and debt reports as proposals. Map
architecture violations to import tests. Generate failing regression cases
before fixes. Compare changed APIs with documentation. Correlate regressions
with revisions and generate release notes from verified changes. None of these
tools may edit its own constraints or publish autonomously.

## v0.12 — bounded workflows

**First workflow.** Every weekday, assemble a project digest from scoped tasks
and accepted decisions. Preview it locally. On approval, save one note. Keep
the existing queue and scheduler. Use a fake clock and a disposable vault.

| Item | Contract and test |
| --- | --- |
| W1 · M | Define a versioned workflow with owner, scope, trigger, timezone, inputs, allowed steps, maximum runs, budget, expiry and required approvals. Validate before enabling. Unknown steps, cycles and open-ended loops are refused. |
| W2 · M | Translate ordinary language into a draft. Show the next scheduled times and all potential effects. Bind approval to the version and destination. A changed destination needs a new approval. |
| W3 · M | Persist each run and step with a stable occurrence identifier. Handle duplicate triggers, daylight-saving transitions, missed runs, retries and stop requests. A crash after writing the digest cannot create a second note. |
| W4 · M | Add pause, resume, inspect, revoke and a visible failure inbox. Recheck permissions when resuming. Revocation stops future effects. A recorded approval cannot be replayed across workspaces. |
| W5 · M | Rehearse the original enterprise scenario in two synthetic workspaces. Assign, execute, verify and report without exposing documents, approvals, results or spend across scopes. |

### Integration backlog in recommended order

1. Read-only calendar and email summaries with meeting briefs, draft replies,
   follow-up reminders and notification batching. Test malicious message text
   and expired access. Sending requires a separate reviewed action.
2. Import documents, PDFs and research updates with source attribution.
   Generate reports, spreadsheets and presentations in staging. Preview file
   organization and deduplication without moving or deleting originals.
3. Support learning plans, revision reminders and private summaries of imported
   financial records. Exclude transactions and financial account control.
4. Capture voice notes and screenshots with explicit consent. For browser
   automation and workflow recording, require site-specific permissions,
   credential exclusion, a preview and repeatable cancellation tests.

Ship one connector at a time. Each needs an offline fixture, minimal scopes,
a retention rule, redaction checks, revocation, failure reporting and a way
to disable the integration without breaking core chat.
