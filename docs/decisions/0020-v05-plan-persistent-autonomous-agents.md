# ADR-0020: v0.5 plan: persistent autonomous agents

- **Date:** 2026-11-26
- **Status:** Proposed. Slice 1 is merged into `milestone/v0.5` (PR #61). Slice 2 (scheduling,
  section 10) is implemented on `feat/v05-scheduling`, with the fixes of its review (section
  10.10). Slice 3 (events, section 11) is implemented on `feat/v05-events`. Nothing under
  "Decisions for the
  founder" is decided: each is built the recommended way where a slice needed an answer, and
  is easy to change.
- **Deciders:** claude (plan, slices 1 to 3), founder (everything under "Decisions for the
  founder")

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
| **2. Scheduling** | Recurring schedules stored per agent (an interval, a daily time) that `run-due` turns into tasks, once per firing (a uniqueness key, so two workers can't both create it). What a missed firing does. `agents work --poll` as a foreground loop. Backoff between attempts. One running task per agent, if wanted. Task deduplication keys for `enqueue` | Implemented: section 10. Decisions 1, 8, 9 and 15 to 22 |
| **3. Events** | A durable record of each background run's events (`agents log TASK`), so that what happened can be read without having passed `--events-file`. Operator-defined triggers: "when a task of agent A completes, queue this for agent B", stored and audited like an agent | Implemented: section 11. Decisions 10 and 24 to 33 |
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
| Background execution | Slice 1: `agents run-due`. Slice 2: the polling loop, `agents work` |
| Execution recovery | Slice 1: leases, heartbeats, `recover_expired`, `agents retry` |
| Agent performance tracking | Slice 1: `agent_runs`, `agents history`, `agents metrics`. Slice 4: trends |
| Task scheduler | Slice 1: `--not-before` on one task. Slice 2: recurring schedules, `agents schedule` |
| Internal event system | The existing event bus carries the agent's ID on every event. Slice 3: stored events (`agents log`) and triggers (`agents trigger`), section 11 |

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
| `preapproved_from` | Where each approved tool came from when it was approved: a plugin's name, or `(built-in)`. The approval holds only for a tool of that origin (section 9, L2) |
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
nothing was claimed: the task is untouched, the worker passes that agent over for the rest of
this start, goes on with the other agents, and exits 1 with the reason (section 9, M3). The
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

One rule softens this where it is safe to: **an attempt that did nothing, for a reason that
passes by itself, is handed back.** A run that ended before its first model call because the
workspace budget admitted nothing (`workspace_budget`), the stop file appeared (`stopped`) or
it was cancelled (`cancelled`: Ctrl-C, SIGTERM) executed no tool, because tools only run in
answer to a model. It does not use up an attempt. The task returns to the queue and waits
(`--retry-delay`, 5 minutes by default, doubled after every hand-back) so that a worker does
not spin on it. Without this rule a day's budget running out would fail every queued task, and
a person would have to retry each by hand the next morning. The rule has two bounds, both added
after the review (section 9, M2): any *other* early end is a counted attempt, and a task that
was handed back 8 times is `failed` as `handed_back_too_often`.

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

### 9. Review fixes

The independent review of this slice (commit `1599a97`) found one high, four medium and nine
low problems. This section says what each one was, what changed, and what the change costs.
Most of them have the same shape, and it is worth learning once: **the careful part of the
design ended one step too early.** The claim was atomic and the run was bounded, but the write
*after* the run was tried once. Handing a task back was safe, but nothing counted how often.
The first task was prepared carefully, and its failure stopped everyone else's.

**H1. A test looked for "425" in random hexadecimal.** The test that says "no objective and no
answer is in the audit log" searched the whole log for the answer, `425`. The log is full of
IDs and digests, and every so often one of them had those three digits in it. A
first patch left the digests out of the search. That was still wrong: task, execution and
worker IDs are random hex too.

*Fix:* the test no longer looks for something that can occur by chance. The objective and the
model's answer carry sentinels (`ZQX-objective-sentinel`, `ZQX-answer-sentinel`: no hex digit
run, no number), and the whole log is searched for them, with no field left out. The unit test
of the store had the same pattern and got the same fix. *Tradeoff:* the integration test now
replaces one method of the mock provider, the one that phrases the answer, so that the answer
can carry the sentinel. The answer still goes through the real runtime, worker and store.
*What to learn:* a test that asserts an absence must look for something that can only be there
if the bug is. "Flaky" is often the test telling you that it is checking the wrong thing.

**M1. A completed run was lost when the database was busy for a moment.** A run ended, the
worker called `finish`, and SQLite answered "database is locked" (another process was writing
for longer than the 5-second busy timeout). The worker stopped. The task stayed `running` until
its lease ran out, and was then recovered as `lease_expired`: a run that had *completed*,
recorded as abandoned, its answer gone. With more than one attempt it was run a second time.
That is exactly the "twice by accident" section 6 promises can't happen. A Ctrl-C between the
end of the run and the write did the same.

*Fix, in three parts:*

1. The write is tried again, after 0.5, 1, 2, 4 and 8 seconds (about 45 seconds with the busy
   timeouts), for as long as the claim is still the worker's.
2. The lease keeper used to stop when the run ended. It now beats until the outcome is
   recorded, so the claim does not run out underneath the retries.
3. The signal handler that turns Ctrl-C into a clean cancellation used to be removed when the
   run ended. It now stays until the outcome is written. A Ctrl-C in that window marks the
   worker as interrupted, the write is finished, and then the worker stops with exit code 130.
   Where the handler could not be installed, a `KeyboardInterrupt` in that window is caught
   once and the write is tried again. A second Ctrl-C still ends the process at once, as
   everywhere else: a person must always be able to get the terminal back.

If the write never succeeds, the task is reported as `unreported` (in the summary, in the JSON
with `"recorded": false`, and as an error with the database's message), the worker claims
nothing more, and exits 1.

*Tradeoffs:* a worker can now take about 45 seconds longer to exit when the database is locked
for good. And `unreported` is honest but not a repair: the task is still taken back as
`lease_expired` later, and the answer of that run is gone. Nothing short of a second place to
write (a spool file next to the database) would fix that, and a second place to write is a
second thing to keep consistent. It is left as a follow-up. `unreported` is a word in the
worker's summary, not a task status: the database could not be written, so it can't hold it.

**M2. A task could be handed back forever.** "A run that made no model call did nothing" was
decided by one number (`iterations == 0`), and `max_attempts` does not count hand-backs. So a
run that failed before its first model call for a reason that will never pass (the spending
ledger can't be written, a stored session can't be read) was handed back, waited five minutes,
was claimed again, and so on without end. Every round wrote a run row and two audit records to
a log that can't be shortened.

*Fix, in four parts:*

1. **An allow-list.** A task is handed back only if its run made no model call *and* ended with
   `workspace_budget`, `stopped` or `cancelled`. Those are the three causes that pass by
   themselves: the budget's period ends, a person removes the stop file, a person who pressed
   Ctrl-C starts the worker again. Anything else that ended early is a counted attempt. The
   list lives in `memory/agents.py` and is applied by the store, inside the transaction, so a
   worker can't hand back what the list does not name. `memory/` can't import the runtime, so
   the codes are written out there, and a test holds them against the runtime's own.
2. **A bound.** A new column, `hand_backs`, counts them per task. The 8th fails the task as
   `handed_back_too_often`. `vanthor agents retry` sets the count back to zero.
3. **A growing wait.** After each hand-back the task waits twice as long as after the one
   before: 5, 10, 20 minutes and so on with the default delay, about ten and a half hours
   before the 8th. Without that, the bound would make a budget hand-back pointless: 8 times 5
   minutes is 40 minutes, and a daily budget that ran out at noon would fail every task by
   one o'clock.
4. **The worker stops after a hand-back for the budget or the stop file**, as it already did
   when a run could not be set up. The next task would be claimed only to be handed back too.

*Tradeoffs:* a task whose budget stays exhausted for longer than about ten hours now fails and
needs a person. That is the price of a bound, and 8 and the doubling are judgment calls that
are yours to change (`MAX_HAND_BACKS`). A person who cancels the same task with Ctrl-C eight
times also fails it. And a hand-back still costs a claim: the cleaner design is to ask the
budget *before* claiming, the way the stop file is asked. The spending ledger has no "would
this be admitted" question yet, so that is a follow-up.

*The column is in migration 7 itself, not in a migration 8.* A migration that has shipped must
never be edited: databases that already ran it would not get the change. Migration 7 exists
only on this branch (checked against `main` and `milestone/v0.5`), so no database in the world
has run it, and editing it keeps the history one step shorter. A database created by an earlier
commit of this branch has to be deleted and created again.

*A nuance worth knowing:* "before its first model call" does not mean "before anything left
the machine". The order inside a run is: stop check, budget reservation, knowledge retrieval,
then the first model call. With knowledge retrieval on, the run embeds the objective, and with
a hosted embedding model that is a network call that costs a little. So a run that is handed
back because the stop file appeared or it was cancelled *after* retrieval has made one
embedding request (a run the budget refused has not: the budget is asked first). It executed
no tool, which is what the rule is about. A retrieval that can't read the knowledge store ends
the run as `storage_error`, which is not on the list, so it is a counted attempt. An embedding
call that fails does not end the run at all: retrieval falls back to keyword search.

**M3. One agent that could not be set up blocked every other agent.** The worker looks at the
oldest due task and prepares its run. If that failed (the agent names a provider that is not
installed, there is no price for its model), the worker stopped. The task stayed first in the
queue, so every later start stopped at the same place, and no other agent's task ran until
someone noticed.

*Fix:* the worker remembers that agent for the rest of the start and asks the queue for the
oldest due task of any *other* agent (`next_due(..., skip_agents=...)`). The problem is
reported once per agent, and the exit code is still 1. *Tradeoffs:* strict first-in-first-out
across agents is given up for this one case, on purpose: a task of agent B can now run before
an older task of agent A. Within an agent the order holds. And a problem that is really the
workspace's (the policy can't be read) is now reported once for each agent that has a due task
instead of once. The alternative, guessing which failures are the agent's own, would be wrong
some of the time, and a repeated message costs less than a blocked queue.

**M4. A start in which a task failed exited 0 and said "Nothing is due".** A worker died, the
next start took its task back, the task had no attempts left and became `failed`. That start
printed "Nothing is due" and exited 0, so cron's failure mail, the only thing watching, never
fired. The reasoning had been "a recovered crash is not a new failure" (decision 14).

*Fix:* a recovery that *fails* a task makes the start exit 1. Every recovered task is a line of
the summary (`TASK  AGENT  abandoned (lease_expired) -> failed`), also under `--quiet`, which
prints only the summary. "Nothing is due" is printed only when nothing was run and nothing was
recovered. A task that was recovered and put back in the queue still does not change the exit
code: it has not failed. *Tradeoff:* the failure is reported by the start that *notices* it,
not the one that caused it, and only once: the next start is quiet again. An integration test
asserted the old behaviour and was changed with it. That is a deliberate change of behaviour,
not a weakened test: the new assertions are stricter (exit code, exact summary lines).

**The lows that were fixed.**

- **L1. A lease that can't be extended is a lost lease.** A heartbeat that failed with a
  storage error was simply tried again at the next beat, forever. Three failures in a row (as
  many beats as a lease has) now count as a lost lease and interrupt the run: by then a whole
  lease has gone by without an extension, and another worker may hold the task. *Tradeoff:* a
  database that is locked for two minutes now ends a healthy run, where before it might have
  got through. It ends as cancelled, and usually can't be recorded either (M1), so it is
  recovered as `lease_expired`. That is the cautious side of the choice in section 6.
- **L2. An approval names the tool's origin.** `preapproved` was a list of names. If a plugin
  enabled later brought a tool of an approved name, it inherited the approval. Each approval
  now stores where the tool came from (`preapproved_from`: the plugin's name, or `(built-in)`,
  which can't be a plugin's name because of the parentheses), and the background approver
  declines when the tool that asks comes from somewhere else, or when no origin is stored.
  `agents show` prints it. *Tradeoff:* an agent whose plugin is disabled and enabled again
  keeps its approval (same origin), which is what a person would expect. The origin is a name,
  not the plugin's digest: a plugin that changed must be approved again by `plugins enable`
  anyway, and that is the check for the bytes.
- **L3. Stored text could draw lines of `agents task`.** The objective and the answer were
  printed with their line breaks, so a stored answer could continue as `  ended: ...` or as a
  forged run. Lines after the first are now indented by 14 spaces, to the right of every label
  the command prints. The same is done for an error in the worker's summary. *Tradeoff:* text
  copied from the terminal has the indent in it. `--json` is the way to get it exactly.
- **L5. `--not-before 9999-12-31T23:59:59-12:00` ended in a traceback.** That is a valid date
  with no UTC form in a four-digit year. It is a usage error now (exit 2), and the store
  refuses it too.
- **L6. Two wrong exit codes of `run-due`.** With the stop file present and no database it
  exited 0, where this ADR says a held start exits 1. And `--agent nosuch` said "Nothing is
  due" and exited 0, which hides a typo in a crontab forever. It is a usage error now.

**Left for a follow-up issue:** L4, L7 and L8, the rest of L9 (three of its missing tests were
cheap and are in: the stop file appearing during a background run, the budget on a recovered
run, and isolation by `user_id`), and what the fixes above opened: asking the budget before a
claim, a place for the answer of an `unreported` run, and the same continuation indent for
`vanthor run`'s own output.

### 10. Slice 2: scheduling

Slice 2 is what section 2 said it would be, with nothing added and nothing left out: recurring
schedules, one task per firing, a policy for missed firings, `agents work`, backoff, one task
at a time per agent, and keys that make an enqueue happen once. The one item this ADR had
suggested for slice 2 *outside* that list (under "Security implications": `audit verify`
comparing the stored agents with the log) is not built. It is still worth doing, and is still
open.

```text
a person, at the CLI
  vanthor agents schedule add nightly reporter "daily 06:30" "..."  ─► asks ─► agent_schedules
                                                                              + audit record

every start of the worker (run-due), and every look of `agents work`
  stop file there?            ─► queue nothing, claim nothing
  recover_expired
  fire_due (BEGIN IMMEDIATE)  ─► for each enabled schedule of an enabled agent whose moment came:
                                   its previous task still queued or running? ─► leave it owed
                                   else one agent_tasks row for the latest due firing
                                        + task.enqueued record (actor: schedule, how many missed)
                                        + next_fire_at moved past now          one transaction
  next_due, claim, run, finish   exactly as in slice 1: a scheduled task is a task
```

**Where the code is.** `memory/schedules.py` has the syntax, the arithmetic and the protocol,
and no SQL. `memory/sqlite_schedules.py` is the store (migration 8). `cli/schedules.py` has
the commands a person uses. The firing step and the loop are in `cli/worker.py`. FOUNDATION
§13 sketches a `scheduler/` package. It was not created, for the reason section 3 gives for
`agents/`: what a scheduler *is* here is a table and one transaction, which must be in
`memory/`, and a step of the worker, which must be in `cli/`. There is nothing left over.

#### 10.1 The syntax, and why it is this small

Two forms:

| You write | It fires | Stored as |
|---|---|---|
| `every 15m` (units `m`, `h`, `d`, from 1 minute to 366 days) | at every multiple of 15 minutes since 1970-01-01 00:00 UTC: at :00, :15, :30, :45 | a period of 900 seconds |
| `daily 06:30` | once a day at 06:30 **UTC** | a period of 86400 seconds and an offset of 23400 |

Both are "a period and an offset into it" (`ScheduleSpec`), so the whole of the time
arithmetic is three integer divisions: the last firing at or before a moment, the first one
after it, and how many lie between two moments. There is no calendar in it: no month lengths,
no weekdays, no clock changes. That is what makes it possible to test every branch with a
clock the test holds, and it is why this was written here instead of pulled in.

*Why not cron syntax.* `*/15 * * * *` is five fields with lists, ranges, steps and two ways to
say "day". A correct parser for it is a few hundred lines and a known source of bugs (what
does day-of-month *and* day-of-week mean together?). Nothing VANTHOR needs today can't be said
with the two forms above, and the one cron line a user already has, the one that starts
`run-due`, can carry any pattern cron can express: a schedule is not the only way to run work
at a time. If "weekdays at 9" is wanted later, a third form (`weekly mon-fri 09:00`) fits the
same arithmetic with a period of a week. Decision 15.

*Why UTC.* A daily time in local time needs two things. A time-zone database: Python's
`zoneinfo` reads the operating system's, and Windows has none, so the `tzdata` package would
become a runtime dependency, and "Pydantic stays the only runtime dependency" is a rule of
this project. And an answer for the two days a year when 02:30 does not exist or happens
twice. UTC has neither problem, and it is what `--not-before`, every stored timestamp and
every line of output already use. The cost is real: "06:30" is not your 06:30, and it moves
by an hour against your wall clock twice a year. The commands say "UTC" wherever they show a
time so that nobody is surprised by it. **This is a founder decision** (decision 16).

*Why the grid starts at the epoch and not when the schedule was created.* `every 15m` could
also mean "15 minutes after I typed this, then every 15 after that". Anchored to the epoch, a
schedule's moments are a function of its text alone: two schedules with the same text fire
together, `schedule show` can be checked by eye, and nothing needs to be stored to know when
it fires. It is also what cron's `*/15` does. The cost is that `every 7h` does not line up
with days, and the first firing comes sooner than a full period. `--start-now` covers "and
also once right away". Decision 17.

One spelling per schedule is stored: `every 60m` is stored as `every 1h`, and `every 1d` as
`daily 00:00`. A stored schedule that does not parse is a storage error, like a stored agent.

#### 10.2 Exactly one task per firing

The guarantee slice 1 gave for a claim ("two workers can't both get it") is needed again one
step earlier: two workers that start in the same minute must not both *create* the task. It is
kept the same way, and then once more.

1. **The firing is made under the write lock.** `fire_due` opens `BEGIN IMMEDIATE`, reads the
   schedules whose `next_fire_at` has come, and for each inserts the task, appends the audit
   record and moves `next_fire_at` past now, all in that one transaction. SQLite serves a
   second worker afterwards, and it finds no moment that has come. The `UPDATE` that moves the
   moment also names the moment it expects to find (`AND next_fire_at = ?`), like every write
   to a claim names what it expects.
2. **The database refuses a second row anyway.** A unique index on `(schedule, moment)`
   (`agent_tasks_one_per_firing`) means that even a bug in step 1 could not put two tasks for
   one firing into the table. This is the "uniqueness key" section 2 promised. It is partial
   (`WHERE schedule_id != ''`), so tasks that came from no schedule are not in it.

A scheduled task is inserted by the same function that inserts a task a person queued
(`insert_task`), so it has the same row, the same place in the queue and the same audit
record, with three more fields: which schedule, which firing, and how many firings went by
without a task. From there nothing knows that it was scheduled: it is claimed under a lease,
runs under the agent's limits and the workspace policy, is admitted by the budget, and is
held by the stop file.

Tests: eight threads on one due schedule, four real worker processes on one due schedule, a
raw `INSERT` of a second row that the index refuses, and a firing whose audit record can't be
written, which leaves no task and leaves the firing owed.

#### 10.3 Missed firings: once (decision 8)

The machine was off for three days. A daily schedule owes three firings. Built as
recommended: **one task**, for the latest of them, and the audit record says how many were
left out (`"missed": 2`). The schedule counts them too (`schedule show`: "1 task queued, and 2
firing(s) went by without one").

Why not one each: the three runs would start at the same moment and do the same thing, three
times the cost for a report nobody needed three of. Why not none: "the laptop was closed at
06:30" would then mean "no report today", and a schedule that silently does nothing is worse
than one that is late. A firing that is merely late (no later one has come due) always runs.

The policy is stored with each schedule in a column, `missed`, and `once` is the only value
there is. Storing it now costs one column, and means that when a second policy is wanted the
existing schedules already say which one they were promised.

Three more rules follow from "once", and each is a choice:

- **A schedule never queues behind itself.** While the task of its previous firing is still
  queued or running, nothing is fired. The moment stays owed, and when that task is over the
  firings that went by meanwhile are missed ones: one task. Without this, an agent whose
  budget ran out at noon would collect a task every 15 minutes until midnight, and run them
  all at once the next morning. Decision 18.
- **A disabled agent's schedule queues nothing**, and when the agent is enabled again, what
  went by is missed: one task, at the next look. (A disabled agent's *queued tasks* wait and
  then all run. A schedule is different on purpose: it would otherwise be a way to pile up
  work behind a switch that is off.)
- **A disabled schedule owes nothing when it is enabled again**, and neither does one whose
  timing was changed. A person switched it off so that it would not run. It starts from the
  next moment of its grid. So the two off switches differ: disabling the agent is "not now",
  disabling the schedule is "not this". Decision 19.

Nothing is fired while the stop file exists: the stop check comes first in every start, so
the firing stays owed and is made, once, when the file is gone.

#### 10.4 A schedule is authority, so it is confirmed

A schedule is the widest thing a person can authorize here: not one task with nobody
watching, but that task again and again with nobody watching. So `schedule add`,
`schedule update` and `schedule enable` are confirmed the way `agents create`, `update` and
`enable` are (typed on a terminal, or `--yes` without one), with what is being authorized
printed before the question, including the time zone. `schedule disable` is not asked about:
it only takes away. Each writes an audit record (`schedule.created`, `schedule.changed`) in
the same transaction as the row, with the schedule, the agent, the timing, the next moment
and the SHA-256 of the objective. Never the objective itself: the log can't be shortened, and
the rule from section 7 holds.

A schedule's ID is never reused and there is no delete, for the reason an agent's is not: the
tasks it queued name it. Decision 20.

What a schedule can't do: change which agent it is for (store another one), give its tasks
more than the agent's tools or limits (it has no such fields), or approve anything. Its
tasks' attempts can be set (`--max-attempts`), like an enqueue's.

#### 10.5 `agents work`: the loop (decision 1, option b)

`vanthor agents work --poll 30` is `run-due` with a loop around it, and deliberately nothing
more. Every look is a whole start: the stop file, the recovery, the schedules, then the due
tasks, each run built from scratch. So a task started by the loop meets the policy, the
agents and the plugins as they are when it starts, not as they were when the loop began, and
there is no second code path to keep as careful as the first. While it waits it holds no
lock, no connection and no claim.

It is a foreground command and not a service: nothing starts it at boot, nothing restarts it,
it opens no port, and it ends with its terminal. `run-due` from cron remains the way that
survives a reboot.

How it ends, without leaving anything claimed:

| What happens | The loop | Exit code |
|---|---|---|
| Ctrl-C (SIGTERM, Ctrl-Break) while it waits | ends at once | 130 |
| Ctrl-C while a task runs | the run is cancelled and its outcome recorded first, exactly as in `run-due` (section 9, M1). Then the loop ends | 130 |
| The stop file appears | noticed before the next look, or within half a second while waiting. The loop ends | 1 |
| `--max-rounds N` looks are done | ends | 0, or 1 if a task failed in any look |
| A second Ctrl-C at any time | the process ends at once, as everywhere | 130 |

*Why it exits on the stop file instead of waiting for it to go away.* A stop is a person
saying "nothing runs". A loop that sits there and resumes by itself when the file is removed
has turned that into "nothing runs for now", and the person who clears the file may not know
a worker is waiting behind it. Ending means that starting work again takes a person. It is
also what `run-due` does (exit 1), so cron's failure mail says the same thing either way.
Decision 21.

*How the waiting is built, and why.* The wait is made in pieces of half a second, with the
stop file asked before each. Two reasons. `vanthor stop` then ends an idle loop in half a
second instead of a poll interval. And on Windows a Ctrl-C does not interrupt a thread that
is blocked on a lock, so a 30-second wait would be a 30-second deaf spot: half a second is
the longest it can be now. The wait counts the pieces it asked for and reads no clock. That
is less exact than a deadline (a look drifts by the time the stop check takes) and makes the
loop testable without a single sleep: a test replaces the one object that waits
(`StopRequest`), and with it replaces all of the time there is.

The security invariants of the worker still hold and are still tested: one thread (the lease
keeper's), no `signal`, `asyncio`, `sched` or `socket` import in `cli/worker.py`, nothing
read from standard input, and no option that approves or confirms on either command.

#### 10.6 Backoff

Slice 1 already doubled the wait after every *hand-back* (section 9, M2). A task with
attempts left waited a flat `--retry-delay` after every *failed attempt*. It now waits
`--retry-delay` after the first, twice that after the second, and so on, never more than a
week. With the default of 5 minutes and 4 attempts: 5, 10 and 20 minutes. Whatever made an
attempt fail (a provider that is down, a rate limit) is given more room the more often it
did, instead of being asked again at a steady beat.

Two things it is not. There is **no jitter**: the random part of a backoff keeps many clients
from retrying in step against one server, and here one worker runs one task at a time. A wait
that can be worked out by hand is worth more. And a task **taken back from a dead worker** is
still queued again at once (if it has attempts left): the lease has already cost it two
minutes, and the reason it failed is the worker, not the task. Both are in decision 22.

The two counts are apart: a hand-back does not lengthen the wait after a failed attempt, or
the other way round.

#### 10.7 One task at a time per agent (decision 9)

`agents create --one-at-a-time` (and `update --one-at-a-time` / `--several-at-a-time`) stores
a flag in the agent's configuration. With it, a task of that agent is claimed only while no
other task of it is running, however many workers there are. The check is in `claim`, in the
same write transaction that makes the claim, so it is as safe as the claim. `next_due` passes
such an agent's tasks over too, but only so that a worker does not keep looking at a task it
can't have: the guarantee is the one under the lock.

Off by default, as recommended: slice 1's behaviour is unchanged, and the budget reservation
already bounds what two runs at once can spend. It is for agents whose tasks write the same
thing, and it has to exist before agents get memory (slice 4), where two runs of one agent at
once would be two writers of one notebook.

A task whose worker died holds its agent until the task is taken back, which is the lease's
length at most. Recovery comes first in every start, so that needs no rule of its own.

#### 10.8 Keys that make an enqueue happen once

`vanthor agents enqueue reporter "..." --dedupe-key report:2026-11-26` queues the task only
if that agent never had a task with that key. The second time it queues nothing, prints the
task that is there, and exits 0: the key exists so that running a command twice is harmless
(a crontab line that fires twice, a script that is retried). The lookup and the insert are
one write transaction, and a unique index (`agent_tasks_one_per_key`) backs it, as for
firings.

Three choices in it. **A key is never free again**, not even when its task completed, failed
or was cancelled: "this piece of work was asked for" stays true, and `agents retry` is how
that task runs again. The other reading (free again once the task is over) would make the key
mean "not while one is in the queue", which is what `--one-at-a-time` is for. **A key belongs
to one agent**: the same key for two agents is two tasks. **A duplicate writes nothing**, so
it leaves no audit record: nothing changed. The record of the one enqueue that happened has
the key in it.

#### 10.9 The schema: migration 8

One new table, `agent_schedules`, three new columns on `agent_tasks` (`dedupe_key`,
`schedule_id`, `scheduled_for`) and the two partial unique indexes. Migration 7 is merged now,
so it is not touched: this is a new migration, and a database from slice 1 is upgraded in
place by the first `agents` command that opens its store (the worker, a change, or one of
slice 1's views, which have always opened it; since section 11.7 a view reads it as it is
and only a command that writes upgrades it). A test builds a real version-7 database with
tasks in it and upgrades it. `schedule list` and `schedule show` treat a database without the
table as having no schedules and change nothing.

#### 10.10 Review fixes (slice 2)

The review of PR #63 found three things that were wrong in a way a person would have met, and
a list of smaller ones. All three have the same shape: **slice 2 made a schedule's firing
safe, and did not ask what happens to a schedule that can't be fired, or that should not be.**

**M1. One schedule that could not be fired stopped the whole workspace.** `fire_due` handled
every due schedule in one transaction and raised at the first problem. Two ways to get there:
a stored row that does not parse (`every 0m` written to the row by hand), and a unique-index
collision (a firing got its task, the clock was set back, and the schedule was switched off
and on, which made the same moment its next one again). Either way every look failed, for
every schedule, until the grid moved on or someone edited the database. And `schedule list`,
`show` and `disable` failed on the bad row too, so the command that would have ended it could
not run.

- *Each schedule is a step of its own.* The look is still one transaction under one write
  lock (section 10.2 is unchanged), and each schedule is a savepoint inside it
  (`SQLiteDatabase.step`). What fails is undone for that schedule only and comes back as a
  notice. The worker reports it as a problem, exits with 1, and goes on to the queue.
  **Tradeoff:** a look that fails for one schedule now succeeds for the rest, so "the look
  raised" is no longer how a caller learns of it. `fire_due` returns a `Look` (firings and
  notices) instead of a tuple, and the worker has to read both. I chose a savepoint over one
  transaction per schedule because a locked database would otherwise be waited for once per
  schedule, and because "one firing step under one lock" is the sentence the rest of this
  section relies on.
- *A task that already exists for a firing means the firing happened.* The look asks before
  it inserts. If the task is there, the schedule moves on and nothing else is written: no
  task, no record, no count. The unique index is still the proof (10.2). **Tradeoff:** this
  is silent. I think that is right, because nothing happened that a person has to act on, but
  it does mean a clock that was set back leaves no trace here.
- *A row that is not valid can be seen and switched off.* `list` and `show` print it as
  `NOT VALID` with its stored timing (`list_stored`), and `disable` works by the ID alone
  (`disable_schedule`): it never reads the row as a schedule. Its audit record holds the ID
  and `valid: false` and nothing else of the row. `get_schedule` and `update` still refuse
  such a row: they need its meaning. **Tradeoff:** a second read path that tolerates what the
  first refuses. It is used by the views and by nothing that acts.
- An invalid row is reported at every look until someone disables it. That is noise on
  purpose: it is an enabled schedule that never runs.

**M2. A clock that jumped ahead and was corrected stranded a schedule, silently.** A look
under a clock in 2036 set the next moment to 2036. Back in 2026 the schedule did nothing and
said nothing. Now a look realigns any enabled schedule whose next moment is more than one
period plus five minutes away: it is set to the first grid moment after now, with a
`schedule.realigned` record (`from`, `to`) and a problem line. Nothing is caught up.
**Why that bound:** every write sets the next moment to the first one after "now", so it is
never legitimately more than a period away. The five minutes are for an ordinary correction
(NTP taking seconds back), which should not write to the audit log. **Tradeoff:** the task
that was queued under the wrong clock still exists, with a `scheduled_for` in 2036. It is not
removed: the queue has no delete, and it did run. And a clock that is wrong in the other
direction (set back, then corrected forward) looks like a machine that was off: one task for
the missed firings, which is the `once` policy doing its job.

**M3. A schedule whose task always failed re-fired forever.** Each firing was a new task with
a fresh attempt count and a fresh hand-back cap, so the bounds slice 1 put on a task did not
bound a schedule. Now the schedule counts its tasks that failed one after the other, and at
five the look switches it off (`schedule.auto_disabled`, a problem line, exit 1). See
decision 23 for the number and what counts.

- The count is taken by the look, not by the queue: when a look finds that the schedule's
  last task has ended and has not been counted, it counts it (`counted_task_id` makes that
  happen once). So the queue's code did not change, and `cli/worker.py` is still the only
  thing that changes a schedule besides a person. It happens at every look, not only when the
  schedule is due, so `run-due` reports the switch-off in the start that ran the fifth task.
- `schedule show` has the count and, for a schedule the harness switched off, the reason.
  `schedule list` marks it (`disabled*`). `schedule enable`, which was already confirmed,
  starts the count from nothing, and so does a confirmed `update` of an enabled schedule.
- Three columns, added to **migration 8 in place** (`consecutive_failures`,
  `counted_task_id`, `disabled_reason`). Migration 8 exists only on this branch: I checked
  that it is in neither `milestone/v0.5` nor `main`, so no database that anyone was told to
  keep has it. A database made by an earlier commit of this branch has to be made again.
- **Tradeoff:** a schedule can now be off without a person having switched it off. That is
  the point, and it is also a new way for nightly work to stop. It is reported three times
  (the worker's exit code, the audit log, `schedule show`), and nothing switches it on again
  but a person.

**The smaller ones.**

- **L1.** `agents enable` lists, before its question, the agent's enabled schedules that will
  queue a task at the next look (`due_now`, read-only). Enabling the agent is what authorizes
  those.
- **L2.** `schedule enable` prints the schedule and its objective before asking, like `add`.
- **L3.** Every further line of a stored multi-line text starts with `| ` after its indent,
  and a run of more than eight spaces or tabs is shown as eight. An indent alone could be
  imitated by text that brings its own spaces, and padding to the terminal's width could
  wrap text to the left edge. It is one helper (`cli/worker.indented`), so the schedule
  views, slice 1's `agents task` and the worker's problem lines all changed. `--json` is
  untouched. **Tradeoff:** what is shown is no longer exactly what is stored.
- **L4.** The objective's digest in a schedule's audit records is an HMAC under the audit key
  (`objective_hmac_sha256`) when the CLI stores it. A plain hash of a short sentence can be
  confirmed by guessing. The store still writes `objective_sha256` when it is handed no key
  (no command does that: it is what a caller without a key file gets, and what the unit tests
  use). `schedule disable` must not depend on the key file, so if that can't be read its
  record has no digest of the objective at all, which loses nothing: switching off does not
  change the objective. The field's name says which one a record holds. **Limit:** records
  written before this fix hold the plain hash, and nothing rewrites the log.
- **L6.** `schedule add` checks the ID before the preview (exit 2, like every other mistake
  in what was typed), and the preview says when the schedule first fires.
- **L7.** After a task's interrupt handler is installed, the worker asks once more whether a
  stop was already requested, and interrupts the run if so. A Ctrl-C in the gap had been
  remembered by the loop's handler and acted on only after the task.
- **L8.** An enqueue whose key is already there still says that the agent is disabled, if
  the task it found is waiting.
- **L9.** Tests that send a real signal to the in-process loop (skipped on Windows), that
  `schedule list` and `show` leave a version-7 database at version 7, and that a database
  with finished tasks and run rows migrates.

**Not done here, for a follow-up issue:** L5 of the review. A task retried by a person after
its failure was counted does not take the count back if it then completes (the next firing's
ending decides). The limit of five is a constant, not a setting of the schedule.

### 11. Slice 3: events

Two things, which share a migration and a name and little else:

* **A stored event log.** A run publishes events while it goes on. At a terminal they scroll
  by. A background run has nobody watching, and until now its events were gone unless someone
  had thought of `--events-file` beforehand. The worker now stores them, and
  `vanthor agents log TASK` reads them afterwards.
* **Triggers.** A stored rule a person writes: "when a task of agent A ends as completed (or
  failed, or either), queue this objective for agent B".

```text
vanthor agents log TASK [--run N] [--json]

vanthor agents trigger add ID SOURCE ON TARGET "objective" [--max-attempts N] [--yes]
vanthor agents trigger update ID [--on ON] [--objective "..."] [--max-attempts N] [--yes]
vanthor agents trigger list [--agent AGENT] [--json]
vanthor agents trigger show ID [--json]
vanthor agents trigger enable ID [--yes]
vanthor agents trigger disable ID
```

`ON` is `completed`, `failed` or `any`. Where the code is:

```text
memory/runlog.py          what is kept of an event (clean, then cut), and the RunLog protocol
memory/sqlite_runlog.py   the SQLite adapter of the log
memory/triggers.py        what a trigger is, and the TriggerStore protocol. No SQL
memory/sqlite_triggers.py the SQLite adapter a person's commands use
memory/sqlite_agents.py   fire_triggers: firing, next to the ending it is part of
security/secrets.py       redactor(), and the broker's known_values()
cli/runlog.py             RunLogSink: where the log and the redaction meet
cli/triggers.py           the trigger commands
cli/worker.py, agents.py  the sink on the run's bus, what a start says, `agents log`
```

#### 11.1 What the stored log is, and what it is not

**It is a log to read. It is not the audit record.** The two are opposites on purpose:

| | Audit log (v0.4) | Stored event log (slice 3) |
|---|---|---|
| Answers | What was decided, and by whom | What happened, and what was said |
| Content | None: digests and names | Yes: objective, tool arguments, tool results, the answer, error messages |
| Integrity | Append-only, hash-chained, `audit verify` | None. A row can be changed with nothing to show it |
| Removal | Never | Rows can be removed (the prune of slice 4 will) |
| Written | In the transaction of the change it records | After the fact, in batches, and a write that fails is not fatal |

So nothing may be concluded from `agents log` about what was *allowed*. The view says so in
its second line, and its JSON says `"audit_record": false`. A run writes both: the audit log
has the claim, every policy decision and the end of the same run, and the log's first event
carries the run's `execution_id`, which is what ties the two together. Why not put the events
into the audit log? Because the audit log's two promises (no content, never removed) are
exactly what a readable log must break.

**What is kept.** Every event of the run except `model.delta` (pieces of streamed text: the
same text arrives whole in `execution.completed`). Each row has the task, the run number, the
event's sequence number, its time, its type and its data as JSON.

**No secret is stored: cleaned first, cut second, in one function.** The v0.4 broker's
redaction only ever ran over tool results on their way to the model. That is not enough for
a log: an event also holds the objective, the arguments a model chose, and error messages of
providers. So `memory.runlog.stored_data(data, clean)`:

1. applies `clean` to **every string** in the event's data, at any depth, to the **keys**,
   and to a **number** whose digits it would change (a secret made of digits can travel as a
   JSON number);
2. checks the finished JSON text **once more as a whole**. If cleaning would still change
   it, the event's data is not stored at all (a secret spread over the structure in a way the
   walk did not see);
3. only then **cuts**: one string to 2,000 characters, one key to 200, and an event whose
   JSON is still over 8,000 characters is stored without its data.

The order is the point. A text cut first can end in the first half of a secret, and nothing
recognises half a secret. Making it one function means no caller can get the order wrong, and
a test puts a secret across the cut to show it.

`clean` is `security.secrets.redactor(values)`, the broker's own redaction (every form
`secret_forms` knows: as it is, JSON-escaped once and twice, percent-encoded, `repr`; section
11.7, L7 has what was added and what is still not caught). The
values are **every secret the workspace's broker could hand to any tool**
(`EnvironmentSecretBroker.known_values()`, not only the ones a tool was handed in this run)
**plus the harness's own credentials** (the reserved provider variables and the configured
Anthropic key: a provider's error message can quote the key it was called with). They are
read again each time something is stored, and a value shorter than 8 characters is not
looked for, as in v0.4.

