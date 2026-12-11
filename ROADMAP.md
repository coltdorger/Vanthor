# VANTHOR roadmap

Provisional plan from [FOUNDATION.md §12](FOUNDATION.md#12-development-roadmap). Dates are
targets, not promises. Re-evaluate at the end of every sprint against verified progress.

Legend: ✅ done · 🟡 in progress · ⬜ not started

| Version | Name | Target | Release gate | Status |
|---|---|---|---|---|
| v0.1 | **Genesis** | Nov 24 – Dec 6, 2026 | Complete model → tool → model cycle on our own harness | 🟡 |
| v0.2 | Intelligence gateway | Dec 2026 | Same workflows across multiple providers with no core changes | 🟡 |
| v0.3 | Persistent memory | Jan 2027 | Resume conversations and retrieve project knowledge across sessions | 🟡 |
| v0.4 | Extensibility & security | Feb 2027 | Controlled plugins, enforceable permissions across isolated workspaces | 🟡 |
| v0.5 | Persistent agents | Mar 2027 | A background agent completes bounded tasks without an interactive session | 🟡 |
| v0.6 | Multi-agent orchestration | Apr 2027 | Specialized agents collaborate with observable histories | 🟡 |
| v0.7 | Forge | May 2027 | Approved engineering assignment, from requirements to tested PR | 🟡 slices 1 to 5 of 7 built (5: push and draft pull request, sandbox repository only), runs switched off by default ([ADR-0022](docs/decisions/0022-v07-plan-forge.md)) |
| v0.8 | Enterprise & Mission Control | Jun – Jul 2027 | Simulated end-to-end enterprise workflow | ⬜ planned in 10 slices (one optional), nothing built ([ADR-0024](docs/decisions/0024-v08-plan-enterprise-and-mission-control.md)). Blocked on founder decisions 1 to 5, 13, 15 and 17 |
| v0.9 | Ambient intelligence | Aug – Sep 2027 | Personalized voice interaction and authorized device automation | ⬜ planned as the home assistant in 9 phases, nothing built ([ADR-0025](docs/decisions/0025-v09-plan-home-assistant.md)) |
| v1.0 | Operational platform | Oct – Nov 2027 | Stable, documented, independently evaluated platform | ⬜ |

## v0.1 Genesis: progress

| Area | Item | Status |
|---|---|---|
| Infrastructure | Local environment inspected (VAN-001) | ✅ |
| | Private GitHub repository (VAN-002) | 🟡 repo live and private; laptop clone pending |
| | Mission Control board (VAN-003) | ⬜ issues and labels done; board waits on the `project` scope |
| | README, ADRs, architecture docs, agent instructions (VAN-004..006) | ✅ |
| | Python package, uv, Ruff, mypy, pytest (VAN-007) | ✅ |
| Harness | Messages, provider interface, mock providers (VAN-008..010) | ✅ |
| | Tool registry, validation, calculator, default-deny policy (VAN-011..014) | ✅ |
| | Runtime, bounded loop, states, limits, events, cancellation (VAN-015..020) | ✅ |
| Verification | Test suites for the happy path and negative paths (VAN-021..025) | ✅ |
| | CLI (VAN-026), configuration (VAN-028) | ✅ |
| | GitHub Actions CI (VAN-027) | ✅ green on `main` |
| | FastAPI health endpoint (VAN-029) | ⬜ deferred to v0.2 (see devlog) |
| | Foundation review and v0.1.0 (VAN-030) | 🟡 review done (#34), release PR open |

## v0.2 preview: what's next

1. `gateway/anthropic.py`: first hosted provider (plain `anthropic` SDK), behind an optional
   extra. ✅ (ADR-0014. Still needs a manual smoke test with a real API key before v0.2 ships)
2. `gateway/ollama.py`: local models (Ollama is already installed on the dev laptop). ✅
   (ADR-0011. The recommended first real provider. Still needs a smoke test against a real
   Ollama server)
3. A provider-contract test suite every adapter must pass (including the mock). ✅ (ADR-0011,
   `tests/contract/`)
4. Streaming events in the gateway interface. ✅ (ADR-0013: an optional `stream()` capability,
   one accumulator, `vanthor run --stream`)
5. Cost tracking: a per-model price table, with `Usage` converted to currency per execution.
   ✅ (ADR-0012, with per-model token tracking and a `max_cost` limit)
6. Basic model routing (a configurable choice by capability and cost). ✅ (ADR-0012: declared
   order, tool capability, fallback on transient failures)
7. FastAPI app with `/health` and `POST /executions` (local only, no public exposure).
8. A Docker / Compose development environment (once Docker is installed).
9. Experimental only: a CLI bridge to a signed-in Claude Code or Codex CLI, outside the product
   package and off by default. ✅ (ADR-0015) Removed on 2026-12-11 (ADR-0026, decision 14: Forge's coder
   bridge is its successor).

## v0.3 Persistent memory: progress

Both halves of the release gate have an end-to-end test that uses separate processes, with the
mock provider. Nothing has been verified yet with a real model or a real embedding model.

| Objective | Status |
|---|---|
| Persistent sessions, conversation storage, resume (`--save`, `--resume`, `vanthor sessions`) | ✅ ADR-0016 |
| Database migrations (our own runner, `PRAGMA user_version`) | ✅ ADR-0016 |
| Memory isolation by user and workspace | ✅ scope in every primary key, per-scope search index |
| Context budgeting (whole turns, newest first, separate cap for reference data) | ✅ ADR-0016/0017 |
| Document ingestion (`vanthor knowledge add`, text and Markdown) | ✅ ADR-0017 |
| Semantic retrieval (FTS5/BM25, plus optional Ollama embeddings) | ✅ ADR-0017. Needs a real-model smoke test and floor tuning |
| PostgreSQL integration | ⬜ deferred: SQLite first (founder's choice, 2026-11-25), Postgres needs a dependency approval |
| User profiles | ⬜ only a `VANTHOR_USER_ID` scope so far |

## v0.4 Extensibility and security: progress

The plan is [ADR-0018](docs/decisions/0018-v04-plan-plugins-permissions-and-audit.md), in four
slices. Slice 1 (the release-gate core), slice 2 (limits, stopping, secrets) and slice 3 (the plugin host process and the security evaluation, [ADR-0019](docs/decisions/0019-plugin-host-process.md)) are implemented. Slice 4 (authentication) waits for the HTTP API. The release gate has an end-to-end
test that runs the real CLI in separate processes for two workspaces
(`tests/security/test_plugin_security.py`), with the mock provider and the in-repo example
plugin. Nothing has been tried yet with a real model or a third-party plugin.

| Objective | Status |
|---|---|
| Plugin framework (manifest, discovery, per-workspace enable, loader checks, example plugin) | ✅ slice 1. Tools only: event handlers and integrations are not built |
| Tool permission policies (per-workspace document, `vanthor policy`) | ✅ slice 1 |
| Authorization | 🟡 slice 1: the workspace policy. Roles and per-agent rules wait for agents and the API |
| Human approval checkpoints (terminal prompt, `--approve`, every decision recorded) | ✅ slice 1 |
| Audit logs (per-workspace, append-only, hash-chained, `vanthor audit`) | ✅ slice 1. Tamper-evident, not tamper-proof |
| Authentication | 🟡 slice 1 records the OS account and claims nothing more. Real authentication needs a founder decision and the API |
| Spending limits | ✅ slice 2. Per run, per UTC day and per UTC month for a workspace, by reservation (`vanthor budget`, `vanthor usage`). Limits honest use: the ledger is a local file |
| Cancellation | ✅ slice 2 and 3. Ctrl-C ends a run cleanly, a stop file stops every run (`vanthor stop`). A plugin's tool is ended with its process, at its timeout, on Ctrl-C and on the stop file. A built-in tool's thread still can't be killed |
| Secure secret management | 🟡 slice 2: named secret references and a broker over environment variables (`vanthor secrets`), values kept out of events, audit, sessions and context. A secret store (keyring) needs a founder decision |
| Execution isolation | 🟡 slice 3: each enabled plugin runs in its own child process (the founder's decision of 2026-11-26, one recorded exception to the no-subprocess rule). A process boundary: no access to the harness's memory, no inherited API key, killable. **Not a sandbox:** files and network are not confined, which needs a further decision (ADR-0019) |
| Security evaluation | ✅ slice 3: `tests/security/evaluation/`, in CI. Hostile plugins, an injection corpus and policy fuzzing, each test marked as guaranteed or as a documented limit. Mock provider only: nothing has been tried against a real model |

**Waiting on the founder** (ADR-0018, "Decisions for the founder"): where secrets live, authentication before the API, whether every run is audited,
anchoring the audit log, where plugins may come from, audit retention. From slice 2: UTC or
local days for budgets, whether a per-run limit should be required with a budget, and whether
usage is always recorded. From slice 3 (ADR-0019): whether argument
validation after the policy decision is acceptable for hosted plugins, a real sandbox for the
child, Windows process trees, whether `in_process` should survive, and resource limits.

**Agent:** Claude Code. Slices 1 to 3 are merged into `milestone/v0.4` (PRs #54, #56, #58), and go to `main` together. Slice 4 starts with the HTTP API. Deferred review findings: #55, #57, #59.

## v0.5 Persistent autonomous agents: progress

The plan is [ADR-0020](docs/decisions/0020-v05-plan-persistent-autonomous-agents.md), in four
slices. Slice 1 (the release-gate core) is merged into `milestone/v0.5` (PR #61). Slice 2
(scheduling) is implemented on `feat/v05-scheduling`, with its own test through the real CLI
in separate processes (`tests/security/test_scheduling_gate.py`). Slice 3 (events: a stored
log per run, and triggers) is implemented on `feat/v05-events`, with its own test through the
real CLI (`tests/security/test_events_gate.py`). Slice 4 (operate: pruning, trends and a
budget per agent) is implemented on `feat/v05-operate`, with its own test through the real
CLI (`tests/security/test_operate_gate.py`). It deliberately did not build agent memory, an
approval inbox or policy rules per agent: ADR-0020, sections 12.4 to 12.6 say why. The release gate
has an end-to-end test that runs the real CLI in separate processes with no terminal
(`tests/security/test_agent_security.py`), with the mock provider, and a second one in which a
real worker process dies in the middle of a task. Nothing has been tried yet with a real model,
with cron or with Task Scheduler.

| Objective | Status |
|---|---|
| Agent registry (`vanthor agents create \| list \| show \| update \| enable \| disable`) | ✅ slice 1. An ID is never reused and there is no delete |
| Agent configuration (tools, pre-approved tools, provider and model, instructions, run limits, attempts) | ✅ slice 1. One validated document per agent, every change confirmed and audited |
| Persistent agent identities | 🟡 slice 1: the ID is in every task, run, event and audit record. An agent's own memory across tasks was planned for slice 4 and is **deferred**: it is the first channel from one run's output into another run's input, a decision for the founder (decisions 6 and 40), and not evaluated against a real model. ADR-0020, section 12.5 has the form it should take |
| Task queues (`agents enqueue \| tasks \| task \| cancel \| retry`) | ✅ slice 1. Durable, first in first out, per workspace |
| Background execution (`agents run-due`, `agents work`) | ✅ slice 1: a command that runs what is due and exits, for cron or Task Scheduler. No daemon, no listener. ✅ slice 2: `agents work --poll`, the same start in a foreground loop that ends on Ctrl-C and on the stop file |
| Execution recovery | ✅ slice 1. Leases with heartbeats and fencing tokens. One attempt by default: a task whose worker died is `failed` until a person retries it. A run that made no model call because of the budget, the stop file or a cancellation is handed back, at most 8 times. ✅ slice 2: the wait doubles after every failed attempt (backoff), `--one-at-a-time` per agent, `--dedupe-key` on enqueue |
| Agent performance tracking (`agents history`, `agents metrics`) | ✅ slice 1. Per run and per agent. ✅ slice 4: `agents metrics --by day \| week --periods N`, the same arithmetic per UTC day or week, an empty period shown as a line, and no verdict. Metrics count the runs that are stored, and say since when (`oldest run`) |
| Task scheduler (`agents schedule add \| update \| list \| show \| enable \| disable`) | ✅ slice 2. `every 15m` and `daily 06:30` (UTC). One task per firing, also with several workers. After missed firings, one task, not one each. Confirmed and audited like an agent |
| Internal event system (`agents log`, `agents trigger add \| update \| list \| show \| enable \| disable`) | ✅ slice 3. Each background run's events are stored, cleaned of secrets before they are cut, and read with `agents log TASK`: a log, not the audit record. A trigger queues a fixed objective for another agent when a task ends, in the same transaction, and passes nothing of that task on. A chain is at most 3 deep and 10 tasks. Retention of the log: `agents prune`, slice 4 |
| Retention (`agents prune`) | ✅ slice 4. Removes the stored events of old finished tasks (`--events-older-than`), or the tasks with their runs and events (`--older-than`). No default age. Looks only, unless `--apply`, and then asks. Never a queued or running task, never the audit log or the usage ledger. One `retention.pruned` audit record per write, in the same transaction. A pruned task's dedupe key stays taken. Nothing prunes by itself |
| Budget per agent (`agents create \| update --budget-day \| --budget-month`) | ✅ slice 4. The v0.4 reservation with one more thing to compare: it can only narrow what the workspace allows. An agent with nothing left is passed over and its tasks stay queued |
| Policy rules per agent | ⚪ not built: every rule the present policy could express per agent already exists as the agent's `tools` and `preapproved` lists. Rules about a call's arguments are their own ADR (ADR-0020, section 12.4) |
| Approval inbox | ⚪ deferred to v0.8 (Mission Control): it needs a run that can be suspended and resumed, which the runtime can't do (ADR-0020, section 12.6) |

**Waiting on the founder** (ADR-0020, "Decisions for the founder"): how background work is
started (cron only, a polling loop, a service), the default of one attempt, approvals with
nobody there (a stored list now, an inbox later), whether a pre-approval is too coarse, whether
a background run on a hosted provider must have a spending limit, agent memory, always-on audit
for background runs, missed schedule firings, one task at a time per agent, who may queue a
task, retention, an `agents/` package, lease defaults, and the worker's exit code. From
slice 2 (decisions 15 to 22): the schedule syntax, **the time zone of a schedule (UTC only
today)**, where an interval's grid starts, a schedule not queuing behind its own unfinished
task, what the two off switches mean for a schedule, no delete for schedules, how
`agents work` ends, and the backoff. From slice 3 (decisions 24 to 33): **whether a trigger
may pass anything of the ended task on (nothing today)**, the bounds of a chain (3 deep, 10
tasks, 4 triggers per agent), a loop of triggers being bounded instead of refused, a disabled
target agent, **what the stored log holds (content, cleaned of known secrets)**, no digest of
the log in the audit log, the stored answer being cleaned of secrets, retention now being
urgent, and the worker's exit code when a bound was reached or a log was not stored. From
slice 4 (decisions 34 to 44): pruning being manual with no default age, pruned runs leaving
the metrics, a pruned task's dedupe key staying taken, what a prune keeps back and never
touches, no `VACUUM`, **an agent over its budget waiting instead of failing**, **agent
memory (deferred)**, **the approval inbox (deferred to v0.8)**, no policy rules per agent,
trends being plain UTC days and weeks with no verdict, and whether every background run is
written to the usage ledger (44, from the review).

**Agent:** Claude Code. Slice 1 is merged (PR #61). Slice 2 is on `feat/v05-scheduling`,
waiting for review. Slice 3 (stored events and triggers) is on `feat/v05-events`, waiting
for review. Slice 4 (operate) is on `feat/v05-operate` (PR #67), with the fixes of its
review (ADR-0020, section 12.9).

## v0.6 Multi-agent orchestration: progress

The plan is [ADR-0021](docs/decisions/0021-v06-plan-multi-agent-orchestration.md), in four
slices. Slice 1 (the release-gate core: delegation) is implemented on `feat/v06-plan`, with
its own test through the real CLI in separate processes
(`tests/security/test_delegation_gate.py`), with the mock provider. Slice 2 (parallel
children and waiting, ADR-0021 section 15) is implemented on `feat/v06-parallel`. Slice 3
(independent verification, ADR-0021 section 17) is implemented on `feat/v06-verify`. Slice 4
(shared context and conflicts, ADR-0021 section 18) is implemented on `feat/v06-context`:
all four slices are built. **Nothing has been tried
with a real model**, and that matters more here than in any earlier milestone: whether a
model ends its run after delegating, and what it does with another agent's answer, is
behaviour the mock provider can't show (ADR-0021, section 13 and decision 16).

| Objective (FOUNDATION §6.9) | Status |
|---|---|
| Task delegation | 🟡 slice 1. A `delegate` tool, built by the worker for one claimed task. An agent may ask only the agents a person listed for it (`agents create \| update --delegate-to`, confirmed and audited). The queue decides, in one transaction with the audit record. At most 2 deep, 3 per run (1 in slice 1), 4 per task, 8 tasks per tree, and never an agent already above the task. Triggers and delegations share one chain: one queued task leads to at most 10 more (review fix, ADR-0021 section 14) |
| Parent and child executions | 🟡 slice 1. A delegated task names the task and the run that asked. The asking run ends, its task goes back to the queue, is not due while a child is unfinished, and is run again from the beginning with each child's answer as marked, cleaned and bounded data. No run is suspended: the runtime can't do that (ADR-0021, section 8). Slice 2: a person can store how long an agent's tasks wait (`--wait-at-most`, off by default). Past it the task is run again and is shown the child as not finished, and if it completes then, what it left queued is cancelled. `agents cancel --tree` cancels a task and every queued task below it in one write |
| Specialized agents | 🟡 slice 1: an agent's description is its role, shown to the model that chooses. Its tools, instructions, model and limits make it a specialist. Templates: planned |
| Resource allocation | 🟡 slice 1. Delegated work gets the tools and approvals both agents have and the smaller of every limit, stored on the child as a ceiling. The agent the tree began with pays for every run in it. Slice 2: an agent with a budget of its own can be delegated to, and its delegated run is counted against both budgets (one ledger row, two names, room needed in both). A share of the budget per child is deferred: ADR-0021, section 15.6 recommends a cost limit per tree instead |
| Controlled communication | 🟡 slice 1. One channel: an objective down, an answer up. No agent-to-agent message, no shared scratchpad |
| Observable histories (the release gate) | 🟡 slice 1. `vanthor agents tree TASK`, `agents task` (who delegated it, what it delegated), the stored log of every run (`agents log`, with a `delegation.results` event for what a run was shown), and audit records (`task.enqueued` by `delegation`, `delegation.refused`) |
| Parallel independent work | 🟡 slice 2. One run can hand work to up to 3 agents, each with a call of its own. Its task waits for all of them (or for the stored deadline) and its next run is shown every child, in the order they were asked. How many run at the same moment is the number of workers, as for any tasks (v0.5) |
| Independent verification | 🟡 slice 3. A person names a verifier per delegating agent (`agents create \| update --verify-with`, confirmed and audited). When a delegated task completes, the harness (no model) queues a task for the verifier in the same write. It is shown the request and the answer as marked data, runs with no tools, and must end with a `VERDICT` line that carries a random token chosen for that check, and `accepted`, `rejected` or `unsure`: anything else, also a verdict line the work wrote, is recorded as `unsure`, never as accepted. Never the agent that did the work, the agent that asked, one above, or one whose own work is below. The delegating task waits for the check as for the work (same deadline) and is shown the verdict beside the answer. A verdict causes nothing: no retry, no trigger. A check counts in the tree and the chain and is paid for by the agent the tree began with. Not checked: the final answer of the task a person queued. A verdict is a second model's opinion, not proof |
| Shared project context | 🟡 slice 4. Agents of a workspace already read the same project knowledge (v0.3). New: a delegated answer can be *proposed* as knowledge. The harness (no model, no tool) proposes the whole answer when the agent that asked is stored with `agents create \| update --propose-knowledge` (confirmed and audited). A proposal is a row no run is shown. A person decides each with `vanthor knowledge proposals list \| show \| accept \| reject`: one per command, never automatic, `--yes` only with the text's `--sha256`, document and decision and audit record in one transaction. At most 16,000 characters, 50 waiting, once per text. Where it came from (task, agent, asking task and agent, tree, hash) stays with it. A person's approval is a check, not a proof |
| Conflict resolution | 🟡 slice 4. Answers of one task's children to the same request text that are not the same text (or the same answer accepted by one check and rejected by another) are shown to the task next to each other and marked, and in `agents tree` and its JSON. **The harness resolves nothing**: it does not choose, hold back or store anything. A comparison of characters, with known misses (differently worded requests) and over-marking (reworded answers) |

**Waiting on the founder** (ADR-0021, "Decisions for the founder", 1 to 18. 17 and 18 are
from the review: a withdrawn delegation failing the work still queued for it, and one count
for triggers and delegations): **how a parent
waits (its task is run again, the decision a later slice can't cheaply undo)**, who may
delegate to whom (a stored list, four gates in all), **whose budget pays (the agent the tree
began with)**, authority only narrowing at run time, the bounds, what a parent's next run is
shown (nothing of its own earlier run), a cycle of agents being refused, roles now and
templates later, what a prune does to a delegation's row, **a delegated task setting off its
agent's triggers**, a waiting parent having no deadline, a failed parent not cancelling its
children, a refusal being an audit record, how verification should be built, `vanthor run`
not being able to delegate, and **trying slice 1 with a real model before slice 2**.
From slice 2 (decisions 19 to 28, the last two from its review): 3 children per run, **the
wait deadline being opt-in per agent**, **whether a parent that failed should cancel its
queued children too** (built only for one that completed past a deadline, and only for what
it stopped waiting for), `agents cancel` cascading only with `--tree`, **a
delegated run counted against two budgets** (this lifts slice 1's refusal of a specialist
with a budget), **exit 0 for a task that waits for a disabled agent** (was 1), a cost limit
per tree instead of budget shares, and **a real model before slice 3**.
From slice 3 (decisions 29 to 43): a check being a task of the tree, the three verdict
words, **how strictly a verdict is read**, **a check having no tools at all** (narrower than
planned), who may not check, a check counting in the tree's 8 tasks, the work's deadline
covering its check, **verification failing open** (an answer whose check could not be made
is used without a verdict: the decision I am least sure of), a check setting off no trigger,
a withdrawn verifier failing queued checks, **checking the first task's own answer next**,
the checker's reason being shown to the parent, a different model being a note, and **a
real model before slice 4** (decisions 16 and 26 are still open, and this slice depends on
the answer more than any other).
From slice 4 (decisions 44 to 58): **who proposes knowledge (the harness, from a stored
flag: no tool and no model)**, a proposal being a row and never a task, the whole answer or
nothing up to 16,000 characters, 50 waiting, **a text being proposed once whatever was
decided**, a decision emptying the stored text, **one accept per command and `--yes` only
with `--sha256`**, the title never being the model's, a keyed digest in the audit log, a
verdict holding no proposal back, **what "disagree" means (the same request text, different
answer text)**, a conflict being a view with nothing stored, conflicting answers shown next
to each other, a version 13 database read as it is, and **a real model before v0.6 is
called done** (16, 26 and 42 are still open). From its review (decisions 59 to 63, and 50
and 54 amended): **a proposal holding only what a terminal draws**, the store changing no
character of a proposed text, an answer nobody waits for not being proposed, the gutter, and
an accepted proposal whose document was removed.

**Agent:** Claude Code. The plan and slice 1 are on `feat/v06-plan` (PR #70), with the fixes
of its review (ADR-0021, section 14: an unbounded loop of a trigger and a delegation list,
a held task holding its agent's queue, authority revoked after a delegation, an unreadable
delegation row, and two flaky tests). Two more decisions for the founder came out of it
(17 and 18). Slice 2 is on `feat/v06-parallel` and merged into `milestone/v0.6` with its
review fixes (section 16). Slice 3 is on `feat/v06-verify`, merged with its review fixes
(section 17.11). Slice 4 is on `feat/v06-context`, with the fixes of its review (section
18.10).

## v0.7 Forge: plan

Planned in [ADR-0022](docs/decisions/0022-v07-plan-forge.md). **Slices 1 to 6 are built: the
requirement gate, the change set and the file tools, the dry run (planner, plan gate,
coder), the review, the push as a draft pull request (`vanthor forge push`, for the
repository marked as the sandbox only), and reading CI results with fix rounds
(`vanthor forge sync`, `vanthor forge fix`). Slices 5 and 6 are tried against a fake
GitHub only.** Everything slice 3 added is off unless `VANTHOR_FORGE_RUNS`
is set, and it is not by default: there an approval is stored and nothing runs from it. The release gate needs slice 7, a first real push and sync, and the founder's decisions. A person
approves a requirement, VANTHOR agents plan, write code and have it reviewed, a person
pushes it as a draft pull request, CI tests it, and a person reviews and merges. Agents
never merge: VANTHOR has no code that can.

| Slice | Contents | Status |
|---|---|---|
| 1. Assignments and the requirement gate | Registered repositories, assignments, their states, `vanthor forge repo` and `forge assign`, audit records. Migration 15. The commit a checkout is at is read from `.git` without git | ✅ built on `feat/v07-assign` (ADR-0022, section 15). Not merged, not reviewed |
| 2. The change set and the file tools | Path confinement, three read tools and one write tool limited to an approved checkout and to paths a person listed, a change set with hashes (migration 16), a diff built by the harness, `forge changes`, `forge show`, `forge export` | ✅ built on `feat/v07-changeset` (ADR-0022, section 16), **dark**: nothing calls the tools and no agent can be given one. Not merged, not reviewed. **Waiting on decision 7** (a model gets file tools at all), which rewrites one sentence of AGENTS.md §5 |
| 3. The dry run | Planner, coder and the plan gate through the worker, with the mock provider, on a fixture repository | ✅ built on `feat/v07-dryrun` (ADR-0022, section 17), **switched off by default** (`VANTHOR_FORGE_RUNS`): founder decision 7 is open, and decision 48 asks whether the switch itself may exist before it. Decision 5 is open too, so a stage runs only with the mock provider or a local Ollama model (decision 64). *(Decision 5 was decided on 2026-12-01: a hosted provider for the sandbox repository only, ADR-0022 section 19.)* Migration 17. Reviewed, findings fixed (17.11). Not merged |
| 4. Review as verification | The reviewer is a v0.6 verifier that is shown the requirement and the diff, built by the harness. The verdict is stored with the assignment and printed by `forge show`. The assignment's cost limit is enforced in every stage | ✅ built on `feat/v07-review` (ADR-0022, section 18), **behind the same switch** (`VANTHOR_FORGE_RUNS`, off by default), the same policy rule and the same local-provider rule as slice 3. Migration 18. Not merged, not reviewed |
| 5. Branch and draft pull request | A commit on `vanthor/<assignment>` and a draft pull request through GitHub's API, with a pinned list of calls and no merge | ✅ built on `feat/v07-push` (ADR-0022, section 20): `vanthor forge repo github` and `vanthor forge push`, migration 19. Decisions 2 and 3 were decided on 2026-12-01. **Only the repository marked as the sandbox is pushed from** (decision 101; decision 4 is open). Tested against a fake GitHub only: the first real push is still to come |
| 6. Tested: CI results and fix rounds | Reads the CI result of the pushed commit, at most 3 fix rounds | ✅ built on `feat/v07-ci` (ADR-0022, section 21): `vanthor forge sync` (reads only, through GitHub's Actions API, **no new token permission**), `vanthor forge fix` (gate 3b) and a fix round's `forge push` (one more commit on the same branch, never forced), migration 20. VANTHOR runs no test (decision 1). Tested against a fake GitHub only. Not merged, not reviewed |
| 7. The real-model trial | The open v0.6 questions and one real assignment | ⛔ blocked: decisions 5 and 6 |

**Decided by the founder:** **1. how tests are run**: on GitHub CI only (2026-11-26).
VANTHOR runs no tests locally and reads CI's result, so the no-subprocess rule gets no
second exception.

**2. GitHub as an external system with a token** and **3. which repository first**
(2026-12-01): yes, on the new private repository `vanthor-forge-sandbox`, with a
fine-grained token for that one repository.

**Waiting on the founder** (ADR-0022, "Decisions for the founder"). From slice 6:
**125** (reading a failed job's log needs a second host, GitHub's log storage, contacted
without the token and only with `forge sync --logs`: acceptable, or names only?), and to
confirm **124** (CI is read through the Actions API, so checks from other services are
not seen) and **126** (the one PATCH that moves VANTHOR's own branch forward, never
forced). From slice 5:
**101** (only the sandbox is pushed from until decision 4 is answered: to confirm) and
**114** (whether the account's plan has draft pull requests on a private repository: to
check). Still blocking, marked "FOUNDER DECISION REQUIRED": **4. whose identity, and a
rule on `main`**, before Forge points at this repository or any other than the sandbox,
and **6. the real-model trial** (ADR-0021, decisions 16, 26, 42 and 58, still open: Forge
can't be shown with the mock provider). **5. source code sent to a model provider** was
decided on 2026-12-01 (the sandbox repository only). Not blocking (7 to
22): a model getting file tools at all, every push typed by a person, the plan gate, the
protected paths, the bounds, a reviewer without tools, a `rejected` verdict blocking
nothing, no delete tool, the CI log shown to the coder, a dedicated checkout, the `forge/`
package, the harness writing the pull request's text, the pull request staying a draft,
one assignment per checkout, Actions minutes, and cleaning up branches.

Slice 1 added decisions 23 to 32, none blocking: an approval stops at `approved` and
queues nothing, where the `.git` reader lives, no GitHub name or token variable in a
registration yet, two tables in migration 15, how a requirement's text is normalized and
what is refused, a repository is removed and registered again instead of updated, three
different agents, one assignment per checkout across workspaces, no `CHECK` on a status,
and `--yes --sha256` binding the text and not the commit.

Slice 4 added decisions 71 to 84 and **settled 61**: the assignment's cost limit is
enforced, and an assignment that reaches it fails in whatever stage. One is marked for
the founder to confirm, **77**, with three choices inside it: the limit also fails an
assignment whose *review* did not fit (the one exception to "a review holds nothing
back"), it can be passed by one model call, and it needs a price for every model. The
others: the state `reviewing`, the review as a third stage with its own table instead of
a delegation row, who may review, what the reviewer is shown and the bound of 24,000
characters with "a file whole or not at all", failing open, a refused review not failing
the assignment, migration 18 and a version 17 database read as it is, no second look at
the commit before a review, a reviewer switched off while its task waits, and a check
that sets off no trigger.

Slice 3 added decisions 48 to 62 and settled 23, 32, 34, 43, 44, 45 and 47 the way each
recommended. Two are marked for the founder: **48, the switch `VANTHOR_FORGE_RUNS`** (a
default-off setting is how slice 3 exists while decision 7 is open), and **61, the
assignment's cost limit is stored and not yet enforced** (to be built before any real
model is used). The others: the store moves an assignment after its task ended and not
the queue's `finish`, one coder task and no lead, a stage's run has only the file tools,
a plan of at most 8,000 characters that is never repaired, no `plan reject`, `failed` is
final, an assignment approved with the switch off is never started, no `--base-commit`,
no second check of agent revisions, what "against commit BASE" does and does not mean,
`export --sha256` required, the reserved tool names, a version 16 database read as it is,
and switching the runs off fails a running stage.

An independent review of slice 3 found no High issue. Its two Medium and seven Low
findings are fixed (ADR-0022, section 17.11), with decisions 63 to 70: the file tools need
a policy rule a person stored (the allowlist alone allowed them before), **64, for the
founder: a stage runs only with the mock provider or Ollama on this machine while decision
5 is open**, a write is bound to one run by the task's lease, a refused run fails its
assignment and is not retried, the reading tools stop with the assignment, the planner's
run checks the commit too, a coder that wrote nothing fails, and what was stored stays
usable when the switch is off again.

An independent review of slice 1 found no High issue. Its eight findings are fixed
(ADR-0022, section 15.10), with decisions 33 to 35: four more protected paths (a question
for the founder, built as recommended), an approval bound to each agent's revision, and
the command breaking a requirement's lines at 72 columns. Section 15.10 also states four
rules the file tools of slice 2 must enforce.

Slice 2 added decisions 36 to 47, none blocking: a built-in list of paths that are never
read, 400 writes per assignment and how the 1 MB is counted, no hard-linked files, missing
directories are created, a path in ASCII letters, digits, `.`, `_` and `-` only, written
text with Unix line endings and nothing a terminal does not draw, the change set keeping
the text before and not after, writes in the state `approved` until slice 3 adds
`working`, the three commands and where `export` may write, a version 15 database read as
it is, `repo_write` asking for approval with refusals in the audit log, and a question for
slice 3 (reserve the four tool names against plugins). **Decision 7 is the one to answer
when slice 2 is merged.**

An independent review of slice 2 found no High issue. Its one Medium and six Low findings
are fixed (ADR-0022, section 16.11): a denied name now closes everything below it, for
the unreadable and the protected list. It also sets a rule for slice 3: read the
checkout's commit again before the first write.

**Agent:** Claude Code. The plan is on `feat/v07-plan`, slice 1 on `feat/v07-assign`,
slice 2 on `feat/v07-changeset`.

## v0.8 Enterprise and Mission Control: plan

Planned in [ADR-0024](docs/decisions/0024-v08-plan-enterprise-and-mission-control.md) on
2026-12-08, and amended the same day after the founder asked for an always-on
conversational assistant with a "persistent brain". **Nothing is built.** The milestone
is now two things that share a provider slice and a first real run:

- **The gate** ("a simulated end-to-end enterprise workflow involving task assignment,
  execution, verification and reporting"), read for one founder and one always-on mini
  PC that calls hosted open-weight models: a second workspace plays the company, and no
  employer system is touched. Slices 5 to 9.
- **The assistant**: `vanthor chat`, a streamed conversation at a terminal over a stored
  session with bounded memory, on a fast chat route, that can hand work to an agent on
  Ergo and report back. Slices 3 and 4. **It is not part of the release gate.**

**The rule for this milestone** (ADR-0024, section 3): a slice is *built* when its tests
pass with the mock provider and fake servers, and *shown* when its real-model step was
run and written down in `docs/trials/`. v0.3 to v0.7 are built and not shown: the
founder's answer to ADR-0022's decision 6 on 2026-12-08 was "not yet". The release gate
is not claimed on "built".

| Slice | Contents | Status |
|---|---|---|
| 1. The OpenAI-compatible adapter, with streaming | `gateway/openai_compat.py` on the standard library: chat completions, tool calls, usage and cost, named endpoints, keys by variable name, one deadline per request, and `stream()` over server-sent events into the events and the one accumulator of ADR-0013 (a tool call is invisible until the stream has ended). Hosted for decision 5 unless its address is this machine | 🟡 built on `feat/v08-openai`, on top of slice 3 (ADR-0024, section 17, decisions 32 to 45), not yet merged. Every endpoint counts as hosted until decision 6 is confirmed. No real host was called: that is slice 2. Built before PR #98 (decision 14): whichever merges second rebases |
| 2. The first real run | A budget-capped trial on hosted open-weight models: the adapter whole and streamed, the time to the first token, the open v0.6 questions (ADR-0021 decisions 16, 26, 42, 58), one Forge assignment and the first real push on the sandbox (ADR-0022 decision 6) | ⛔ blocked: decisions 1 and 2 |
| 3. Routes by purpose | Named chains in the routes file (`route_chat`, `route_work`), each with a fallback, a bound on the wait for a stream's first event, the route in the usage ledger (`vanthor usage --by route`). By purpose, never by difficulty: the router still judges no request | ✅ built (mock provider and fake servers), not shown: its real-model step is slice 2. ADR-0024 section 16, decisions 18 to 25. Migration 21 is this slice's, so the assistant's is 22 |
| 4. The assistant | `vanthor chat`: one long-lived session, streamed. Memory in three kinds (facts a person approved, summaries of old turns, old turns found again by retrieval), bounded, marked as data, read by the assistant only. `hand_off` to an allowed agent and `remember`, each after a yes at the terminal. `vanthor memory` to see, correct and delete. The local-only mark for a workspace. Migration 21 | ⛔ blocked: decisions 13 and 17 to build, decision 15 and slice 2 to show |
| 5. The always-on box | `agents run-due` from an operating-system timer a person installs, a backup command, a refusal of unattended hosted runs without a budget, the worker's last-seen mark | ⛔ blocked: decisions 3 and 4 |
| 6. The operator view | `vanthor status` and `vanthor inbox`: read-only, in a terminal, nothing listens | ✅ built on `feat/v08-status` (ADR-0024, section 18, decisions 53 to 62): no migration, an older database is read as it is. The worker's last-seen mark and the backup's age wait for slice 5, approval requests for slice 7, and the screen says so. Not merged, not reviewed |
| 7. The approval inbox | A run suspended at a tool call that needs a person, and resumed from a checkpoint (deferred from v0.5, ADR-0020 section 12.6). Opt-in per agent. The next migration | ⛔ blocked: decision 5, and part B of slice 2 first |
| 8. Workspaces as tenants | Roles by operating-system account (for honest use, not a security boundary), audit export and verification, a report the harness writes | ✅ built on `feat/v08-tenants` (ADR-0024, section 9.5, decisions 107 to 122): `vanthor members`, the four-eyes rule (off by default), `audit export`, `audit verify FILE` with no database, `audit retention` (reported, never enforced), `vanthor report`. Migration 24. A workspace without a members list behaves as before, and nothing is deleted |
| 9. The simulated enterprise workflow | The release gate, on the box, with a real hosted model, on the sandbox repository | ⬜ needs slices 1, 2 and 5 to 8 |
| 10. Bedrock streaming (optional) | ConverseStream with AWS's binary event-stream framing, for ADR-0023's adapter. Nothing in v0.8 needs it: Ergo does unattended work, where a whole answer is right | ⚪ a follow-up after PR #98, by that adapter's owner |

**Is this enough for a "persistent brain"?** (ADR-0024, section 15.) For a text assistant
on the 32 GB box with hosted models: yes, and nothing stronger should be bought before a
few weeks of use. Its limits are not hardware: the wait for the first word is the hosted
model's and the network's, memory is retrieval and summaries inside a bounded request
and will sometimes miss, it does not speak first, and there is no voice before v0.9.
"Stronger" means, in order, a better hosted chat model, a larger request, better
retrieval, and only for conversations that must not leave the house a machine built for
local models.

**Waiting on the founder** (ADR-0024, "Decisions for the founder"). **Decided on 2026-12-09:
1** (one OpenAI-compatible host, not chosen yet, plus Bedrock) **and 2** (the first real
run, capped at USD 1 per run, 5 per day, 10 in total). Blocking: **3. how the box runs the worker, and on what operating system**
(slice 5), **4. an unattended hosted run needs a price, a budget and a per-run limit**
(slice 5), **5. the runtime may suspend a run** (slice 7), **13. the assistant's
conversation remembers** (slice 4; it replaces "agent memory stays deferred", which
still holds for background agents), **15. which model the assistant talks with, and that
the conversation is sent to its host** (using slice 4), **17. what the assistant may do
and what it must ask** (slice 4). Not blocking, built the recommended way: 6 (an
OpenAI-compatible endpoint at a loopback address is local for decision 5, as Ollama is:
until confirmed, every such endpoint counts as hosted), 7 (no web UI and no listener in
v0.8, although FOUNDATION lists a web dashboard), 8 (what a role is), 9 (audit records
are exported, never deleted), 10 (a local-only workspace, built with the assistant), 11
(no Asana, Teams or transcript integration), 12 (a local server that forwards to a
hosted model can't be seen), 14 (slice 1 waits for PR #98), 16 (the assistant deletes
nothing by time, and what is sent per turn is bounded).

**Not in v0.8, by name:** a web dashboard or any listener, Asana, Microsoft Teams,
meeting transcripts, anything of an employer, notifications to a phone, memory for
background agents, voice, an assistant that speaks first, routing by difficulty, and
deleting audit records.

**Agent:** Claude Code. The plan is on `plan/v08`.
