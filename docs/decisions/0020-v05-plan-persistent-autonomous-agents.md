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
14. **`run-due` exits 1 when any task it ran did not complete.** A task that was *taken back*
    from a dead worker and returned to the queue does not change the exit code. One that was
    taken back with no attempts left is a task that failed, and does (section 9, M4).
    **Recommendation:** keep it. It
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