`memory` may not import `security` (AGENTS.md §5), and which strings are secrets is the
broker's knowledge. So the store takes the cleaning function as an argument and `cli/runlog.py`
is the one place the two meet. The alternative, a `security` import in `memory`, would have
turned the dependency rule around for one function call.

**The same cleaning now covers the stored answer.** A task's answer and error message
(`agent_tasks.result`, `error_message`, slice 1) were stored as the model wrote them. They are
now taken whole, cleaned, and then cut to their limits. This changes slice 1's behaviour:
decision 30.

**The objective itself is not cleaned where it is a task.** The log's first event holds the
objective cleaned, and `agent_tasks.objective` holds it as a person typed it: that row is
what the worker gives the model, and a task whose text was changed would be another task. A
secret pasted into an objective is therefore in the database, in the task's row.

**What redaction can't do.** It removes the values it knows. A secret the broker was never
told about (pasted into an objective, read from a file by a tool) is text like any other.
And content that is not a secret but is private (a customer's name in a tool result) is
stored. The log is as sensitive as the conversation it records: decision 28.

**Size.** One run's log holds at most 2,000 events and 1,000,000 characters. Past either,
further events are counted and not stored, and the log's own last row (`log.cut`) says how
many. The store refuses a row past the bound whatever its caller counted. The largest run an
agent can be given (100 model calls, 500 tool calls) publishes a few thousand events, so
such a run is cut. An ordinary one is far below either number.

**Only the worker that holds the task writes its log.** A write names the claim's lease
token and run number and is checked with the function every other write of a worker uses. A
worker whose lease was taken back writes nothing more, so two workers can't interleave their
events in one run's log.

**When it writes, and what a failure does.** A sink must never break a run, and a log line
is not worth a run. Events wait in memory and are written before each step that can take
long or have an effect (a model call, an authorized tool call), after each tool result, and
at the end. So a worker that dies leaves the log up to the step it died in, which is the part
anyone wants to read, without one transaction per event. The log's writes wait at most one
second for the database (they happen on the run's own time). A write that fails is tried
again later, after a pause (section 11.7, L1). What could not be written by the end is counted, said in the log's last
row, reported by the worker (exit 1), and marked in the summary (`"events_stored": false`).
The task's own outcome is untouched.

**Reading it.** `agents log` prints one line per event in the words the console uses for the
same event while a run goes on, through the same `render` and `terminal_safe`, with the `| `
continuation mark on anything that could span lines. A row that can't be read is shown as
that, and the rows around it are still shown. `--json` gives the stored data as it is.

**Retention.** There is none yet: decision 11 and slice 4. The log makes it more urgent,
because it is the first table whose rows are large: decision 31.

#### 11.2 What a trigger is

A trigger is five things, all typed by a person and shown before the question:

```text
ID        its name, never reused
SOURCE    the agent whose tasks set it off
ON        completed | failed | any          (a cancelled task never sets anything off)
TARGET    the agent the follow-up is for     (never SOURCE itself)
objective a fixed text
```

and optionally the attempts each of its tasks may have.

**Nothing of the task that ended reaches the follow-up.** Not its objective, not its answer,
not its error. This is the one design question of the slice, and the answer is the smallest
one on purpose. A model's output therefore can't choose the next agent, can't choose its
tools, and can't write a word of what the next model is asked. Everything a prompt injection
in task A's input could gain from a trigger is the *fact* that B's fixed task gets queued,
and A completing or failing is something its input could influence anyway.

What that costs: "summarize what A found" can't be written as a trigger. B has to find A's
result by its own means (a tool that reads where A wrote), under B's own policy. That is
clumsy, and it is honest: passing A's answer into B's prompt is delegation between agents,
which is v0.6 and needs its rules (decision 10). If it is ever allowed here, the form is
known from v0.3's knowledge retrieval: the answer goes in as **delimited, untrusted
reference data** after the objective, never as part of it, cut to a size, cleaned of secrets
first, opt-in per trigger and named in the confirmation. Not built: decision 24.

The follow-up's row names the trigger and the task it follows (`agents task` shows them), for
a person. The next model is shown neither.

**No conditions.** A trigger can't look at the answer ("if it contains ERROR"). That would
be model output choosing whether work happens. The three endings are the queue's own facts.

**From the moment it is queued, a follow-up is a task like any other**: claimed under a
lease, run under its *own* agent's tools, pre-approvals and limits, the workspace policy, the
budget and the stop file. A trigger adds no authority to the target agent. It adds a reason
for its tasks to exist.

#### 11.3 Confirmation and audit

Storing a trigger widens what runs with nobody watching, like a schedule. So `add`, `update`
and `enable` are confirmed: typed on a terminal, or `--yes` without one. Before the question
the command prints the rule, **the target agent's tools and pre-approvals** (that is the
authority being put behind an automatic start), the bounds of section 11.4, and "passed on:
nothing". `enable` shows it all again, because the agent may have been given other tools
since. `disable` is not asked about, works by the ID alone, and works on a stored row that is
not valid: the off switch must depend on nothing.

Every change writes its audit record in the same transaction: `trigger.created` and
`trigger.changed`, with the two agents, the ending, the status, how it was confirmed, and an
HMAC of the objective under the audit key (never the text). A trigger is never removed: the
tasks it queued name it.

Firing is recorded too. The follow-up's `task.enqueued` record has the actor `trigger` and
names the trigger, the task it follows and the depth. A trigger that was due and queued
nothing leaves `trigger.skipped` with the reason, and is counted on the trigger.

Only `cli/triggers.py` creates or changes a trigger, and nothing below `cli/` imports the
store: no tool, plugin or provider can reach it (`tests/security/test_events_gate.py`).

#### 11.4 When it fires, and what bounds a chain

**A trigger fires in the transaction that ends the task.** Nothing listens and nothing
polls. `finish` (and `recover_expired`, when it fails a task whose worker died) applies the
source agent's enabled triggers before it commits. So the ending and the follow-up are one
write: there is no moment at which the task is over and the follow-up is still owed, and
therefore no "catching up" to get wrong after a crash. The alternative was a step of the
worker's look, like the schedules' firing: it would need a marker of which endings were
already handled, and a worker that died between the ending and the look would leave one
owed. A trigger applies to tasks that end after it was stored or enabled, never to one that
ended before: that follows from the same choice.

Each trigger is a savepoint of its own. What goes wrong with one (a stored row that is not
valid, a database error) is undone for that one, comes back as a notice, and **never stops
the ending from being recorded** or the other triggers from firing.

A follow-up can set off another trigger, so a chain is counted in three ways, all under the
queue's write lock:

| Bound | Value | What it stops |
|---|---|---|
| **Depth.** Every task carries how many follow-ups deep it is | 3 | A loop: A sets off B, B sets off A |
| **Size.** Every follow-up carries the task its chain began with, and one chain gets this many follow-ups in all | 10 | A fan-out: each agent sets off several |
| **Once.** One trigger queues one task for one source task, ever. A unique index holds it | 1 | The same ending counted twice: two workers, or a failed task a person retried that failed again |
| **Per agent.** Enabled triggers on one source agent, checked when one is stored or enabled | 4 | The width of a fan-out at one step |

One task a person (or a schedule) queues therefore leads to at most 10 more, whatever is
stored. Why these numbers: section "Decisions for the founder", 25. A trigger from an agent
to itself is refused outright: that is an automatic retry under another name, and
`max_attempts` is how a retry is allowed.

**A loop across agents is allowed and ends at the depth bound.** It is not refused when it
is stored. Finding cycles statically is possible, but "A on failure sets off a cleanup agent
whose own failure alerts A's owner" is a cycle only on paper, and a check that refuses it
would be wrong more often than the bound is reached. Instead a bound that is reached is
**loud**: a `trigger.skipped` record, a count on the trigger, an error line, and exit code 1
for that start. Decision 26.

**A task that never ran sets nothing off.** A task that was handed back before its first
model call as often as it may be ends as `failed` with `handed_back_too_often`. No trigger
fires for it, also not a `failed` or `any` one, and nothing is recorded as skipped (section
11.7, L3).

**A disabled target agent gets nothing.** The trigger is skipped and recorded
(`target_unavailable`), said by the worker, and is *not* an error: a person's own switch is
not news. Unlike a schedule (decision 19), nothing is owed when the agent is enabled again.
A trigger is about one ending, and that ending is over. Decision 27.

**How often a trigger fires is how often its source's tasks end.** There is no rate limit of
its own. A source agent on `every 1m` with a trigger makes a task for the target every
minute. The target's limits and the workspace budget bound each task, and the stop file
holds them all, but nothing bounds the count per day except the source. That is the same
open point as a schedule's (no maximum number of firings).

**The stop file.** A start that finds the stop file recovers nothing and claims nothing, so
no task ends and no trigger fires. One path remains: a run that the stop file ends in the
middle, after its first model call, has used its attempt, and with none left its task is
`failed`. A `failed` or `any` trigger then queues its follow-up in that same write. The
follow-up is queued, not run: the stop file holds it like every other task.

#### 11.5 The schema: migration 9

Two new tables, `agent_triggers` and `agent_run_events`. Four new columns on `agent_tasks`
(`trigger_id`, `source_task_id`, `chain_root`, `chain_depth`), the unique partial index on
(`trigger_id`, `source_task_id`) and an index on `chain_root`. A database from slice 2 is
upgraded in place by the first `agents` command that **changes** something, and a test builds
a real version-8 database with a task in it and upgrades it. A command that only looks reads
an older database as it is (section 11.7, M3). `trigger list`, `trigger show` and
`trigger disable` treat a database without the table as having no triggers and change
nothing.

#### 11.6 What was tested, and what was not

Unit tests with a clock that is handed in (`tests/unit/test_triggers.py`,
`tests/unit/test_runlog.py`), the commands in-process (`tests/integration/test_cli_events.py`)
and the real CLI in separate processes (`tests/security/test_events_gate.py`): a chain of
three agents completing with the mock provider one process per task, a loop of two triggers
ending at the bound with exit 1, and a workspace secret and a harness credential that were
both in front of a run reaching neither the stored log nor the stored answer.

Not shown end to end: **a plugin tool's leaked secret reaching the log through real
processes.** The mock provider that a separate process can use only ever calls `calculator`,
so the gate test puts the workspace's secret in a knowledge document that the mock quotes.
The path from a tool result into an event is covered below that, by the sink's tests with
the real redactor. And nothing was tried with a real model.

#### 11.7 Review fixes (slice 3)

The review of PR #65 found three things a person would have met and a list of smaller ones.
The three share a shape: **slice 3 drew a line (no secret is stored, looking changes
nothing) and one door next to the line was left as it had been.**

**M1. A background run's `--events-file` held the secrets its stored log refused.** The same
events went to the cleaned log in the database and, raw, to a JSONL file next to it. With a
provider key in the environment and a document that quotes it, the value was in
`execution.completed.result` of the file.

- *The events file and the console of a background run are cleaned with the stored log's
  cleaner.* `cli/runlog.CleanedSink` wraps the `JsonlSink` and the `ConsoleSink` of
  `run-due` and `work`. It calls `memory.runlog.cleaned_data`, which is `stored_data`'s walk
  (every string, every key, a number made of a secret's digits, then the whole text once
  more) **without the cut**: how long a line of a file may be is its reader's business. The
  console is wrapped too because a background run's stderr is what cron mails.
- *Where it lives.* `observability` may not import `security` (AGENTS.md section 5), so the
  sinks stay as they are and the wrapper is in `cli/runlog.py`, the one module where the log
  and the redaction already meet.
- *`vanthor run --events-file` is cleaned the same way.* It was cheap (the broker is in
  scope) and it only removes more than v0.4 did: v0.4 redacted tool results of secrets
  handed out in that run, and the file now also loses a provider key quoted in an error and
  a workspace secret in an answer. **Not changed: the console and the printed answer of
  `vanthor run`.** A person is at that terminal, and the answer they asked for is printed as
  the model wrote it. Cleaning the progress lines above an uncleaned answer would be a
  promise the command does not keep.
- **Tradeoff and limit:** a piece of streamed text (`model.delta`, only with `vanthor run
  --stream`) is cleaned as the piece it is, so a secret split over two pieces is in the file
  in two halves. The whole text in `execution.completed` is cleaned. Dropping the pieces
  from the file would have changed what v0.4's file contains. A background run does not
  stream.

**M2. A test depended on the environment it ran in.** `test_what_a_background_run_must_never_store`
removed three of the six reserved variables and compared sets, so it failed wherever
`CLAUDE_CODE_OAUTH_TOKEN`, `OLLAMA_API_KEY` or `AZURE_OPENAI_API_KEY` was set (an agent's own
shell). It removes all of `RESERVED_VARIABLES` now, and so do the fixtures of the other tests
of this slice, in-process and in real processes.

**M3. Commands that only look migrated an older database.** The docstring said looking must
not migrate, and the store's constructor migrated. `agents list`, `log`, `task` and
`schedule list` took a database from 8 to 9, and `trigger add` and `enable` did so and then
failed.

- *A store can be opened for reading only.* `SQLiteAgentStore`, `SQLiteScheduleStore`,
  `SQLiteTriggerStore` and `SQLiteRunLog` take `read_only=True`. Such a store does not call
  `prepare()`, opens no write transaction (a method that writes raises), and its connections
  are told `PRAGMA query_only = ON`, so SQLite itself refuses a statement that changes
  something. It creates no file.
- *It reads an older database as it is.* This was the choice to make. Migrations 8 and 9
  only **added** columns to `agent_tasks`, each with a constant default, and tables. So a
  reader of a version 7 or 8 database selects that default where the column is not there
  yet (`'' AS trigger_id`, `0 AS chain_depth`) and gets exactly the row the migration would
  produce. A test compares the two. That is four more statements, constants like every
  other, chosen by the schema version read inside the same transaction as the rows.
- **The alternative** was to refuse: "this database is at version 8, run a command that
  changes something". It is less code, and it is what the reader still does for a version
  it has no statements for. I did not choose it as the general answer because it turns
  every `agents list` after an upgrade of VANTHOR into an error whose fix is "run something
  that writes", and the nearest such command (`run-due`) runs tasks. **The cost of what I
  chose:** whoever writes migration 10 has to decide how a version 9 database is read, and
  a test fails until they do. If a migration ever changes what a column means, reading as
  it is stops being safe and that version must be refused.
- *Commands that change something look first and write last.* `trigger add | update |
  enable`, `schedule add | update | enable`, `agents update | enable | enqueue | cancel |
  retry` and `run-due --agent` do their usage checks, their lookups, their preview and their
  question with the reading store, and open the writing store (which migrates) only for the
  write. A typo, a refusal or a "no" leaves the schema version where it was. Tests hold
  versions 7 and 8 in place for each read command and each way a change can end early.

**The smaller ones.**

- **L1. A write to the log that failed is not tried again at once.** Each attempt can wait
  a second for a locked database, and it was made at every write point: a second before
  every model call and tool call. After a failure the sink now leaves out its write points
  for 2, 5, 15 and then 30 seconds (longer with each failure in a row), keeps the events in
  memory, and always tries when the run ends. **Tradeoff:** a worker that dies during a
  pause leaves a log that ends up to 30 seconds earlier than it could have.
- **L2. One row the database refuses costs only itself.** A row whose sequence number was
  already in the log made the whole write fail, stayed among the waiting rows, and so failed
  every later write: the run kept nothing after it. The insert is `INSERT OR IGNORE` now,
  the store counts what each statement changed and raises `RowsRefused` **after** the write
  with the numbers it left out, and the sink counts those as lost. An error raised after a
  successful write is unusual. The other way to say "these rows are missing" was a new
  return type for `append`, and the error keeps the rule that a storage problem is never
  silent.
- **L3. A task that was handed back too often sets off no trigger.** I agree with the
  review. Such a task never ran, the usual reasons are a stop file or a budget with no room,
  and a `failed` trigger would queue its follow-up into that same stop. It is treated like a
  cancelled task: nothing fires and nothing is recorded as skipped. If a person retries it,
  its triggers apply to how that run ends.
- **L4. `agents enable` and `agents update` name what queues work for the agent by itself**
  before the question: its enabled schedules (those that are due first) and the enabled
  triggers whose target it is. Giving an agent other tools gives them to every follow-up.
- **L5. A number JSON can't write is stored as its name.** `NaN` and the infinities became
  `NaN` and `Infinity` in the stored text and in `agents log --json`, which a strict reader
  refuses as a whole. They are the strings `"NaN"`, `"Infinity"` and `"-Infinity"` now, when
  stored and when a row from before is read.
- **L6. Characters that are printable and draw nothing are spaces on a terminal.** The
  Braille blank (U+2800) and four Hangul fillers (U+3164, U+115F, U+1160, U+FFA0) pad a line
  like spaces do, and the rule that shortens a run of spaces did not see them.
  `terminal_safe` turns each into a space. This list is what was found, not a proof that
  there is no sixth.
- **L7. Two more spellings of a secret are removed**: JSON with the hex digits of a
  `\uXXXX` escape in upper case, and JSON with `/` written `\/`. Both are what other
  encoders write for the same string, and both cost a plain ASCII secret nothing. **Still
  not caught**, and listed in SECURITY.md: HTML entities, another Unicode normalization form
  (NFD for NFC), and a secret of digits that arrives as a number with a decimal point in
  the middle.
- **L8.** The last place of a run's log is kept for the event that ends the run, so a log
  that was cut still says how the run ended. The log's own last row has the time it is
  written (it had the time of the claim). A run whose claim was lost reports
  `"events_stored": false`. Two assertions that looked for a digit in an answer compare the
  whole answer. And this section now says that the raw objective stays in `agent_tasks`
  (11.1).

**Not changed, for the issue:** a trigger that fails in its own step comes back as a notice
of kind `failed` and makes the start exit with 1, but leaves no audit record: its savepoint
was undone, and the record would have been written inside it. It needs a record written
after the step, like `trigger.skipped`.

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
| Cron syntax for schedules | A parser to get wrong, for patterns nothing here needs. Section 10.1 |
| A scheduler library (APScheduler, croniter, schedule) | A runtime dependency, and each brings its own idea of a job store or a running thread |
| Daily times in local time | Needs a time-zone database (`tzdata` on Windows: a dependency) and a rule for the hour a clock change skips or repeats. Section 10.1, decision 16 |
| A table of firings, one row per firing | The unique index on the task says the same thing with no second table to keep in step with the first |
| Materialising firings in `schedule add`, ahead of time | A list of future tasks that has to be thrown away on every change, and that grows without anyone looking |
| One task per missed firing | The same work several times at the same moment. Section 10.3 |
| A loop that waits out the stop file | Turns "stop" into "pause", and resumes with nobody deciding to. Section 10.5 |
| `time.sleep(poll)` in the loop | Deaf to the stop file for the whole interval, and on Windows to Ctrl-C too. Untestable without sleeping |
| A dedupe key that is free again when its task is over | Then it means "not two in the queue", which is another feature. Section 10.8 |
| Storing a run's events in the audit log | The audit log holds no content and is never shortened. A readable log has to break both. Section 11.1 |
| An events file per task on disk | No scope keys, no lease check on who writes, a second place to back up and to prune, and file locking that differs on Windows |
| Redacting when the log is *read* | The secret would be in the file, in every backup of it, and a secret that is rotated out of the environment could no longer be found. Clean before storing |
| Cutting long values before cleaning them | A value cut inside a secret keeps its first half, which nothing recognises. Section 11.1 |
| `memory/` importing `security/` for the redaction | Turns the dependency rule around. The store takes a function instead |
| One write transaction per event | Hundreds of commits per run on the run's own time. Batches at the steps that matter lose nothing a reader wants |
| Passing the ended task's answer to the follow-up | Model output writing the next model's request. Delegation is v0.6. Section 11.2, decision 24 |
| A template in a trigger's objective (`{result}`) | The same, with string formatting on untrusted text on top |
| A condition on the answer ("if it contains...") | Model output deciding whether work happens |
| Firing triggers in the worker's look, like schedules | Needs a marker of handled endings, and leaves a follow-up owed if a worker dies in between. Section 11.4 |
| A trigger as an event-bus subscriber in the worker | Only fires while that worker lives, and not for a task recovery failed. The queue is where every ending passes |
| Refusing a cycle of triggers when it is stored | Refuses rules that are cycles only on paper. The depth bound ends every loop, loudly. Decision 26 |

## Decisions for the founder

Each has a recommendation. Where slice 1 needed an answer it is built the recommended way.

1. **How background work is started.** Options: (a) `run-due`, started by cron or Task
   Scheduler, which is slice 1; (b) also a foreground polling loop, `agents work --poll`;
   (c) a daemon or service VANTHOR installs. **Recommendation:** (a) now, (b) in slice 2, never
   (c) before v1.0. Cron is the part of this that someone else already made reliable.
   *Slice 2 built (b)* (section 10.5).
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
   the schedule so that it can be chosen per schedule later. *Built that way* (section 10.3):
   `once` is stored with every schedule and is the only policy there is.
9. **One task at a time per agent?** Today two workers can run two tasks of one agent at once.
   **Recommendation:** leave it for slice 1 (the budget reservation already bounds the money)
   and make "one at a time" an agent setting in slice 2, before agents get memory. *Built
   that way* (section 10.7): `--one-at-a-time`, off by default.
10. **Who may queue a task.** Built: only a person, at the command line. An agent queuing work
    for another agent is delegation, which is v0.6 and needs its own rules (who authorized the
    child, whose budget pays). **Recommendation:** keep it to people until v0.6. Slice 3's
    triggers would be operator-defined rules, not a model's choice. *Slice 3 built them that way* (section 11.2): a person
    stores the rule, the queue applies it, and nothing a model wrote is in the follow-up.
    The audit actor of such a task is `trigger`, and the record names the rule.
11. **Retention.** Tasks keep their objective and answer forever, and there is no delete.
    **Recommendation:** a `vanthor agents prune` in slice 4 that removes finished tasks older
    than a given age, with an audit record. The audit log keeps its own records regardless. *Slice 3 adds the first large rows* (stored events): decision 31.
12. **An `agents/` package.** Not created (section 3). **Recommendation:** create it with the
    first code that needs to queue work from below the CLI, and add its line to the layering
    test then.
13. **Lease defaults.** Built: 120 seconds, a beat every third of it, and a hard end at the
    agent's time limit plus 60 seconds. **Recommendation:** keep them until real use says
    otherwise. `--lease-seconds` changes it per start.
14. **`run-due` exits 1 when any task it ran did not complete.** A task that was *taken back*
    from a dead worker and returned to the queue does not change the exit code. One that was
    taken back with no attempts left is a task that failed, and does (section 9, M4).
    **Recommendation:** keep it. It
    makes cron's own failure mail useful without making a recovered crash look like a new one.

15. **The schedule syntax.** Built: `every N` with `m`, `h` or `d`, and `daily HH:MM`. No cron
    expressions, no weekdays, no "first of the month". **Recommendation:** keep it this small
    until a schedule you want can't be written, then add one form for that (weekdays fit the
    same arithmetic). Cron itself can still start `run-due` on any pattern.
