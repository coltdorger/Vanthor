# ADR-0020: v0.5 plan: persistent autonomous agents

- **Date:** 2026-11-26
- **Status:** Proposed. Slice 1 is implemented on `feat/v05-agents`. Merging that branch is the
  founder's confirmation of slice 1. Nothing under "Decisions for the founder" is decided: each
  is built the recommended way where slice 1 needed an answer, and is easy to change.
- **Deciders:** claude (plan and slice 1), founder (everything under "Decisions for the founder")

## Context

v0.5 is "Persistent autonomous agents". FOUNDATION.md lists nine objectives: agent registry,
agent configuration, persistent agent identities, task queues, background execution, internal
event system, task scheduler, execution recovery and agent performance tracking. The release
gate is one sentence: "Run an authorized background agent capable of completing bounded tasks
without an active interactive session."

Read word by word, the gate asks for five things:

| Word | What it has to mean |
|---|---|
| **authorized** | A person decided that this agent exists and what it may do, and there is a record of it |
| **background** | Work happens when no person is at a terminal |
| **agent** | Something with an identity that outlives a process: work is addressed *to* it, and its history is *its* history |
| **bounded** | Every run has limits it cannot raise, and so does the amount of retrying |
| **without an active interactive session** | Nothing may depend on a question being answered |

What exists already (v0.1 to v0.4), and is built on instead of rebuilt:

- One SQLite file with a migration runner (`PRAGMA user_version`), the scope (user, workspace)
  in every primary key, one connection per operation and `BEGIN IMMEDIATE` for every write
  (ADR-0016). `memory/sqlite.py` is the only module that imports `sqlite3`.
- The v0.4 controls: a per-workspace policy and default deny, human approval, an append-only
  hash-chained audit log, spending budgets by reservation, a stop file and clean cancellation
  (ADR-0018), and plugins in a host process (ADR-0019).
- A runtime that already takes an `agent_id`, a set of `tools` and `limits` per run, and an
  event bus every run publishes to.

What does not exist: anything that outlives one `vanthor run`. There is no stored agent, no
queue, nothing that runs without a person starting that exact run, and no record of work beyond
the usage ledger.

Constraints that shape every choice below:

- **Pydantic stays the only runtime dependency.** No task-queue library, no scheduler library.
- **No daemon and no listener.** VANTHOR opens no network listener and deploys no service
  (the founder's standing rule). There is still no HTTP API.
- **No `subprocess` in `src/`** outside the plugin host. A worker cannot start child workers.
- **Default deny, and no self-escalation.** A model, a tool result or a retrieved document must
  never be able to create an agent, queue a task or change what an agent may do.
- **Background work must not get around v0.4.** With nobody present, an approval fails closed
  unless the operator approved beforehand. Every run has limits. The audit log, the stop file
  and the budgets all apply.
- **CI runs the whole suite on Windows.** No POSIX-only API, no test that depends on a short
  sleep.

## Decision

### 1. The honest starting point: what a "background agent" is without a daemon

The usual picture of a background agent is a process that stays up, waits for work and does it.
VANTHOR is not allowed to be that, and for a personal machine it should not want to be: a
process that stays up has to be started at boot, watched, restarted and upgraded, and it holds
an API key in memory the whole time.

So the persistent part is **data**, and the running part is **a command that exits**:

```text
a person, at the CLI                             stored, per (user, workspace)
  vanthor agents create reporter --tool ...  ─► agents       + audit record      one transaction
  vanthor agents enqueue reporter "..."      ─► agent_tasks  + audit record      one transaction

later, nobody there                              cron, Task Scheduler, or a person
  vanthor agents run-due                     ◄── starts it. It runs in the foreground and exits
    stop file there?              ─► claim nothing, exit 1
    take back tasks whose lease ran out
    next due task of an enabled agent
    build the run exactly as `vanthor run` does (policy, plugins, budget, audit: always on)
    claim it under the write lock  ─► lease + token + audit record
    AgentRuntime.run(...)  with the agent's stored tools and limits, and an approver that never asks
    report the end, naming the token ─► task, run history, audit record
    next task ... until nothing is due or --max-tasks, then exit
```

The agent is the row. The queue is rows. "Background" means *some later process*, and the
operating system's own scheduler is the thing that stays up. That costs something: nothing
happens between two starts, so the finest schedule is whatever cron is given (a minute). It buys
a lot: no service to install, nothing holding credentials while idle, every start picks up the
current policy, and the same command is what a person runs by hand to see what would happen.

Three alternatives were weighed. A long-lived foreground loop (`agents work --poll 30`) is the
same code with a `while` around it and is planned for slice 2: it is useful, but it is not
needed for the gate and it must not be the only way. A real daemon needs a founder decision and
is listed below. Threads inside `vanthor run` are not background at all: they end with the
session.

### 2. The slices

| Slice | Contents | Status |
|---|---|---|
| **1. Release-gate core** | Agent registry and stored configuration, persistent identities, a durable task queue with leases and fencing tokens, `agents run-due`, recovery of expired leases, per-agent run history and metrics, the gate test in separate processes | Implemented with this ADR |
| **2. Scheduling** | Recurring schedules stored per agent (an interval, a daily time) that `run-due` turns into tasks, once per firing (a uniqueness key, so two workers can't both create it). What a missed firing does. `agents work --poll` as a foreground loop. Backoff between attempts. One running task per agent, if wanted. Task deduplication keys for `enqueue` | Not started. Decisions 1, 8 and 9 |
| **3. Events** | A durable record of each background run's events (`agents log TASK`), so that what happened can be read without having passed `--events-file`. Operator-defined triggers: "when a task of agent A completes, queue this for agent B", stored and audited like an agent | Not started. Touches v0.6, see decision 10 |
| **4. Per-agent control and memory** | Budgets per agent, policy rules per agent (deferred from ADR-0018), an agent's own stored conversation or notes across tasks, an approval inbox (a call that needs a person waits instead of being declined), retention and pruning of tasks and runs, metrics over time | Not started. Decisions 3, 5, 6 and 11 |

Slice 1 was cut to be the smallest thing that passes the gate end to end, and nothing in it has
to be redone by a later slice. Two things that look optional are in it on purpose: **leases**,
because a queue without them either loses work or repeats it and that can't be added later
without changing what a task means, and **run history**, because "persistent identity" is an
empty phrase if an agent's past is not stored.

The nine objectives, mapped:

| Objective | Where |
|---|---|
| Agent registry | Slice 1: `agents` table, `vanthor agents create | list | show | update | enable | disable` |
| Agent configuration | Slice 1: `AgentConfig`, one validated JSON document per agent |
| Persistent agent identities | Slice 1: an ID that is never reused, in every task, run, event and audit record. Slice 4 adds memory |
| Task queues | Slice 1: `agent_tasks`, first in first out, per workspace |
| Background execution | Slice 1: `agents run-due`. Slice 2: the polling loop |
| Execution recovery | Slice 1: leases, heartbeats, `recover_expired`, `agents retry` |
| Agent performance tracking | Slice 1: `agent_runs`, `agents history`, `agents metrics`. Slice 4: trends |
| Task scheduler | Slice 1: `--not-before` on one task. Slice 2: recurring schedules |
| Internal event system | The existing event bus carries the agent's ID on every event. Slice 3: stored events and triggers |

### 3. Where the code lives

```text
memory/agents.py         what a registry and a queue do: AgentConfig, TaskRecord, Claim,
                         TaskOutcome, RunRecord, AgentMetrics, and the two protocols. No SQL
memory/sqlite_agents.py  the SQLite adapter (migration 7 is in memory/sqlite.py)
memory/audit.py          eight new event types: agent.* and task.*
cli/agents.py            the commands a person uses, and the views
cli/worker.py            run-due: the loop, the lease keeper, the approver that never asks
cli/main.py              builds a background run from the same functions as `vanthor run`
```

**No `agents/` package yet.** FOUNDATION §13 sketches `agents/`, `events/` and `scheduler/`
packages, and AGENTS.md says to create a package when its first real code lands. Slice 1's code
is storage (which must be in `memory/`, the only place SQL may be) and commands (which must be in
`cli/`, the only place that asks a person, opens plugins or looks at the stop file). What is left
over for an `agents/` package today is nothing. The worker loop is in `cli/` for a specific
reason: it needs the policy, the plugin loader, the budget and the stop file, and those are
wired in `cli/` and deliberately nowhere else (`tests/security/` holds each of those rules). A
package will be wanted when orchestration (v0.6) needs to queue work from below the CLI, and it
then needs a rule in the layering test. Decision 12.

**The runtime did not change.** `AgentRuntime` already took everything a background run needs.
That is the best evidence that the v0.1 loop contract was the right one.

### 4. An agent

An agent is a row keyed by (user, workspace, ID) holding a status and one JSON document:

| Field | Meaning |
|---|---|
| `tools` | The tools a run is shown. **Empty by default.** It only narrows: the workspace policy still decides every call |
| `preapproved` | Tools approved beforehand, every call. Must be a subset of `tools` |
| `provider`, `model` | Who answers. Unset means the worker's environment decides |
| `instructions` | Text added *after* the harness's own system prompt, never instead of it |
| `max_iterations`, `max_tool_calls`, `timeout_seconds`, `max_total_tokens`, `max_cost` | The limits of each run. Copied from the settings when the agent is created, then stored |
| `max_attempts` | How many attempts a task gets. **1 by default** |

Why each of these is the way it is:

- **An ID is never reused, and there is no delete.** Every task, run and audit record names the
  agent. If `reporter` could be removed and created again with other tools, its history would
  describe two different things under one name. `disable` is the off switch.
- **Limits are stored, not read from the environment.** `VANTHOR_MAX_ITERATIONS` in a person's
  shell and in a cron job are two different environments. A task must run under the same bounds
  wherever it is started, so the bounds belong to the agent.
- **No tool unless named.** Least privilege is the cheap default when the alternative is "every
  tool the workspace has, for work nobody watches".
- **The document is validated when it is read.** A stored agent that does not validate is a
  storage error, never a fallback to defaults: the default might allow what the stored one did
  not. This is the same rule as the stored policy.
- **Creating, changing and enabling are confirmed** (typed, or `--yes` without a terminal), and
  written to the audit log in the same transaction, with the tools, the pre-approvals and the
  SHA-256 of the whole document. Disabling is not asked about: it only takes away.

### 5. A task, a claim and a lease

A task is an objective addressed to an agent. Its states:

```text
            enqueue                  claim                     finish(completed)
   ─────────────────► queued ──────────────────► running ───────────────────────► completed
                        ▲ ▲                        │  │
       retry (a person) │ │  attempts left,        │  │ no attempts left
   failed / cancelled ──┘ └── or handed back ◄─────┘  └────────────────────────► failed
                        │
                        └── cancel (a person) ─► cancelled
```

**Why a claim and not a query.** "Find a queued task, then run it" is a race: two workers that
start together both find the same one. A worker therefore *claims*, in one `BEGIN IMMEDIATE`
transaction that reads the task, checks it is still queued and due, and writes `running`. SQLite
serves two such transactions one after the other, and the second one finds it taken. This is the
same idea as the budget reservation in ADR-0018, and for the same reason: a check followed by an
action is only safe when both are inside one lock.

**Why a lease.** A claim that lasts forever turns a crashed worker into a task that is stuck
forever. So a claim carries an end time, and a worker that is alive keeps moving it (a
*heartbeat*). A worker that died stops, the lease runs out, and the next worker takes the task
back. The length is a tradeoff: a short lease notices a crash quickly and gives a slow machine
less room. The default is 120 seconds with a beat every 40.

**Why a token.** Leases have a well-known hole. Worker A is not dead, only slow (the laptop
slept). Its lease runs out, worker B takes the task, and then A wakes up and reports its
result, overwriting B's. The fix is a *fencing token*: a random value written with the claim,
which every later write must name. A holds the old token. Its heartbeat is refused, which
interrupts its run at once, and its report is refused, so it changes nothing. The token is
compared inside the transaction that writes, in constant time, and is in no record, no log and
no output.

**Why the heartbeat is a thread, and why it has an end.** The beat runs on a thread of its own,
not on the run's event loop: a tool that blocks the loop must not make a living worker look
dead. The opposite failure is a worker that hangs forever while its thread keeps beating. So the
store never extends a claim past the agent's time limit plus 60 seconds. A run cannot last
longer than its limit, so a claim still alive after that belongs to a stuck worker, and it is
taken back.

**Peek, prepare, then claim.** The worker first looks at the next due task without changing it,
then builds the run (provider, policy, plugins, budget, audit), and only then claims. If the run
can't be built (a plugin changed since it was approved, the budget has no price for the model)
nothing was claimed: the task is untouched, the worker stops and exits 1 with the reason. The
claim names the agent revision the run was prepared for and is refused if the agent changed in
between, so a pre-approval withdrawn a moment ago is not used.

### 6. Recovery: never twice by accident, never silently lost

No queue can run a task *exactly* once across a crash. A worker that dies cannot say how far it
got: maybe before the first model call, maybe after a tool sent the email. So there are two
honest policies, and the choice belongs to whoever knows what the task does:

| | Run it again | Don't run it again |
|---|---|---|
| Risk | Something happens twice | Something does not happen |
| Right for | A task whose effects are safe to repeat (a calculation, a summary, an idempotent write) | A task with effects that must not repeat |

Each task says which, with `max_attempts`. **The default is 1**: a task whose attempt did not
complete is marked `failed` with the reason, and stays there until a person runs
`vanthor agents retry`. Nothing is run a second time unless a person said, for that agent or
that task, that it may be. That is "never twice by accident". And a task never leaves the table
or goes quiet: after a crash it is `failed` with `lease_expired` and its run is `abandoned` in
the history, which is "never silently lost".

One rule softens this where it is safe to: **an attempt that did nothing is handed back.** A run
that ended before its first model call (the budget admitted nothing, the stop file appeared)
executed no tool and cost nothing, because tools only run in answer to a model. It does not use
up an attempt. The task returns to the queue and waits (`--retry-delay`, 5 minutes by default)
so that a worker does not spin on it. Without this rule a day's budget running out would fail
every queued task, and a person would have to retry each by hand the next morning.

What is still possible, and should be known: worker A sleeps past its lease, B takes the task
back, and A wakes and runs for up to one heartbeat interval before its next beat is refused.
With `max_attempts` of 1 the task is not given to B at all, so nothing runs twice. With more,
there is a window of up to 40 seconds in which two workers could both be inside tool calls of
the same task. The record stays correct either way (the token), but a tool's side effect is
outside the database. Closing that window needs the token to reach the tool itself, which is a
later decision.

### 7. Background runs and the v0.4 controls

A background run is built by the same functions as `vanthor run` (`cli/main.py` calls the same
`_open_security`, `_open_spending` and `_open_knowledge`). There is no second copy of the wiring
that could drift into a looser one. Two things differ, both towards caution.

| Control | In a background run |
|---|---|
| Workspace policy | Unchanged. Loaded fresh for every task. An agent's tool list narrows it and cannot widen it |
| Approval | **Nobody is asked, ever.** `BackgroundApprover` approves a tool named in the agent's `preapproved` (recorded as `preapproved`) and declines everything else (recorded as `non_interactive`). It does this even when `run-due` is started from a terminal: a task must not behave differently under cron |
| Audit log | **Always on**, whether or not the workspace has a stored policy. Nobody watched, so the log is the only witness. A call that can't be recorded does not run, as before |
| Budgets | Unchanged: the run reserves before its first call and settles after |
| Run limits | The agent's stored limits. There is no way to run a task without them |
| Stop file | Checked before every claim (nothing is claimed while it exists) and by the run before every step |
| Cancellation | Ctrl-C and SIGTERM end the run cleanly and the attempt is reported. A hard kill is what the lease is for |
| Plugins | Checked against their approval and started per task, ended with the task |
| Sessions | Not stored. A task's answer is stored with the task |

`run-due` has no `--approve` and no `--yes`. An approval for unattended work is stored with the
agent, by a person, with an audit record. It is not a flag on the thing cron starts, where it
would apply to every agent and leave no trace.

The audit trail of one task: `task.enqueued` (a person), `task.claimed` (which worker, which
run, the hash of the agent configuration it ran under), the run's own `policy.*` and
`approval.*` records, then `task.finished`. Recovery writes `task.lease_expired`. Each is in the
same transaction as the change it describes, so a task cannot be claimed or finished without
its record. No record holds an objective or an answer: the log can't be deleted, and a task's
text is its owner's to delete one day.

### 8. History and metrics

`agent_runs` has one row per claim: when, by which worker, how it ended, whether it counted as
an attempt, and what it used (iterations, tool calls, model calls, tokens, cost). `agents
metrics` adds them up per agent in Python, not SQL, for the reason the usage ledger does: costs
are decimals stored as text, and two currencies are never added. A run whose cost is unknown is
counted as unknown, not as zero. Abandoned runs are counted but not timed: they have no end of
their own, only the moment someone noticed.

## Alternatives considered

| Option | Why not |
|---|---|
| A daemon or OS service | Opens the questions of installing, supervising and upgrading it, and holds credentials while idle. The founder's rule is no listener and no service. Decision 1 |
| A task-queue library (Celery, RQ, Huey, APScheduler) | A runtime dependency, most need a broker, and none of them knows about our policy, audit and budgets, so the controls would have to be bolted onto someone else's worker |
| A file per task in a spool directory | No transaction with the audit record, no scope keys, and file locking differs between Windows and POSIX |
| `SELECT ... FOR UPDATE SKIP LOCKED` | PostgreSQL's way to do this. SQLite has one writer, so `BEGIN IMMEDIATE` plus a status check is the same guarantee |
| An OS file lock held for the run's length, instead of a lease | A lock dies with the process, which is attractive. But it is per file, behaves differently on Windows, can't be seen by `agents task`, and has no answer to the slow worker |
| A lease with no heartbeat, as long as the run's time limit | Simpler (no thread). A crash would be noticed only after the whole limit, up to an hour |
| The heartbeat as a task on the run's event loop | One blocking tool call and a living worker loses its task |
| Retrying automatically by default | Repeats side effects nobody agreed to repeat. Opt in per agent or per task instead |
| Putting the claim, the run and the report in one long transaction | Holds the write lock for the whole run: no other workspace could write anything |
| A `--approve` flag on `run-due` | An approval that applies to every agent and is recorded nowhere |
| Pre-approving in the workspace policy instead of per agent | The policy already can (`policy allow`). The agent's list exists for a tool that should ask when a person is there and not ask for this one agent |
| Storing only a pointer to a session as the task's answer | Needs sessions to be saved for background runs, which is decision 6 |
| A new `agents/` package now | Would hold nothing: see section 3 |

## Decisions for the founder

Each has a recommendation. Where slice 1 needed an answer it is built the recommended way.

1. **How background work is started.** Options: (a) `run-due`, started by cron or Task
   Scheduler, which is slice 1; (b) also a foreground polling loop, `agents work --poll`;
   (c) a daemon or service VANTHOR installs. **Recommendation:** (a) now, (b) in slice 2, never
   (c) before v1.0. Cron is the part of this that someone else already made reliable.
2. **What happens to a task whose worker died.** Built: one attempt by default, so it is
   `failed` until a person retries, and `--max-attempts` opts in to automatic retries.
   **Recommendation:** keep 1 as the default. The first tools with real side effects (v0.7's
   GitHub tools) are exactly the ones that must not run twice.
3. **Approvals when nobody is there.** Built: a stored per-agent list of tools approved
   beforehand, and everything else declined. Options beyond that: never allow such tools in the
   background at all, or an *approval inbox* where the call waits and a person answers later
   with a command. **Recommendation:** keep the list now. Build the inbox in slice 4 or with
   Mission Control (v0.8): it needs a run that can be suspended and resumed, which the runtime
   can't do yet.
4. **Is a pre-approval too coarse?** It approves every call of a tool, whatever its arguments,
   like `run --approve`. **Recommendation:** accept that for v0.5 and say it loudly (the help
   text does). Per-argument rules are the same open item as in ADR-0018.
5. **Must a background run have a spending limit?** Today run limits (iterations, tool calls,
   time) are always there and a cost limit is optional. **Recommendation:** require either a
   workspace budget or an agent `max_cost` before a task may run on a *hosted* provider
   (Anthropic), and not for the mock or a local model. Not built: it changes what works today,
   so it is yours to say.
6. **Should an agent remember?** Built: every task starts with an empty conversation, and only
   its answer is kept. **Recommendation:** keep that for slice 1. An agent's own memory (a
   session it continues, or notes it can read) is slice 4, and it needs care: it is a channel
   from one task's untrusted output into the next task's context.
7. **Always-on audit for background runs.** Built. It means `agents create` creates the
   database, and a background run writes to it even in a workspace with no stored policy.
   **Recommendation:** keep it. It is also an argument for ADR-0018's decision 4 (audit every
   run).