16. **The time zone of a schedule. Yours to decide.** Built: UTC, only, and said wherever a
    time is shown. Local time would need `tzdata` as a runtime dependency on Windows and a
    rule for clock changes. **Recommendation:** UTC until it annoys you in practice. If it
    does, the smallest honest step is a fixed offset per schedule (`daily 06:30 +01:00`),
    which needs no database and no dependency, and does not follow summer time.
17. **Where an interval's grid starts.** Built: at 1970-01-01 00:00 UTC, so `every 15m` is :00,
    :15, :30, :45 for everyone. The alternative is the moment the schedule was created.
    **Recommendation:** keep it. `--start-now` gives "and once right away".
18. **A schedule does not queue behind its own unfinished task.** Built. The alternative is
    one task per firing whatever happened to the last one. **Recommendation:** keep it. It is
    what stops a blocked agent from collecting a day's worth of the same task.
19. **What the two off switches mean for a schedule.** Built: a *disabled agent's* schedule
    owes one task when the agent is enabled again (like a machine that was off). A *disabled
    schedule* owes nothing when it is enabled again. **Recommendation:** keep the difference,
    and tell me if the first half surprises you: "enabling the agent runs its schedule once,
    straight away" is the part most likely to.
20. **A schedule can't be deleted.** Built, like agents: `disable` is the off switch and the
    ID is never reused. **Recommendation:** keep it until retention (decision 11) removes old
    tasks. A schedule with no tasks left could then be removed with them.