8. **Missed schedule firings (slice 2).** If the machine was off for three days, does a daily
   task run three times, once, or not at all? **Recommendation:** once. Store the policy with
   the schedule so that it can be chosen per schedule later.
9. **One task at a time per agent?** Today two workers can run two tasks of one agent at once.
   **Recommendation:** leave it for slice 1 (the budget reservation already bounds the money)
   and make "one at a time" an agent setting in slice 2, before agents get memory.
10. **Who may queue a task.** Built: only a person, at the command line. An agent queuing work
    for another agent is delegation, which is v0.6 and needs its own rules (who authorized the
    child, whose budget pays). **Recommendation:** keep it to people until v0.6. Slice 3's
    triggers would be operator-defined rules, not a model's choice.
11. **Retention.** Tasks keep their objective and answer forever, and there is no delete.
    **Recommendation:** a `vanthor agents prune` in slice 4 that removes finished tasks older
    than a given age, with an audit record. The audit log keeps its own records regardless.
12. **An `agents/` package.** Not created (section 3). **Recommendation:** create it with the
    first code that needs to queue work from below the CLI, and add its line to the layering
    test then.
13. **Lease defaults.** Built: 120 seconds, a beat every third of it, and a hard end at the
    agent's time limit plus 60 seconds. **Recommendation:** keep them until real use says
    otherwise. `--lease-seconds` changes it per start.