21. **How `agents work` ends.** Built: on the stop file it exits with 1 instead of waiting
    for the file to go away, and on Ctrl-C it exits with 130 even when nothing was running.
    **Recommendation:** keep both. If you ever run it under a supervisor that reads exit
    codes, 130 for a requested stop may need to be 0 there.
22. **Backoff.** Built: the wait doubles after every failed attempt, from `--retry-delay`
    (5 minutes), to at most a week, with no random part. A task taken back from a dead worker
    is queued again at once. The base delay is an option of the worker, not a setting of the
    agent. **Recommendation:** keep it, and move the delay into the agent's configuration if
    two agents ever need different ones.
23. **When a failing schedule is switched off (review of slice 2). Yours to decide.** Built:
    after **5** tasks of one schedule failed one after the other, the worker disables the
    schedule, records it and exits with 1. A person enables it again. What counts: a task
    that ended as `failed` (it used up its attempts, was handed back too often, or was
    abandoned with no attempt left). A task that completed starts the count again. One a
    person cancelled does neither. Why 5: each of those tasks was already retried as often as
    the agent allows, so five in a row is not one bad moment. It is a working week of a daily
    schedule and a good hour of `every 15m`, and it bounds what a broken schedule can spend
    to five tasks' limits after its last success. Options: (a) 5, fixed (built); (b) 3, which
    stops sooner and would switch off an hourly schedule over a two-hour provider outage; (c)
    a number per schedule (`--max-failures`), which is one more thing to confirm and store;
    (d) a time instead of a count ("failing for a day"), which treats `every 1m` and `daily`
    alike but needs a second clock rule; (e) never, and only report. **Recommendation:** (a)
    now. The weak spot is a short period: an outage of 75 minutes switches off an
    `every 15m` schedule, and someone has to enable it. If that bites, (c) is the next step,
    not a larger constant.

24. **May a trigger pass anything of the ended task on? Yours to decide.** Built: nothing.
    The follow-up's objective is the fixed text a person stored. Options: (a) nothing
    (built); (b) the ended task's answer, opt-in per trigger, as delimited untrusted
    reference data after the objective (as v0.3 does with retrieved knowledge), cleaned of
    secrets and cut to a size; (c) placeholders in the objective. **Recommendation:** (a) for
    v0.5, and never (c). (b) is real delegation and belongs to v0.6 with its rules (whose
    budget, who authorized it). Until then an agent that needs another's result reads it with
    a tool, under its own policy.
25. **The bounds of a chain. Yours to decide.** Built as constants: 3 follow-ups deep, 10
    follow-ups per chain, 4 enabled triggers per source agent, one task per trigger and
    source task. Why these: the pipelines this is for are two or three steps (collect,
    check, report), so 3 covers them and a loop of two agents ends after two rounds. 4
    triggers three levels deep would be 84 tasks, so the size bound of 10 is the one that
    holds a fan-out, and it is a number a person can still read in `agents tasks`. Options:
    larger constants, or a setting per workspace. **Recommendation:** keep them until a real
    pipeline needs a fourth step. A setting is one more thing a stored document can get
    wrong.
26. **A loop of triggers: refuse it, or bound it?** Built: an agent can't trigger itself, a
    loop across agents can be stored, ends at the depth bound, and makes the start that met
    the bound exit with 1. Options: (a) as built; (b) refuse a cycle at `trigger add`; (c)
    allow it and warn in the preview. **Recommendation:** (a), and (c) as a small follow-up:
    the preview could say "this closes a loop: check -> report -> check". Not built.