14. **`run-due` exits 1 when any task it ran did not complete.** A task that was only *taken
    back* from a dead worker does not change the exit code. **Recommendation:** keep it. It
    makes cron's own failure mail useful without making a recovered crash look like a new one.

## Consequences

- A person can register an agent, queue work, walk away, and find the answers later. The
  release gate has an end-to-end test that does this in separate processes with no terminal.
- The database gains three tables (migration 7). An older database is upgraded in place the
  first time an `agents` command that writes opens it. Read-only commands create nothing.
- Background runs always write to the audit log, so the log grows with use: about three records
  per task plus one per policy decision.
- Every task rebuilds its run from scratch: policy, plugins and provider. That is slower than
  keeping them (a plugin host process starts per task) and it is why a task always meets the
  current policy. It can be optimized later without changing what a task means.
- A workspace's queue is strictly first in, first out. A problem that stops one task from being
  *prepared* stops the worker, so the tasks behind it wait until it is fixed. `--agent` runs
  another agent's tasks meanwhile. A task that fails while *running* does not block anything.
- Tasks whose attempt did nothing are retried every `--retry-delay` for as long as the cause
  lasts, each leaving a run row and two audit records. That is bounded and visible, and it is
  noise on a day the budget is used up.
- `cli/policy.py`'s `known_tools` lost its underscore: `agents create` uses it too.
- Nothing has been tried with a real model, with cron or with Task Scheduler. The gate test
  starts the worker as cron would (a new process, no terminal), but no schedule was installed.