27. **A trigger whose target agent is disabled.** Built: skipped, recorded, said, not an
    error, and nothing is owed later. The schedule rule (decision 19) is the opposite for a
    disabled agent. **Recommendation:** keep the difference. A schedule is about time, and
    time was missed. A trigger is about one ending, and replaying old endings when an agent
    is enabled would start work nobody is thinking of any more.
28. **What the stored log holds. Yours to decide.** Built: content. The objective, tool
    arguments, tool results, the answer and error messages, cleaned of every secret the
    broker and the harness know. Options: (a) content (built); (b) types, times and numbers
    only, no text; (c) content only for agents that ask for it. **Recommendation:** (a).
    "What did the tool say" is the question the log exists for, and the task's answer is
    stored already. But know what it means: the database now holds what your tools returned,
    redaction knows only the secrets it was told, and there is no prune until slice 4.
29. **Is the log's integrity worth a digest?** Built: no chain, no digest. A row can be
    changed with nothing to show it, and the views say it is not the audit record. Option: a
    SHA-256 of the run's stored rows in the `task.finished` audit record, which `audit
    verify` could check. **Recommendation:** not now. It would make pruning the log a
    verification failure unless the check knows about pruning, and the decisions of the run
    are in the audit log already.
30. **The stored answer is now cleaned of secrets (changes slice 1).** Built: a task's
    answer and error message go through the same redaction as the log before they are
    stored. A model that repeats a secret a tool leaked to it used to have that in
    `agents task`. **Recommendation:** keep it. The visible effect is `[secret removed]`
    inside an answer. `vanthor run` at a terminal is unchanged: it prints what the model
    said.
31. **Retention is now urgent.** One run's log can be a megabyte. A schedule of `every 15m`
    whose agent calls a talkative tool can write tens of megabytes a day into the one
    SQLite file, forever. **Recommendation:** make `agents prune` the first thing of slice
    4, let it remove a finished task's events before the task itself (`--events-older-than`),
    and record how many rows it removed, never their content.
32. **A log that can't be written.** Built: the run goes on, the task's outcome is recorded,
    and the start exits with 1 and names the task. **Recommendation:** keep it. The
    alternative (fail the task) would let a busy database undo finished work.
33. **A bound that was reached makes the start exit with 1.** Built for the depth and size
    bounds and for a trigger that could not be applied. **Recommendation:** keep it: a rule
    you stored did not do what it says, and cron's failure mail is how you hear of it. If a
    deliberate loop ("poll until done, at most three times") becomes a pattern, that exit
    code is noise and needs an opt-out per trigger.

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
- A workspace's queue is first in, first out, with one exception since the review: a problem
  that stops one agent's task from being *prepared* makes the worker pass over that agent for
  the rest of the start, so the other agents' tasks behind it still run. A task that fails
  while *running* does not block anything.
- A task whose attempt did nothing is tried again after `--retry-delay`, then after twice that,
  and so on, at most 8 times, each leaving a run row and two audit records. Then it is
  `failed`. A hand-back for the budget or the stop file also ends the start, so one start
  leaves at most one such pair behind.
- `cli/policy.py`'s `known_tools` lost its underscore: `agents create` uses it too.
- Nothing has been tried with a real model, with cron or with Task Scheduler. The gate test
  starts the worker as cron would (a new process, no terminal), but no schedule was installed.
- Slice 2: the database gains a table, three columns and two indexes (migration 8). A slice 1
  database is upgraded in place by the first `agents` command that writes (section 11.7).
- Slice 2: every start of the worker now opens one more write transaction (the firing step),
  whether or not anything is scheduled. It is short, and it is one more moment at which two
  workers wait for each other.
- Slice 2: a task with more than one attempt now waits longer before its third and later
  attempts than it did in slice 1. Nothing else about existing tasks changed.
- Slice 2: an agent's configuration has one more field (`one_at_a_time`). An agent stored by
  slice 1 reads back with it off, and the SHA-256 of its configuration, as the audit log
  records it from now on, is the hash of the document *with* the field. So for such an agent
  the hash in a new `task.claimed` record differs from the one in its old `agent.created`
  record although nobody changed it. Nothing compares the two yet. The check this ADR wants
  (`audit verify` against the stored agents) has to know about this when it is written, or
  slice 1 databases have to be declared disposable, which they are today: v0.5 is unreleased.
- Slice 2: a schedule's times are UTC. A person who thinks in local time has to convert, and
  the result moves by an hour against the wall clock when the clocks change.
- Slice 2: the audit log grows by one record per firing more than before (the `task.enqueued`
  a person's enqueue also writes). A schedule of `every 1m` is 1440 tasks and about 5800
  records a day, forever: retention (decision 11) matters sooner with schedules than without.
- Slice 3: the database gains two tables, four columns and two indexes (migration 9). A
  slice 2 database is upgraded in place by the first `agents` command that writes (section 11.7).
- Slice 3: every background run now writes its events to the database: a handful of short
  write transactions per run, each waiting at most a second. A run that publishes more than
  2,000 events or a million characters has a log that ends early and says so.
- Slice 3: the database now holds content it did not hold before (tool arguments and
  results). Whoever can read the file can read what the tools returned.
- Slice 3: ending a task takes one more read (the source agent's triggers) inside the write
  transaction, whether or not there are any.
- Slice 3: a stored answer can now contain `[secret removed]` where a model repeated a known
  secret. Answers stored before are not touched.
- Slice 3: `run-due` and `agents work` can now exit with 1 although every task completed:
  when a trigger chain met its bound, a trigger could not be applied, or a log was not
  stored whole. The summary names which (`trigger_notices`, `events_stored`).
- Slice 3: the summary's JSON has two more keys (`triggered`, `trigger_notices`), each task
  entry has `events_stored`, and `agents task --json` has `trigger`, `source_task`,
  `chain_root` and `chain_depth`.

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
- **A schedule is standing authority over time** (slice 2). One confirmation authorizes a task
  for as long as the schedule is enabled. What bounds it: each task has the agent's limits and
  the workspace's budget, a schedule can't queue behind its own unfinished task, the shortest
  period is a minute, and `schedule disable`, `agents disable` and the stop file each hold it.
  What does not bound it: there is no end date and no maximum number of firings. An objective
  pasted from somewhere else into `schedule add` is a prompt injection that repeats.
- **Who can store a schedule** is who can queue a task: a person at the CLI. Nothing below
  `cli/` imports the schedule store, only `cli/schedules.py` creates or changes a schedule,
  only `cli/worker.py` fires one, and one function inserts every task row
  (`tests/security/test_agent_security.py`). Someone who can edit the SQLite file can insert a
  schedule directly, without a record, exactly as they can insert an agent.
- **`agents work` is not a service.** It opens no listener, starts no process and reads no
  input. It holds the worker's environment (an API key, if a hosted provider is configured)
  in memory for as long as it runs, which `run-due` does not: that is the cost of a loop, and
  a reason to prefer cron for anything long-lived.
- **The stored event log holds content, and no secret the harness knows** (slice 3). Every
  string, key and number of an event is cleaned with the broker's redaction before it is
  stored, over every secret of the workspace and the harness's own credentials, and only then
  cut. Its limits: a secret nobody mapped is not known, a value shorter than 8 characters is
  not looked for, and a secret that a tool transforms (base64, reversed, split over two
  calls) is not recognised, exactly as in v0.4. Private data that is not a secret is stored.
- **The log proves nothing.** It has no chain and can be edited or pruned. What a run was
  allowed to do is in the audit log, which the log's views point to.
- **A stored event is untrusted text twice over**: a model or a tool chose it, and it sat in
  a file. `agents log` prints it through `render`, `terminal_safe` and the continuation
  mark, and a row that is not an event is shown as that.
- **A trigger is standing authority between agents** (slice 3). One confirmation lets every
  ending of one agent's tasks start a fixed task of another, for as long as it is enabled.
  What bounds it: the follow-up runs under the target agent's own tools, limits and budget,
  nothing a model wrote is in it, a chain is at most 3 deep and 10 tasks, and `trigger
  disable`, `agents disable` and the stop file each hold it. What does not: there is no rate
  limit beyond the source's own, and no end date.
- **What an injected prompt can do with a trigger**: make its task complete or fail, and so
  decide *whether* the fixed follow-up is queued. It can't choose the agent, the tools or a
  word of the follow-up's objective. Someone who can edit the SQLite file can insert a
  trigger without a record, as they can an agent or a schedule.
- **Only the worker that holds a task writes its log**, by the lease token. The token still
  never leaves the worker process and the database.