## Security implications

- **Who can start background work.** Anyone who can run `vanthor` as this OS account and write
  the data directory. That is the same boundary as everything since v0.3: there is no
  authentication beyond the OS account, and the audit log's actor is recorded, not verified.
  Someone who can edit the SQLite file can insert a task or an agent directly, without a
  record. `audit verify` does not yet compare the stored agents with the log, as it does for
  the policy. That check is worth adding in slice 2 (the hash is already in every record).
- **A pre-approval is standing authority.** It approves every call of a tool by that agent,
  with any arguments a model produces, with nobody watching. It should be given to tools whose
  worst call is acceptable. The policy, the limits and the audit log still apply to each call.
- **A task's objective is untrusted in the usual way and trusted in a new one.** It is typed by
  a person, so it is the user's request. But it is stored, and it runs later: text pasted from
  somewhere else into `enqueue` is a prompt injection with a delay. The model still can only
  call the agent's tools under the workspace policy.
- **A task's answer is model output** stored in the database and printed by `agents task`
  through `terminal_safe`, like a run's answer.
- **The lease token is a capability, not a secret worth much.** Whoever has it can report a
  result for that one task until the lease ends. It never leaves the worker process and the
  database.
- **No new way to reach the controls.** Nothing below `cli/` imports the registry or the queue,
  so no tool, plugin or provider can create an agent, queue a task or approve a tool
  (`tests/security/test_agent_security.py`). The worker reads no input and has no flag that
  approves anything. The modules open no listener and start no process.
- **The stop file is still global and still a file.** It holds background work exactly as it
  holds interactive runs, and anyone who can delete in the data directory can let it go on.
