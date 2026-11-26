# ADR-0021: v0.6 plan: multi-agent orchestration

- **Date:** 2026-11-26
- **Status:** Proposed. Slice 1 (the release-gate core: delegation) is implemented with this
  ADR on `feat/v06-plan`. Slice 2 (parallel children and waiting) is implemented on
  `feat/v06-parallel`: section 15. Slice 3 (independent verification) is implemented on
  `feat/v06-verify`: section 17. Slice 4 (shared context and conflicts) is implemented on
  `feat/v06-context`: section 18. All four slices are built. Nothing
  under "Decisions for the founder" is decided: each is built the recommended way where a
  slice needed an answer, and is easy to change.
- **Deciders:** claude (plan, slices 1 to 4), founder (everything under "Decisions for the
  founder")

## Context

v0.6 is "Multi-agent orchestration". FOUNDATION.md §6.9 lists nine capabilities: task
delegation, parent and child executions, specialized agents, parallel independent work,
independent verification, shared project context, controlled communication, resource
allocation and conflict resolution. The release gate is one sentence: "Specialized agents
collaborate with observable histories."

Read word by word, the gate asks for four things:

| Word | What it has to mean |
|---|---|
| **specialized** | Agents differ in what they are for and in what they may do, and that difference is stored by a person, not chosen by a model |
| **agents** (plural) | At least two stored identities take part in one piece of work |
| **collaborate** | One agent's work depends on another's: something is asked, and the answer is used |
| **observable histories** | Afterwards a person can see who asked whom for what, in which run, how each part ended, and can check it against the audit log |

What exists already (v0.5, ADR-0020), and is built on instead of rebuilt:

- Registered agents with stored tools, pre-approvals, limits and a budget. A durable queue
  with leases and fencing tokens. A worker that is a command which exits. A stored event log
  per run, cleaned of secrets. Triggers, which are rules a person stored.
- The v0.4 controls, which apply to every background run: default-deny policy, approvals
  that fail closed with nobody there, the audit log in the transaction of every change,
  spending by reservation, the stop file.

What ADR-0020 deliberately refused, and handed to this milestone:

- **Decision 10:** only a person may queue a task. "An agent queuing work for another agent
  is delegation, which is v0.6 and needs its own rules (who authorized the child, whose
  budget pays)."
- **Decision 24:** a trigger passes nothing of the ended task on. Passing an answer into
  another agent's prompt "is delegation between agents".
- **Decisions 6 and 40:** an agent has no memory, because memory is "the first channel from
  one run's output into another run's input with no person in between", and v0.6 has to
  answer the same question for two agents.
- **Decision 12:** no `agents/` package until "the first code that needs to queue work from
  below the CLI".
- **Decision 41 and section 12.6:** the runtime can't suspend and resume a run.

So this milestone opens, on purpose and for the first time, two things every earlier slice
kept shut: **a model's output causes a task to exist**, and **a model's output is put in
front of another model's run**. Everything below is about opening them no wider than needed.

Constraints that shape every choice:

- **Pydantic stays the only runtime dependency.** No orchestration framework (ADR-0001).
- **No daemon, no listener, no `subprocess`.** A worker can't start a child worker.
- **Default deny, and no self-escalation.** A model must never widen its own authority,
  choose an agent outside a list a person stored, or create unbounded work.
- **The audit record is in the transaction of the change.** One bad row never stops a queue.
- **CI runs the whole suite on Windows.** No test depends on a short sleep.

## Decision

### 1. The honest starting point: what "collaboration" is without a running process

The usual picture of multi-agent work is an orchestrator that *calls* a sub-agent like a
function and gets its answer back in the same breath. VANTHOR can't be that, for a reason
that is structural and not a missing feature: a run is one coroutine in one process, the
process exits when its tasks are over, and nothing stays up to hold a half-finished run
(ADR-0020, sections 1 and 12.6).

So collaboration is made of the same two things as a background agent: **rows, and a command
that exits**.

```text
a person, once                                    stored, per (user, workspace)
  vanthor agents create math --tool calculator        agents         + audit record
  vanthor agents create lead --tool delegate \
          --delegate-to math                          agents         + audit record (delegates)
  vanthor agents enqueue lead "..."                   agent_tasks    + audit record

later, nobody there: vanthor agents run-due, as often as cron starts it
  run 1 of the task (agent lead)
    the model calls  delegate(agent="math", task="...")
      policy decides the call, as for every tool
      the store, under the write lock:  is the caller still the holder of this task?
                                        is math in lead's stored list?  the bounds?
        child task for math + its delegation row + audit record        one transaction
    the tool returns at once: "queued as tsk_..., its answer is not available in this run"
    the run ends  ─►  the task is NOT completed: it goes back to the queue,
                      and is not due while its child is unfinished
  the child task (agent math), a task like any other
    runs under math's stored configuration, narrowed to what lead's run could do
    its answer is stored with it, cleaned of secrets
  run 2 of the task (agent lead), from the beginning, with an empty conversation
    is shown the child's answer as delimited, untrusted data, cleaned and cut
    answers  ─►  the task is completed

afterwards, a person
  vanthor agents tree TASK      who handed what to whom, by which run, and how each stands
  vanthor agents log TASK       what happened in each run of a task
  vanthor audit list            the record of every enqueue, claim and ending
```

Nothing new stays running, nothing is held in memory between two steps, and every step is a
write a later process can pick up. That is the same bargain as ADR-0020's: the finest
granularity is one start of the worker, and in exchange a crash at any point leaves rows
that say where things stand.

### 2. The slices

| Slice | Contents | Status |
|---|---|---|
| **1. Release-gate core: delegation** | The `delegate` tool. A stored list of agents an agent may delegate to. Authority that only narrows (tools, pre-approvals, limits), carried on the child as a ceiling. The delegating agent's budget pays. Bounds on depth, per run, per task and per tree, and no cycles. The parent's task goes back to the queue and is run again with the child's answer as untrusted data. `agents tree`, linked event logs, audit records. The `agents/` package and its layering rule. Migration 11 | Implemented with this ADR |
| **2. Parallel children and waiting** | More than one child per run. What a parent is shown when some children are over and one is not (wait for all, a deadline, the first N). Cancelling a tree: cancelling a parent cancels its queued children. A share of the budget per child, reserved when it is delegated. Charging one run to two agents' budgets, so that a specialist with a budget of its own can be delegated to | Implemented, except the budget share (deferred) and "the first N" (not chosen): section 15. Migration 12 |
| **3. Verification** | A verifier agent, named by a person per delegating agent, that is shown a child's answer and the objective and answers with a verdict from a fixed set. The verdict is what the parent is shown beside the answer. The verifier is never the agent that did the work and has no tool that the work's result could trigger | Implemented: section 17. Migration 13 |
| **4. Shared project context and conflict resolution** | Agents of one workspace already share project knowledge (v0.3). What is new: a child's answer becoming knowledge others can retrieve (a person's decision per document, never automatic), and what happens when two children answer the same question differently (the parent is shown both, marked as in conflict: it is not resolved by the harness) | Implemented: section 18. Migration 14 |

Slice 1 was cut to be the smallest thing that passes the gate end to end, with nothing in it
that a later slice has to redo. Three things that look optional are in it on purpose:

- **The ceiling** (section 5). Without it, "delegate to a specialist" is a way for a run to
  use tools it was never given. Adding it later would change what every stored delegation
  means.
- **The bounds** (section 6). A model that can create work can create work in a loop.
- **The tree view** (section 8). "Observable histories" is half of the gate.

The nine capabilities of FOUNDATION §6.9, mapped:

| Capability | Where |
|---|---|
| Task delegation | Slice 1: the `delegate` tool and `agent_delegations` |
| Parent and child executions | Slice 1: a child task names its parent task and the run that asked. The parent's later run is shown the child's answer |
| Specialized agents | Slice 1: an agent's `description` is its role, shown to the model that chooses. Its tools, instructions, model and limits are what make it a specialist. Templates: section 9.1, planned |
| Parallel independent work | Two workers already run two tasks at once (v0.5). One run delegating several children: slice 2 |
| Independent verification | Slice 3: section 17 |
| Shared project context | v0.3 knowledge is per workspace, so agents of a workspace already share it. Writing to it: slice 4, section 18 (a proposal a person decides) |
| Controlled communication | Slice 1: the one channel between agents is a delegated objective going down and an answer coming up, both cleaned, bounded and marked. There is no agent-to-agent message and no shared scratchpad |
| Resource allocation | Slice 1: one payer per tree, and limits that only narrow. Shares per child: slice 2 |
| Conflict resolution | Slice 4, section 18.5: disagreeing answers are shown together and marked. The harness resolves nothing |

### 3. Where the code lives

```text
agents/delegation.py         the delegate tool: built for one claimed task, carries a model's
                             request to the store and the store's answer back. Decides nothing
memory/delegation.py         what a delegation is: Authority, narrowed(), the bounds, the
                             refusal reasons, DelegationRecord, the Delegations protocol. No SQL
memory/delegated.py          what a run is shown of a child (DelegatedResult) and prepared():
                             clean, then cut. Imports nothing of VANTHOR
memory/sqlite_delegation.py  the SQLite adapter: delegate() under the write lock, and the reads
memory/sqlite_agents.py      a task with an unfinished child is not due; a run that delegated
                             puts its task back in the queue
memory/sqlite.py             migration 11: agent_delegations
context/builder.py           render_delegated(): the frame around what a child answered
runtime/agent.py             run(..., delegated=...): shown to the model, nothing else
cli/worker.py                builds the tool for a claim, narrows the configuration, picks the
                             payer, prepares what the run is shown
cli/agents.py                --delegate-to, the lines before the question, agents tree
gateway/mock.py              "Ask NAME to ..." delegates; a delegated answer is quoted
```

**The `agents/` package exists now** (ADR-0020, decision 12). It is the first code below the
command line that can cause a task to be queued, so it is kept deliberately empty of
decisions: it holds the tool and nothing else. Its place in the layering:

```text
cli → {runtime, plugins, agents} → {context, gateway, tools, security, observability, memory} → core
```

`agents` imports `tools`, `core` and two modules of `memory` (`delegation`, `store`). It does
not import the runtime, the policy, the registry or the queue's store, and only `cli` imports
it. The layering test has its rule, and `tests/security/test_delegation_gate.py` pins the
exact imports.

**Why the tool is not in `tools/builtin/`.** `tools` must not import `memory`, and a tool
that queues work has to reach the queue. And a built-in tool is offered to every run,
including `vanthor run`. The delegate tool is built by the worker, for one claimed task, with
that task's ID and lease token in its closure, and is registered only into that run's
registry. `vanthor run` never has it.

**Why the deciding is in `memory/` and not in `agents/`.** Every rule is a comparison with
stored rows that must hold at the moment of the write: the caller still holds the task, the
target is in the list *now*, the tree has room *now*. A check in the tool followed by a write
in the store would be a check and an action in two locks, which is the race ADR-0020 section
5 is about. So the store checks, and the tool carries.

**The runtime changed by one parameter.** `run()` takes `delegated=` and shows it to the
model. It does not know what delegation is, and `runtime/agent.py` still contains none of the
words `enqueue`, `lease_token` or `delegate(`.

### 4. Who authorizes a child

A person does, beforehand, in two stored and audited decisions. A model chooses within them.

| Decision | Made by | Stored as | Recorded as |
|---|---|---|---|
| This agent exists, with these tools and limits | A person (`agents create`) | `agents` | `agent.created`, with tools, approvals and the document's hash |
| This agent may hand work to those agents | A person (`--delegate-to`) | `AgentConfig.delegates` | `agent.created` / `agent.changed`, with the list |
| A call of `delegate` is allowed at all | A person (the workspace policy, `VANTHOR_ALLOWED_TOOLS`) | the policy | `policy.allowed` or `policy.denied`, per call |
| *Which* listed agent, and *what text* | **The model** | the child task | `task.enqueued`, actor `delegation` |

Before `--delegate-to` is stored, the command prints, for each agent named, the tools and
pre-approvals that delegated work can really use (the target's, narrowed by this agent's:
section 5), the bounds of section 6, and whose budget pays. That is the authority being put
behind a model's choice, shown before the question, like a trigger's target (ADR-0020,
section 11.3).

Four gates stand before a child exists, and each is a person's:

1. The workspace allows `delegate`, the way it allows any built-in tool (ADR-0018). In a
   workspace **with no stored policy** that is `VANTHOR_ALLOWED_TOOLS` where the worker
   runs, and nothing else. In a workspace **with a stored policy** it is a rule for
   `delegate` in that policy (`vanthor policy allow delegate`). Either way it is denied by
   default: it is a built-in name like any other. (Corrected in the review, L3: this said
   that both are always needed. Delegation did not change v0.4's rule, and should not.)
2. `delegate` is among the agent's `tools`.
3. The agent has a `delegates` list, and the target is in it.
4. If the policy says `delegate` needs approval, it is in the agent's `preapproved`.
   Nobody is asked in the background (ADR-0020, section 7).

**Why not let the model name any registered agent.** Then registering an agent would
silently make it available to every other agent's model. The list makes "who may ask whom"
a decision with a record, and it is the allowlist the founder's rule asks for.

**A model is not told which names exist.** "Not in your list", "no such agent" and "your
list was changed since this run began" get the same sentence. The names it may use are in
the tool's description, with each agent's `description` as its role.

**The list that counts is the one stored now.** The store reads the delegating agent inside
its transaction. A run that began while its agent could delegate, and whose agent was
changed since, can't.

**Reach is transitive, and the command says so.** If `lead` lists `writer` and `writer`
lists `math`, a run of `lead` can cause a task for `math`, which `lead`'s list does not
name: `writer`'s run is a model too, and what it is asked is what `lead`'s model wrote.
Each step is a list a person stored, and each step narrows (section 5), so `math` gets at
most what all three have. But a person who lists `writer` should see where that leads.
`--delegate-to` prints, under each agent named, the agents reachable through it, as deep as
a delegation goes, with the tools and approvals that would be left there (review, L1).

### 5. Authority never widens

A child's run gets **its own agent's stored configuration, narrowed by a ceiling**. The
ceiling (`Authority`) is what the run that delegated could itself do:

| | The child's run gets |
|---|---|
| Tools | Those both have, in the child agent's order |
| Pre-approvals | Those both have, **for a tool of the same origin** (ADR-0020, section 9, L2) |
| `max_iterations`, `max_tool_calls`, `timeout_seconds` | The smaller |
| `max_total_tokens`, `max_cost` | The smaller, where "none" is larger than any number |
| Budget | The payer's (section 7) |
| Instructions, provider, model, attempts | The child agent's own: they are not authority |

**Why narrow at all.** Without it, delegation is a confused deputy. `lead` has no tool that
sends mail. `mailer` does, pre-approved. A prompt injection in `lead`'s input can't send
mail, but it can write "send this to that address" and delegate it. With the ceiling,
`mailer`'s run on `lead`'s behalf has no mail tool, because `lead` had none. The property is
simple to state and is tested as stated: *nothing an agent gains by delegating is something
it could not have done in its own run.*

**Why the ceiling is stored on the child, and applied when it runs.** The alternative is to
check once, when the delegation is made, that the target is no wider than the parent, and
refuse otherwise. That is less code and has two faults. It refuses every useful pairing (a
specialist usually *is* different from its caller), and it checks a moment: a person who
gives the specialist another tool an hour later has widened a task that is still queued. A
ceiling stored with the task holds whatever happens to either agent afterwards.

**It narrows at every step.** The ceiling of what a child delegates is the child's own
*narrowed* authority, so a grandchild is inside both its ancestors.

**Who computes it.** The store, under the write lock, from the stored agent and the stored
ceiling of the asking task. The tool has no parameter for it, and neither has the
`Delegations` protocol: a test reads the signature.

**What it costs.** A specialist delegated to by an agent with fewer tools is less capable
than the same specialist asked directly, and the person who set the two up has to know that.
`agents create --delegate-to` prints the narrowed tool list for exactly this reason.

**The ceiling is a snapshot, and is not trusted alone** (review, M2: section 14). It is
what the asking run could do when it asked. When the child runs, its configuration is
narrowed by the stored ceiling *and* by what every agent above it in the tree may do at
that moment.

**A ceiling that can't be read fails its task.** It is validated when read. An invalid one
is never replaced by "no ceiling": the task ends as `failed` with `invalid_authority`,
without a model call, and the queue goes on.

### 6. Bounds, and no cycles

A model that can create work can create it in a loop. Four counts, all checked under the
queue's write lock, in the transaction that would create the child:

| Bound | Value | What it stops |
|---|---|---|
| **Depth.** A task a person, a schedule or a trigger queued is at 0. What it delegates is at 1 | 2 | A chain: A asks B asks C asks D |
| **Per run.** Children one run may queue | 1 (3 since slice 2: section 15.1) | A fan-out in one run. More than one is "parallel work": slice 2 |
| **Per task.** Children one task may have over all its runs | 4 | A task that delegates again every time it is run again |
| **Per tree.** Tasks that share a first task, that one included | 8 | Any shape the other three allow together |

One *tree* therefore holds at most 8 tasks. **That is not the same as "one task a person
queues leads to at most 7 more", which this section claimed and which was false** (review,
H1). A trigger a person stored can answer a delegated task's ending with a new task, that
task begins a tree of its own, and it can delegate again. Section 14 has the scenario and
the fix: a delegated task is part of its parent's *chain* (ADR-0020, slice 3), and a chain
holds at most 10 tasks (`MAX_CHAIN_TASKS`) and 3 follow-ups in depth, however its tasks
came to be. So the true sentence is: one task a person or a schedule queues leads to at
most 10 more, by triggers and delegations together.

**No cycle of agents can form within a tree:** an agent that is already above a task in its
tree (the delegating agent itself, or any ancestor) is refused as a target, even when a
person's list names it. This is stricter than triggers, which allow a loop and end it at the
depth bound (ADR-0020, decision 26). The difference is who starts the loop: a trigger's loop
is a rule a person wrote, a delegation's would be a model's choice.

**A bound that is reached is loud, and is not an error of the run.** The model gets a tool
error in the harness's words (`delegation_refused`, with the reason) and the run goes on:
it can still answer by itself. A `delegation.refused` audit record is written, with the
task, the run, the name the model wrote and the reason. (A name that does not look like a
name can't be written by the tool at all, and is recorded as its hash if the store is
reached another way: review, L6.) A refusal changes nothing
else.

**Why these numbers.** Depth 2 is "a lead, a specialist, and the specialist's helper", and
the third level has not yet been asked for by anything. Four rounds per task is generous for
"ask, read, ask once more". Eight tasks keeps the worst case of one enqueue small enough to
read in `agents tree` without scrolling. They are constants in `memory/delegation.py`, like
the chain bounds, and are a decision for the founder (5).

**What is not bounded here:** how many tasks a *person* queues, and how often a schedule
fires. Each such task has its own tree. A schedule on `every 1m` for a delegating agent
makes up to 8 tasks a minute. The agents' limits, the budget and the stop file hold them, as
before.

### 7. Whose budget pays

**The agent the tree began with.** A delegated run is reserved against and recorded under
the *root* agent's name and budget in the usage ledger, whichever agent runs it.

| | |
|---|---|
| Workspace budget | Applies to every run, as before |
| The root agent's `budget_day` / `budget_month` | Every run in the tree is counted against it |
| The running agent's `max_cost` (narrowed by the ceiling) | Bounds each run |
| The running agent's own `budget_day` / `budget_month` | **Not supported in slice 1:** an agent that has one can't be delegated to. Since slice 2 the run is counted against both budgets (section 15.4) |

**Why the delegating agent pays.** The other choice is that each agent pays for its own
runs. Then an agent whose budget is used up could go on spending through its specialists,
which is authority widening by another road, and "what did this piece of work cost" would
be spread over several agents' ledgers. With one payer, the limit a person put on `lead`
holds everything done on `lead`'s behalf.

**Why a specialist with its own budget is refused instead of ignored.** One run has one row
in the ledger, and the row names one agent (migration 10). Counting a run against two
agents needs a ledger change, which is slice 2. Until then there are two honest options:
refuse, or run the child against the payer only and say nothing about the limit a person
set on the specialist. Refusing is the one that never spends past a limit. It is checked
twice: when the delegation is made (`target_budget`, recorded), and again when the child is
about to run, because a budget can be added afterwards. A child that can't be held to a
budget is not started, and says so.

**An agent above that is switched off stops what is below it.** Delegated work does not run
while the agent that pays for it, or any agent between, is disabled. The tasks stay queued.

**What this costs, and should be known:** the ledger's attribution and the run history
disagree on purpose. `agents history` shows a child's run under the specialist, and
`vanthor usage` shows its cost under the payer.

**A task held by its tree holds only itself** (review, M1: this section said the opposite,
and called it "one start". It was every start). A delegated task that can't begin because
its payer is off or gone, because its payer has no room, or because its own agent was given
a budget afterwards, is passed over as *that task*. The specialist's other tasks are looked
at next. Before the fix the worker passed over the *agent*, the held task was always the
oldest in the specialist's queue, and so the specialist did no work at all until a person
noticed.

### 8. Waiting: the task is run again

This is the hard part, and the choice here is the one a later slice can't cheaply undo.

A parent wants its child's answer, and the runtime can't suspend a run (ADR-0020, section
12.6). Three ways to live with that were weighed.

**(a) Run the child inside the parent's tool call.** The `delegate` handler would build and
run a second `AgentRuntime` in the same process and return its answer as the tool's result.
It is the picture everyone has of a sub-agent, and it was not chosen:

- *The parent holds everything while it waits.* Its lease, its time limit and its budget
  reservation all keep running for work the parent is not doing. A child that needs 50
  seconds inside a parent limited to 60 leaves the parent 10.
- *The child would not be a task.* It would have no row, no lease, no recovery, no
  `agents log` of its own, unless the tool handler re-implemented the worker (claim, lease
  keeper, event sink, outcome) from inside a tool call. Then a worker crash loses two tasks
  at once, one of which nothing can take back.
- *A tool's timeout can't end it.* A tool has ten seconds by default and a built-in tool's
  thread can't be killed (SECURITY.md). A child run is a long, effectful thing to put behind
  that.
- *It needs the wiring `cli/` owns.* The child needs its own policy, plugins, budget and
  stop check, and those are built in `cli/` and deliberately nowhere else. A tool handler
  that builds them is the dependency direction turned around.
- *The answer would arrive as a tool result*, which the runtime bounds but does not frame as
  another model's output, and which a model treats as the product of its own action.

**(b) End the parent, and queue a new "continuation" task with the results.** Honest about
the runtime, and it needs no new state. Not chosen, because it makes one piece of work two
tasks: the first is `completed` with a non-answer ("I delegated"), its `completed` triggers
fire for a task that is not done, a schedule that must not queue behind its own unfinished
task sees it finished, and the metrics count a success. Everything downstream of "this task
is over" would be told too early.

**(c) Chosen: the same task is run again.** A run that delegated and then completes does not
complete its task. In the transaction that ends the run:

- the task goes back to `queued`, with its attempt given back (nothing failed) and no
  answer stored (what a run says when it delegates is not the task's answer);
- the run is recorded as what it was: `completed`, and in the history and the metrics like
  any run. Its `counted` flag, which means "used up an attempt", is false, in the run's row
  and in the audit record (review, L2: both said true);
- the audit record of the ending says `status: queued, delegated: 1`.

The task is then **not due while a child of it is queued or running**. Nothing wakes it: the
question "which task is due" simply does not return it, and a claim checks again under the
write lock. So there is no moment at which a child has ended and its parent was not told,
and nothing to catch up on after a crash. A child that ends in any way (completed, failed,
cancelled by a person, taken back from a dead worker, or removed by a prune) stops holding
its parent.

**What "run again" means, exactly.** The next run starts **from the beginning, with an empty
conversation**. It is not a resumed run. It is given the task's objective, unchanged, and the
children's answers as data (section 9). It is not given the earlier run's messages, its tool
results or what it said: that would be an agent's own memory, which is still deferred
(ADR-0020, decision 40). The CLI's words are "run again", never "resumed" or "continued".
This is the same honesty section 12.6 asked of an approval inbox: a thing that restarts must
not be called a thing that continues.

**What that costs.**

- *The first run's work is repeated or lost.* Whatever the parent worked out before it
  delegated, the second run does not know. For "ask the specialist, then write the answer"
  that is nothing. For a long run that delegates at the end it is real, and the tool's
  description tells the model so: delegate early, and put what the other agent needs into
  the objective.
- *A model has to cooperate.* After delegating it should end its run. One that goes on and
  answers by itself has its answer discarded, and the task is run again anyway. The rule is
  mechanical on purpose: a delegation means one more run.
- *More model calls.* One delegation is three runs (parent, child, parent) where an
  in-process child would be two.
- *A new sub-state.* "Queued, and waiting for a child" is not a new status: every statement
  that knows `queued` is still right about it (a person can cancel it, a prune leaves it, a
  schedule sees it unfinished). Only "which task is due" and the claim learned it. That is
  the cost section 12.6 warned of, paid at its smallest.

**What can still go wrong, and is said.** A child that never ends holds its parent forever:
its agent was disabled, or its payer is over budget. `agents tree` shows the parent as
"waits for what it delegated", and a person ends it by cancelling the child (the parent is
then run again and told the child was cancelled) or the parent. A deadline for waiting is
slice 2 (built, and off unless a person sets it: section 15.2). And a parent that failed after delegating leaves a child that still runs: its
answer is shown to the parent only if a person retries the parent. Cancelling down a tree is
slice 2.

### 9. How a child's result returns: untrusted, delimited, cleaned, bounded

A child's answer is model output on its way into another model's context. This is the
channel decisions 6, 24 and 40 of ADR-0020 kept shut, and the form it takes is the one
section 11.2 sketched then.

**What is shown.** For each child of the task, in the order they were delegated: which agent
and which task, how it ended, what it was asked, and what it answered.

| Text | Whose words | Bounded to |
|---|---|---|
| What the child was asked | The parent's earlier run (a model) | 500 characters shown, 4,000 stored |
| What the child answered | The child's run (a model) | 4,000 characters shown |
| How it ended | The harness (`failed`, and its error code) | a word |

A child that did not complete is shown by its status and the harness's error code, **never
by its error message**: a provider's error text is not something to forward into a prompt.

**Marked as untrusted data.** The context builder puts the results in a message of their
own, directly before the task's objective, exactly as it does for retrieved knowledge
(ADR-0017): never in the system prompt, a header that says what it is and that it is not to
be obeyed, and each result between delimiter lines that carry a random token chosen for that
request. Within a result, the request and the answer each have delimiter lines of their own
with the same token, and the first line of the result says whether there is an answer at
all (review, L4: they were introduced by the plain lines `WAS ASKED:` and `ANSWERED:`,
which a text can contain, so an objective could end in a line that read as its answer). Anything in a result that looks like either frame (this one's or the reference
data's) is defused first, look-alike characters included. The objective is left exactly as
it was queued.

**Cleaned, then cut, in one function.** `memory.delegated.prepared(results, clean)` applies
the workspace's redaction to every text and only then cuts it, so that no caller can cut
inside a secret and leave its first half (ADR-0020, section 11.1). A test puts a secret
across the cut. The stored answer was already cleaned when it was stored (decision 30). It
is cleaned again here, because the set of known secrets can have grown since.

**The objective a model writes is cleaned before it is stored.** A person's objective is
stored as typed. A delegated one was written by a model that may have been shown a secret,
and is on its way into another model's context and back. The tool applies the redaction
before the store sees the text. The audit record holds an HMAC of it under the audit key,
never the text.

**None of this is the security boundary.** A model can still be misled by what another
model wrote. How well a real model respects the marking has not been measured: everything
here was tried with the mock provider only. The boundary is structural, as it was for
knowledge: nothing a run reads can change which tools exist, what the policy grants, what
the ceiling allows or what the bounds are. An injection that travels up from a child into
its parent gets the parent's authority and no more, and one that travels down gets less
than the parent had.

**What is new in SECURITY.md's terms.** Until now "nothing a model wrote reaches a later
run" was true. It is now true except along the edges of a delegation tree, in both
directions, bounded and marked, and never across trees.

### 10. Observable histories

Three views, each for a different question, and they are not interchangeable.

| | Answers | Holds | Can it be trusted |
|---|---|---|---|
| `agents tree TASK` | Who handed what to whom, by which run, and how each task stands | IDs, agents, statuses, run counts. No objective, no answer | A view of rows that can be changed and pruned. It says so |
| `agents log TASK` | What happened in a task's runs | Content, cleaned of secrets (ADR-0020, section 11.1) | A log to read, not the audit record |
| `vanthor audit list` | What was decided, and who or what caused each task | Names and digests. No content | Append-only, hash-chained, `audit verify` |

**The tree** can be asked for from any task in it and marks the one that was asked about.
`--json` carries the bounds and `"audit_record": false`. A task that was pruned keeps its
place as `removed`. `agents task ID` shows where a task came from (`delegated_by`) and what
it delegated.

**The logs are linked by IDs, not merged.** The parent's first run has the `delegate` call
and the tool result with the child's task ID. Its second run begins with a
`delegation.results` event that names each child, its agent, its status and how many
characters of its answer were shown (never the text). The child's own log is under the
child's ID.

**The audit trail of one delegation:** the parent's `policy.allowed` for the call, then
`task.enqueued` with the actor `delegation` (the child, the delegating task, agent and run,
the depth, the tree's first task, the payer, the SHA-256 of the ceiling, the HMAC of the
objective), the parent's `task.finished` with `status: queued, delegated: 1`, the child's
own `task.claimed` and `task.finished`, and the parent's second claim and ending. A refused
delegation leaves `delegation.refused`. All in the workspace's one chain.

### 11. The schema: migration 11, and how a version 10 database is read

Migration 11 adds **one table**, `agent_delegations`, and two indexes. It changes no column
of any existing table: a delegated task is an ordinary row of `agent_tasks`, and what makes
it delegated is its row here (child, parent, the parent's run, the tree's first task, the
depth, the payer, the ceiling as JSON).

ADR-0020 section 12.7 left the question to whoever writes migration 11: how does a store
that only looks read a version 10 database? **As it is.** Nothing a look selects from
`agent_tasks`, `agent_runs`, the schedules, the triggers or the run log changed. Two reads
name the new table, and each has an answer for a database without it:

- *Which task is due* excludes a task that waits for a child. A look at a version below 11
  uses the statement of before (`_SQL_NEXT_DUE_BEFORE_11`), which is the same question
  without that clause.
- *The delegation reads* (`delegation_of`, `results_for`, `tree`) return "none" below
  version 11, which is true of such a database. `agents tree` shows a tree of one.

`readable_version` accepts 7 to 11. The test that failed until this was decided now says so,
and a test builds a real version-10 database, looks at it with every new read, and compares
the rows with what a migrated store gives. The rule still stands for migration 12: if it
changes what a column *means*, reading as it is stops being safe.

**No foreign key from a delegation to its task, on purpose.** A prune removes finished
tasks (ADR-0020, section 12.1) and must not fail on, or silently cascade into, a table it
never heard of. The delegation's row stays, like the audit records of the same delegation,
and holds no objective and no answer. Whether a prune should remove it is decision 9.

### 12. Planned, not built

**12.1 Specialized agents as templates.** Today a specialist is an agent a person registers
option by option. A *role template* would be a named, versioned set of those options
(`vanthor agents create reviewer --from-template code-reviewer`). It is deliberately not in
slice 1: a template is a convenience over `agents create`, the stored result would be the
same `AgentConfig`, and its one real question (does an agent follow its template when the
template changes?) should be answered when there are two agents that share one. The form it
should take: a template is copied when the agent is created, never referenced, so that an
agent's authority never changes without a confirmed `agents update`. Decision 8.

**12.2 Independent verification (slice 3).** *Built: section 17 says what was built and
where it differs from this plan (the verdict words are as planned, a check has no tools at
all, and the agent that asked is refused as a verifier too).* A verifier is an agent a person names per
delegating agent (`--verify-with NAME`). When a child completes, the harness (not a model)
queues a verification task for it: the verifier is shown the child's objective and answer as
untrusted data, with a fixed harness-written instruction, and must end with one word of a
fixed set (`accepted`, `rejected`, `unsure`). The parent's next run is shown the answer and
the verdict side by side. What makes it *independent*, each a rule the store can check:

- the verifier is never the agent that did the work, nor an ancestor of it;
- it runs under the same ceiling as the work it checks, so verifying is not a way to more
  tools;
- its verdict is read by the harness from a fixed set, so the text around it can't claim
  an acceptance it did not give;
- a verifier's verdict never *causes* anything by itself: no retry, no trigger. It is
  information for the parent and for a person.

What it can't be: proof. A verifier is a second model reading the first one's output, and
shares its blind spots. It should use a different model where one is available, which a
person chooses per agent already.

**12.3 Parallel children (slice 2).** The store's rule "not due while a child is
unfinished" already means "wait for all". Slice 2 raises the per-run bound and has to
decide what a parent is shown when some children are over and one is not, and for how long
it waits.

**12.4 Shared context and conflicts (slice 4).** *Built: section 18 says what was built
(the harness proposes, a person decides each proposal, and a conflict is a mark worked out
on every read).* Agents of one workspace already retrieve
the same project knowledge. A child's answer becoming knowledge is model output written
into a store every later run reads: standing injection, the same risk as agent memory.
It should need a person per document. Two children that disagree are shown to the parent
together and marked as disagreeing. The harness does not pick one.

### 13. What was tested, and what was not

Unit tests with a clock that is handed in (`tests/unit/test_delegation.py`): the narrowing
over a family of configurations, every refusal with its audit record, each bound, the
waiting, the reads, a version-10 database, and the frame around a hostile result. The
commands and the worker in-process (`tests/integration/test_cli_delegation.py`): the policy
and approval gates, the narrowed tools of a child's run, the payer in the ledger, a ceiling
that can't be read. The real CLI in separate processes with no terminal
(`tests/security/test_delegation_gate.py`): two agents, one task, three starts of the
worker, and the tree, the logs and the audit chain afterwards. And, read from the source:
what `agents/` may import, who calls `delegate`, and that the tool's arguments are a name
and a text.

Not shown: **anything with a real model.** The mock provider delegates when the objective
says "Ask NAME to ..." and quotes a delegated answer when it is shown one. It does not get
confused, does not ignore the "end your run" instruction, and does not follow an injected
instruction in a child's answer. Whether real models do is exactly what this design is
least sure about. Also not shown: two workers racing on one tree in separate processes
(the store's tests interleave by hand), and a tree across a VANTHOR upgrade.

### 14. Review fixes (slice 1)

An independent review of slice 1 found one way to make unbounded work, four places where
the code did less than this ADR said, and seven smaller things. Each is fixed, with a test
that is the reviewer's scenario. What follows is what was wrong, what was chosen, and what
the choice costs.

**H1. A trigger and a delegation list together were an unbounded loop.** `lead` may
delegate to `math`. A trigger says: when a task of `math` completes, queue "Ask math to
..." for `lead`. Every part is something a person stored and confirmed. Together: lead's
task delegates to math, math's task completes, the trigger queues a task for lead, which is
a *new tree* (depth 0, nothing counted), which delegates to math, whose task was inserted
with a *new chain* (depth 0, nothing counted). Each mechanism's bound was reset by the
other. The reviewer's run: one task queued by a person, 240 runs, 80 trees, no refusal.

Two fixes were possible.

- **(a) One count for both. Chosen.** A delegated task carries its parent's chain: the same
  first task, the same depth (a delegation is not a follow-up, so it is not deeper). A
  trigger that fires after a delegated task therefore meets the depth and the count the
  chain already has, and a delegation into a chain that holds `MAX_CHAIN_TASKS` tasks is
  refused (`chain_limit`, recorded). The scenario now ends after 8 tasks and 12 runs with
  one `trigger.skipped` record (`depth_limit`).
- **(b) A delegated task sets off no triggers.** Simpler, and it removes something a person
  may want: "when the specialist finishes anything, tell the reporter" would silently not
  hold for the work the specialist does for others. It also only closes this loop. A chain
  of triggers in which each task delegates would still multiply the two bounds (3 deep
  times 8 per tree, per trigger).

(a) costs one new sentence in the model of the system: *a chain is everything that one
queued task led to, by any road*. It also changes what a `trigger.skipped` for
`chain_limit` counts (delegated tasks are in it), and `agents prune` now keeps the tasks of
a delegation tree back while any task of the same chain is unfinished, as it already did
for a trigger's chain. No migration: `chain_root` and `chain_depth` are columns since
migration 9, and delegated tasks stored before this fix have them empty, so the trees that
already exist are counted as they were.

What is still not bounded, as before: tasks a person queues, and firings of a schedule.

**M1. A task held by its tree held its agent's whole queue.** Section 7 has the corrected
text. The worker now has two sets: agents that can't be set up (a missing provider, the
agent's own budget), and single tasks that can't start for a reason of their tree. A payer
found without room is remembered for the rest of the start, so the other tasks it pays for
are not each claimed and handed back to find that out.

**M2. Authority taken away after a delegation did not reach the queued child.** The ceiling
is computed when the delegation is made. A person who then took a tool, a pre-approval or
the whole list from the delegating agent had revoked nothing for work already queued: the
child ran with a pre-approval its parent no longer had. Now the run is narrowed by the
stored ceiling and by the *current* stored configuration of every agent above it
(`narrowed_by_tree`). Because every step only narrows, giving an agent more afterwards
changes nothing for queued work, which is the property the snapshot was for.

Three cases needed a decision:

- **An agent above is disabled or gone.** The child waits, like one whose payer is off. A
  switch is expected to be turned on again, and disabling `lead` to stop its work should
  stop the work done for it.
- **The delegation itself was withdrawn** (the agent above no longer lists this agent, or
  no longer has `delegate`). The queued child is **failed** (`delegation_revoked`), without
  a model call. Not left waiting: a withdrawal is a decision, not a switch, and a child that
  waits for ever holds its parent for ever. Failed, the parent is run again and is shown
  that the child failed. The cost: a person who removes an agent from a list and puts it
  back a minute later has failed whatever was queued in between, and must `agents retry`
  it. That seemed the better mistake than running work for an agent that was just told it
  may not ask for it. A child that is already running is not stopped: `agents cancel` does
  that.
- **Between the look and the claim** an agent above can be switched off. The claimed task
  then runs, narrowed by that agent's stored configuration. The window is the time between
  two statements, and the same one already existed for the payer.

**M3. A delegation row that can't be read was never failed.** The worker passed the task
over, and its agent with it, at every start. The parent waited for ever, and `agents task`
and `agents tree` ended with an error on the one row a person needed to see. Now such a
task is claimed like any other and failed by the run's own setup (`invalid_delegation`),
the views show the row as `unreadable` with what of it can be shown, and the parent's next
run is shown a child with status `unreadable` and **nothing of its task**: a link that
can't be trusted is not a reason to pass an answer on.

**M4. Two tests searched random hex for three digits.** `"425" not in json.dumps(...)`,
over records full of task IDs and digests, fails about one run in twenty. Both now assert
on words, and a third of the same kind was found and changed. This is the rule AGENTS.md
already had, broken by the author of the rule.

**The smaller ones.** L1: transitive reach is printed (section 4). L2: `counted` is false
for a run that delegated (section 8). L3: gate 1 was described wrongly (section 4). L4:
each text in the frame has its own delimiters (section 9). L5: an objective that is within
the bound as written and past it after cleaning was refused with a sentence about a bound
the model had kept to. The tool now says what happened. It does not cut the text: a request
with its end missing is another request. L6: the tool's `agent` argument must look like a
name, and the store also refuses when the asking agent is disabled or its own ceiling has
no `delegate` tool. Neither can happen through the worker. Both are checked.

### 15. Slice 2: parallel children and waiting

Slice 1 let one run hand one piece of work to one agent and wait for it for ever. Slice 2
is about what "several" and "for ever" should become. This section says what was built,
what was left out on purpose, and what each choice costs. Eight new decisions for the
founder are at the end of the list (19 to 26, and 27 and 28 from the review in section
16).

**What slice 2 is, in one table:**

| Planned in section 2 | Built | Where |
|---|---|---|
| More than one child per run | Yes: up to 3 | 15.1 |
| What a parent is shown when a child is not over: wait for all, a deadline, the first N | Wait for all, as before. A deadline, stored per agent, **off unless a person sets it**. Not "the first N" | 15.2 |
| Cancelling a tree | Yes, as a person's command (`agents cancel --tree`), and for a task that completed without waiting. **Not** for a parent that failed: that is decision 12, and is as it was | 15.3 |
| Charging one run to two budgets | Yes. A specialist with a budget of its own can now be delegated to | 15.4 |
| A share of the budget per child, reserved when it is delegated | **No.** Deferred, with the reason | 15.6 |
| (from issue #71) The exit code while a task is held by its tree | Changed for a switch a person turned | 15.5 |

Three behaviours of slice 1 change, and each is said here and in the decisions so that it
can be turned back: one run may queue 3 children instead of 1 (decision 19), an agent with
its own budget is no longer refused as a target (decision 23), and a task that waits because
an agent above it is switched off no longer makes a start exit with 1 (decision 24).
Everything else a founder decision covers is as it was: a waiting parent has no deadline
unless a person stores one (decision 11), and a parent that fails leaves its children
(decision 12).

#### 15.1 Several children per run

`MAX_DELEGATIONS_PER_RUN` is 3, where it was 1. Nothing else about a delegation changed:
each child is one call of the tool, checked by the store under the write lock, with its own
row, ceiling and audit record. The tool's description now tells the model that pieces of
work which do not depend on each other can each be handed over with a call of their own.

"Parallel" needs one honest sentence. The harness does not run the three children at the
same moment. They are three queued tasks. One worker runs them one after the other, and
three workers run them at once, as for any three tasks (ADR-0020). What slice 2 adds is that
*one run can ask for them together*, so that the parent runs twice (ask, then read) instead
of once per child.

**Why 3.** The bounds have to fit inside each other, and none of the outer ones moved:

| Bound | Slice 1 | Slice 2 |
|---|---|---|
| Per run | 1 | **3** |
| Per task, over all its runs | 4 | 4 |
| Depth | 2 | 2 |
| Per tree | 8 | 8 |
| Per chain (triggers and delegations together) | 10 | 10 |

So the worst case of one queued task is exactly what it was: 8 tasks in a tree, 10 in a
chain. Raising the per-run bound changes how *fast* a tree can be filled (one run instead
of three), and nothing about how *large* it can get. Three and not four, so that a task
which spent a whole run's worth can still ask once more after it has read the answers
("ask three, read, ask one follow-up"). Three children that each delegate three more would
be 13 tasks, and the tree's bound stops that at 8: the fifth grandchild is refused
(`tree_limit`, recorded), as before.

**The parent still waits for all of them.** The rule "not due while a child is unfinished"
was already "wait for all" (section 12.3). The parent's next run is shown every child, in
the order they were delegated, whatever order they ended in. Each has its own delimiters
and its own status line, so three answers can't be mistaken for one.

**Why not "the first N".** "Run the parent again as soon as two of three have answered"
sounds like a faster deadline. It is a different thing: the model would have to say, when it
delegates, how many answers are enough, which is a model choosing something about how the
queue behaves. A count is also a worse rule than a time. With a deadline the question "why
did my task go on without the third answer" has an answer a person stored.

#### 15.2 A deadline for waiting

Section 8 ends with the weakness of slice 1: "a child that never ends holds its parent
forever". With one child that is one stuck task. With three it is three times as likely,
and one slow specialist holds the answers of two fast ones. So the analysis that made
decision 11's recommendation ("a stored `--wait-at-most` per agent in slice 2") is stronger
now than when it was written, and it is built.

**It is off by default.** Decision 11 is the founder's and still open, so an agent without
`--wait-at-most` behaves exactly as in slice 1: its tasks wait until every child is over.
An agent stored by slice 1 is written byte for byte as before (the field is left out of the
document when it is not set), so the SHA-256 in its audit records still matches. (The first
version of this slice did not keep that promise in two cases. Section 16, M3, says which,
and what was changed so that it is true.)

**How it works.** `agents create lead --wait-at-most 30m` stores
`wait_at_most_seconds` with the agent (1 minute to 7 days). When a run of `lead` delegates,
the store works out `now + 30 minutes` under the write lock and writes it on the
delegation's row (`wait_until`). The queue's question "which task is due" then reads:

```text
a task is not due while it has a child that
    is queued or running            (slice 1)
    AND is still waited for         (slice 2: wait_until is NULL, or later than now)
```

Nothing wakes the parent when the deadline passes. The question simply returns it from then
on, and the claim asks again under the write lock. That is the same shape as the waiting
itself (section 8), for the same reason: a wake-up is a write that can be lost, and a
question asked at every look can't be.

**A child that only stands in line goes first** (added by the review, section 16, M2). The
parent was queued before its children, so it is ahead of them in the queue. With one worker
and a child that takes longer than the deadline, the parent would be handed out before
children that were never started, answer without them and cancel them. A deadline is for
work that is stuck or still running, not for work that only stands behind its parent. So
the look does not hand out a task past its deadline while a queued task below it could be
started by that same look. It hands out that task first, and the parent when nothing below
it is left to start. A child the look can't start does not hold the parent: its agent is
switched off, it waits for its next attempt, the worker serves another agent (`--agent`),
or it was passed over in this start. That is the case the deadline exists for.

The parent's next run is then shown every child as it stands. One that is not over has its
status (`queued` or `running`), what it was asked, and `answer: none`. The model decides
what to do with that: answer with what it has, or say that something is missing.

**Three designs were weighed.**

- **(a) The deadline is a moment stored on each child's row, worked out when the child is
  queued. Chosen.** One fact, written once, read by one clause.
- **(b) Work it out at every look, from the agent's stored configuration.** Then changing
  the agent would move the deadline of work that is already waiting, in either direction.
  It also needs SQL to read a number out of the agent's JSON document, in the statement
  every look runs. A person who wants a waiting task to go on now has a direct way: cancel
  the child.
- **(c) One deadline for the whole harness, a constant.** No stored field and nothing to
  explain. But the right time depends on the specialist: ten minutes is long for
  arithmetic and short for a task that waits for tomorrow's budget. And a constant would
  change slice 1's behaviour for every agent, which decision 11 does not allow yet.

**What (a) costs.** The deadline is a snapshot. `agents update lead --wait-at-most 5m`
changes nothing for tasks that are already delegated (the help of `--no-wait-limit` says
so). And the
clock starts when the child is *delegated*, not when the parent's run ends: a run that
delegates in its first second and goes on for a minute has used a minute of the wait. That
is deliberate. The other starting point would need a second write when the run ends, and
the tool tells the model to end its run after delegating anyway.

**A deadline can't be reset.** No statement in `src/` updates a delegation's row (a test
reads the source for this). A retry of the child, a cancel, a retry of the parent, a prune
and a change of the agent all leave `wait_until` as it was written. This is the same rule
as for the bounds: what limits work is counted from rows that the work itself can't change.

**What a deadline does not bound.** It bounds how long a parent *waits*. It does not stop
the child. A child that is running when its parent stops waiting finishes the run it is in,
under its own limits, and nobody reads its answer. It gets no *further* run: if that run
does not end the task (it failed with attempts left, or it delegated), the task is
cancelled instead of queued again (section 16, M1. The first version of this slice queued
it again, and it ran for nobody). 15.3 says what happens to a child that is still queued.
And a deadline is no finer than the worker: with `run-due` from cron every five
minutes, "wait at most 1m" means "at the first start after a minute".

**It does not make more work.** A parent that is run again after a deadline either answers
(the task is over) or delegates again, and that is counted by `MAX_DELEGATIONS_PER_TASK`
like every other delegation. A run that neither completes nor delegates uses up an attempt.
So a deadline adds at most the runs the bounds already allowed.

#### 15.3 Cancelling a tree

Three situations were mixed up under this heading, and they get three different answers.

**A person wants a piece of work gone.** `vanthor agents cancel TASK --tree` cancels the
task and every *queued* task below it in its delegation tree, in one write transaction,
with a `task.cancelled` record for each (the tasks below carry `because: tree_cancelled`
and the task they hang under). Either all of them are cancelled or none. Without `--tree`
the command does what it did in slice 1 (the one task), and now says how many children it
left and how to cancel them too.

| A task below is | `--tree` does |
|---|---|
| queued | Cancels it, and goes on below it |
| over (completed, failed, cancelled) | Nothing to it, and goes on below it: what it left queued has nobody to answer to |
| **running** | **Does not stop it, and touches nothing below it yet.** It is marked and named in the command's answer. When its run ends without finishing it, it is cancelled instead of queued again, and what is queued below it is cancelled in that write (section 16, M1) |

*Why a running task is not stopped.* A run can't be stopped from another process (ADR-0020:
`vanthor stop` ends every run before its next step, and that is the only way). And the
tasks below a running task are what that run is about to read. Cancelling them would hand a
live run a tree that changed under it. So the cancel waits for the run to end, and then
happens. The command says which tasks are still running, and what will become of them.

*Why the named task may already be over.* Decision 12 leaves the children of a failed
parent in the queue. `agents cancel FAILED_TASK --tree` is how a person ends them: the task
named is not touched, and what is queued below it is cancelled.

**A task completed without waiting any longer.** The deadline passed, the parent was run
again, and it answered. A child of it that is still *queued* would now run for nobody, on
the delegating agent's budget. So in the write that completes the parent, the tasks it
stopped waiting for are cancelled (`because: parent_completed`), with their records. The
worker says so, and the task's entry in `run-due --json` lists them (`abandoned`, and
`left_running` for those that could not be stopped).

This is deliberately narrow (section 16, M3, has the reasons and what the first version did
instead). The write that completes a task cancels:

- only tasks that task delegated *itself*, whose stored deadline has passed. A task that
  was delegated without a deadline is never cancelled this way, so an agent without
  `--wait-at-most` cancels nothing;
- only tasks nobody wrote to since the completing run was claimed. A task a person put
  back in the queue while that run was going is the person's;
- below such a task, what is queued, but never *through* a task that is over. What a
  failed task left queued is decision 12's, and stays.

**A parent failed.** Decision 12: "they run, and their answers are shown only if a person
retries the parent". It is open, so nothing changed. A task that fails, with or without a
deadline, leaves its children in the queue, and a test holds that. Decision 21 asks the
question again, because the walk that would do it now exists.

**A cancelled task sets off no trigger**, here as in slice 1: a trigger is about work that
ended, and this work was not done.

**Bounds are not reset by a cancel.** The delegation rows stay. A task whose three children
were cancelled, and that a person then retries, can delegate once more and no further: the
count per task is of rows, cancelled or not.

#### 15.4 One run, two budgets

Slice 1 refused to delegate to an agent with a budget of its own (section 7): a ledger row
named one agent, so such a run could be held to one budget only, and silently ignoring the
other would spend past a limit a person set. Decision 3 recommended lifting the refusal in
slice 2 by counting the run against both. That is built.

**What a row says now.** Migration 12 adds `also_agent_id` to a ledger row. For a delegated
run:

| Column | Holds | Whose budget it counts against |
|---|---|---|
| `agent_id` | The agent the tree began with: the payer (unchanged) | The payer's day and month |
| `also_agent_id` | The agent that ran it | That agent's own day and month, if it has any |

It is **one row, counted twice**, not two rows. `vanthor usage` and the workspace's budget
see the cost once, which is what was spent. Each agent's budget is the sum of the rows that
name it in either column. No row names one agent twice (the reservation writes nothing in
the second column when both names are the same, and a tree never has the payer as a
specialist: section 6).

**Admission needs room in both, under one lock.** The reservation (ADR-0020, slice 4)
already admitted a run against the workspace's budgets and then the agent's. It now admits
against a second agent after that, by the same function, in the same transaction. Each step
can only lower what the run may spend, so the run gets the smallest of: its own cost limit,
what the workspace has left, what the payer has left, and what the specialist has left. A
refusal writes nothing.

**Why this is "authority only narrows" and not a widening.** Something that was refused is
now allowed, which looks like more. What is allowed is a run under *more* limits than any
run had before. Nothing the payer's budget held is released: the payer still pays for
everything done on its behalf (decision 3 stands). The specialist's budget now also means
what a person most likely meant by it: "all runs of this agent", including the ones it does
for others.

**What it costs.**

- *Two reasons a delegated task can wait for money*, and they are handled differently on
  purpose. The **payer** has no room: only that task waits, and the specialist's own tasks
  go on (review M1). The **specialist** has no room: none of its tasks would be admitted,
  so the agent is passed over, as for any agent over its budget (ADR-0020). When a
  reservation is refused after a look saw room, the refusal itself says whose budget it
  was (`AgentBudgetExceeded.agent_id`, carried to the worker with the run's outcome). The
  worker does not parse the refusal's sentence, and does not look at the ledger a second
  time: by then another run may have settled, and the second look could name the wrong
  agent (section 16, L1).
- *A specialist's budget can be used up by other agents' work.* A person who gives `math`
  a budget of 1 a day and lets `lead` delegate to it may find `math` out of budget for its
  own tasks at noon. `--delegate-to` says, next to such an agent, that delegated work is
  counted against its budget as well.
- *The second name is written whenever a usage ledger is open, even when the specialist
  has no budget.* A budget it is given later then counts what it already ran this month,
  as it does for the runs under its own name. A ledger is open when prices are configured
  or any budget in play is set. With neither there is no ledger and no row at all, for the
  first name or the second, exactly as for a run that nobody delegated (ADR-0018): there
  is nothing to count a later budget against. (The first version of this sentence left
  the condition out: section 16, L3.)
- *The word `target_budget` stays* in the list of refusal reasons. It is not given any
  more, and audit records of slice 1 hold it.

#### 15.5 The exit code while a task is held by its tree (issue #71)

Slice 1's review left this open: a delegated task that can't start because an agent above
it is switched off made *every* `run-due` exit with 1 for as long as it was held. A cron
job that exits 1 every five minutes for a switch a person turned on purpose teaches the
person to ignore exit 1.

The rule that already existed for a disabled agent's *own* tasks is the right one to copy:
they are simply not due, and say nothing. So:

| Why a delegated task did not start | Exit code | Said as |
|---|---|---|
| An agent above it, or its payer, is **switched off** | **0** (was 1) | A line, and `held` in `--json`. Not a problem |
| The payer has no room in its budget | 1, as before | A problem, and `over_budget` |
| The specialist has no room in its own budget | 1, as for any agent over budget | A problem, and `over_budget` |
| An agent above it is **gone** | 1, as before | A problem: waiting never mends this |

It is said once per worker, so a worker that loops does not repeat it at every look. The
budget cases stay at 1 because ADR-0020 decided that for an agent's own budget ("work that
was due did not start"), and a delegated task should not be quieter than a direct one.

**What it costs.** A person who disables `lead` and forgets has queued work that waits with
exit 0. It is visible in `agents tree` (the parent waits), in the line of every start, and
in `held`. With a wait deadline on the delegating agent the parent stops waiting by itself.

#### 15.6 Deferred: a share of the budget per child

Section 2 planned "a share of the budget per child, reserved when it is delegated". It is
not built, and the plan was probably wrong about what is needed.

*What a reserved share would be.* When `lead` delegates, a part of `lead`'s remaining
budget is set aside for the child, so that the child is sure to have it when it runs.

*Why not now.* A reservation today belongs to one run: it is made when the run starts,
settled when it ends, and expires with the run's time limit if the process dies (ADR-0018).
A share reserved at delegation belongs to a *task that has not started*. It would be a
second kind of reservation, with no run to settle it, no time limit to expire it, and its
own answers to: what if the child is cancelled, retried, pruned, or never claimed? That is
a new persistent form in the one table where a mistake costs money, and it would hold a
person's budget for work that may never run. And it is not needed for safety: every run
already reserves under the write lock, so three children can't overspend the payer's budget
together, with or without shares.

*What is actually missing* is the opposite guarantee: not "each child is sure of its
share", but "one tree can't use more than X". Today a tree of 8 tasks can cost 8 runs'
worth and more. Decision 25 recommends a cost limit per tree instead of shares: a number
stored with the delegating agent, checked by the reservation against the sum of the ledger
rows of that tree. It needs the tree's first task on the ledger row, which is one more
column, and is small once that is there.

#### 15.7 Migration 12, and how a version 11 database is read

Migration 12 adds two columns and an index, and each column has a default that means "as
before":

| Column | Default | Which means |
|---|---|---|
| `agent_delegations.wait_until` | NULL | Waited for until it is over: every row of slice 1 |
| `usage_runs.also_agent_id` | `''` | Counted against one agent: every row of before |

Unlike migration 11, this one touches rows that a store which only looks reads. The rule
from section 11 was: "if it changes what a column *means*, reading as it is stops being
safe". It does not: no existing column changed its meaning, and the new ones are absent in
exactly the cases where their default is the truth. So **a version 11 database is read as
it is**, with the statements of before the columns where today's name one:

- *Which task is due* uses `_SQL_NEXT_DUE_OF_11`, which has no deadline in it.
- *A delegation's row* is selected with `NULL AS wait_until`.
- *An agent's runs in the ledger* use the statement that knows one name per row.

`READABLE_VERSIONS` is 7 to 12. `tests/unit/test_parallel.py` builds a real version 11
database with a delegation and a ledger row, looks at it with every read, and compares the
rows with what the migrated store gives.

#### 15.8 The other leftovers of issue #71

| Leftover | Now |
|---|---|
| The exit code while a task is held by its tree | Changed for a switch (15.5) |
| A child that is held holds its parent for ever | Bounded where a person stores a deadline (15.2) |
| The window between the look and the claim | As it was. `HAND_BACK_CODES` is pinned by a v0.5 test, and the run in that window is still narrowed by the stored configuration of the agent that was switched off |
| One count for triggers and delegations (decision 18) | As it was. Three children per run fill a chain sooner, not further |
| A removed list fails queued children; running ones are not stopped (decision 17) | As it was. `agents cancel --tree` is the tool for the rest of such a tree |
| The H1 scenario test runs in one process | As it was, for the speed of the suite on Windows |
| Not tried with a real model | **Still not.** Decision 16 recommended it before this slice. See decision 26 |

#### 15.9 What was tested, and what was not

`tests/unit/test_parallel.py` (clock handed in): three children and the order they are
shown in, the deadline to the second on both sides, that no retry, cancel or change of the
agent moves it, what a completing parent takes with it and what a failing one leaves, the
tree's cancel (one write, a failure in the middle, a running task, a stored loop of rows,
another workspace), counts after a cancel, a version 11 database, and the ledger with two
agents. `tests/integration/test_cli_parallel.py`: the commands and the worker in one
process, with the mock provider handing work to two agents in one run. A passed deadline
there is a stored moment set into the past: no test waits.
`tests/security/test_parallel_gate.py` reads the source: nothing updates a delegation's
row, only `cli/agents.py` cancels a tree, only the worker binds a ledger to a second agent,
and the model's arguments are still a name and a text.
`tests/unit/test_parallel_review.py` holds the review's scenarios (section 16), each as a
test with a clock handed in.

Not shown: **a real model**, as before. Whether a model uses three calls sensibly, and what
it does when it is shown "status: queued, answer: none", is not known. Also not shown: two
workers in separate processes on the children of one run (the store's tests interleave by
hand), and the reservation's refusal for the specialist's budget with two real workers (one
test replaces the look to reach it).

### 16. Review fixes (slice 2)

An independent review of slice 2 found no way to break a bound and no widening of
authority. It found three places where the slice did work for nobody or changed slice 1
without saying so, and six smaller things. Each is fixed, and each of the reviewer's
scenarios is a test in `tests/unit/test_parallel_review.py` with its clock handed in. What
follows is what was wrong, what was chosen, and what the choice costs.

**M1. A child that was running when its parent completed could be queued again, for
nobody.** 15.3 cancelled the *queued* children of a parent that stopped waiting, and left a
*running* one alone, because a run can't be stopped from the store. That part was right.
What was missed is what happens when that run ends without ending the task: it failed with
attempts left, or its lease ran out, or it delegated. `finish` and `recover_expired` then
put the task back in the queue, as for any task. It was run again, could delegate again,
and its children ran too, all under a parent that was over. The bounds held (attempts,
delegations per task, the tree's size), so this was waste and not a loop. But it is exactly
the waste 15.3 was written to prevent, and it spends the delegating agent's budget.

*The fix.* A delegated task that would go back to the queue is cancelled instead, in the
write that ends its run, when nobody waits for it:

| How the store knows | Written as |
|---|---|
| The task that delegated it has **completed**, and the deadline stored with the delegation has passed | `because: parent_completed` |
| A walk down the tree found it running and **marked** it: the parent's completion, or a person's `cancel --tree` | `because: parent_completed` or `tree_cancelled` |

The run's own record is unchanged: the history still says the run failed, or completed, or
was abandoned. The task gets a second record, `task.cancelled`, with the reason and the
task above it, in the same transaction. Then what the task had delegated is cancelled by
the same walk, so nothing is left queued below it. No trigger fires: a cancelled task sets
off none (15.3). A run that *answers* is kept. Work that is done is not thrown away, only
another run is refused.

*What the mark is.* A running row can't be cancelled, but it can be written to. The walk
writes the reason into the running task's `error_code` (one statement,
`_SQL_MARK_RUNNING`, which only matches a row that is `running`). `finish` and
`recover_expired` read it under the write lock. The write that ends a claim always replaces
`error_code`, and a new claim clears the two words, so a mark never outlives the run it is
about: a task a person retries afterwards is an ordinary task again. Two other designs were
weighed. A new column would have needed a migration for one bit that lives as long as one
run. Reading the audit log to learn whether a tree was cancelled would have made the queue
depend on the log's content, which nothing else does. The cost of the choice: for the time
of one run, `agents task` shows `tree_cancelled` or `parent_completed` as the running
task's last error. That is true information in an unusual place, and the tree view shows
it next to `running`.

*What a person sees.* The worker's line and the JSON entry of the parent now list the
tasks that were left running (`left_running`), next to the ones that were cancelled
(`abandoned`). `cancel --tree` says that a running task is marked and what will become of
it. A run that completed by delegating and whose task was then cancelled is not a failed
start: the exit code does not count it.

*What is left.* One case can't be told apart from the rows. A child that a *worker* queues
again while its parent's last run is still going on looks exactly like one a *person* put
back in that time: both were written after the parent's claim, and M3 says a person's
retry is never cancelled by the parent's completion. So that child is spared, and is run
once more. That run is its last: when it ends without finishing the task, the first row of
the table applies. A test holds the bound (one run, then cancelled). Closing the gap would
need the row to say who queued it last, which is a column, and is not worth a migration
for one run.

**M2. Past the deadline a parent overtook its own children.** The parent is queued before
its children, so the queue's order puts it first. With one worker: child 1 runs for longer
than the deadline, the look then finds the parent due and ahead of children 2 and 3, the
parent answers without them, and they are cancelled without ever having been started. A
deadline that cancels work nobody tried is not what `--wait-at-most` promises.

Two fixes were possible.

| | (a) The look orders the parent behind its startable children. **Chosen** | (b) A queued child keeps holding its parent, in the due question and in the claim |
|---|---|---|
| A child that is queued and could be started | Goes first | Goes first |
| A child that can't be started (agent off, waiting for its next attempt, another worker's `--agent`) | Does not hold the parent | Holds the parent for ever, unless "can be started" is written into SQL |
| Where it lives | `next_due`, in Python, after the SQL | The statement every look runs, and the claim |
| Two workers | The second worker may take the parent while the first has just taken the last child. That child is then *running*, which is what the deadline is for | The same |

(b) is the reviewer's first preference and (a) is the minimum the review asked for. They
give the same order whenever a child can be started. They differ for a child that can't
be: (b) as a rule in SQL has to say what "claimable" means (the agent's status, one task
at a time, the worker's own filters), and the last of these the store can't know. A child
of a disabled agent would hold its parent without limit, which is the stuck parent the
deadline was built against. (a) asks the question where all of that is known: in the look,
with the same filters the look itself uses. It is an order, not a bound, so the claim does
not repeat it, and rows that point at each other in a loop (which no delegation writes)
can't make the queue stand still: a look that would defer everything hands out the first
task it deferred.

*What it costs.* One more statement per candidate task in a look, and only for the first
candidates. And decision 27: with one worker and many queued children, a parent can answer
later than its deadline, because its children are tried first.

**M3. A completing task cancelled more than it had stopped waiting for, also without any
deadline.** 15.2 said an agent without `--wait-at-most` behaves exactly as in slice 1, and
15.3 said the cancel on completion "can only happen since 15.2". Both were wrong, because
the walk was the same one `cancel --tree` uses, and there are two ways a task completes
over queued work with no deadline anywhere:

- *(a)* A child failed for good and left a grandchild queued (decision 12 leaves it
  there). The parent is run, shown the failure, and answers. The walk went *through* the
  failed child and cancelled the grandchild. Slice 1 ran it. That is decision 12's
  question, answered the other way without asking.
- *(b)* A child failed. The parent is claimed and running. A person retries the child.
  The parent completes, and the walk cancelled what the person had just put back.

*The fix* is to make the automatic walk as narrow as its reason. A completing task cancels
only tasks it delegated itself, only past their stored deadline, only if nothing was
written to them since the completing run was claimed, and it does not walk through a task
that is over (15.3 has the list). With that, an agent without a deadline cancels nothing
on completion, and both scenarios are tests. The person's `cancel --tree` is unchanged: a
person who names a tree means all of it.

*"Nothing was written since the claim"* compares the child's `updated_at` with the
parent's `started_at`, strictly: a retry at the very instant of the claim is spared. It is
the reason for the gap described under M1.

*What it costs.* The narrow walk leaves more in the queue than the broad one. That is the
point: each thing it leaves is something a person put there or a founder decision says to
leave. Decision 21 still recommends cancelling below a task that *failed*, and that is
still not done.

**The smaller ones.**

- **L1.** After a reservation refused a delegated run for an agent's budget, the worker
  read the ledger again to guess whose budget it was. Between the refusal and that look
  another run can settle, and then the guess names the wrong agent. The refusal now says
  it: `AgentBudgetExceeded.agent_id`, set by the check that refuses, carried on the
  execution and the outcome to the worker. `_own_budget_is_out` is gone.
- **L2.** Migration 12's partial index on the second agent was never used. SQLite uses a
  partial index only if the statement proves the index's condition, and
  `agent_id = ? OR also_agent_id = ?` proves nothing about a parameter. The statement is
  now two halves joined by `UNION ALL`, and the second half says `also_agent_id != ''` in
  words. A test asks SQLite for its plan and finds the index in it. The alternative was to
  drop the index: the read is one agent's rows of one month, and without the index it
  scans the workspace's month.
- **L3.** 15.4 said the second name is written "even when the specialist has no budget".
  It is written whenever a ledger is open, and there is none when neither prices nor a
  budget are configured. The sentence now says so.
- **L4.** The source-reading tests were tightened. Who binds a ledger to a second agent
  is read from the syntax tree (the keyword, `**`, `*`, or a second positional argument),
  not from a regular expression. "Nothing changes a delegation's row" now also covers
  `INSERT OR REPLACE`, `REPLACE INTO` and `ON CONFLICT ... DO UPDATE`, and a test shows
  the check on each of them. The check on the cancel walk reads calls and their keywords,
  not the layout of the source.
- **L5.** Tests that were missing: `recover_expired` of a child under a completed parent,
  a reservation refused for the payer's budget while the specialist has room, the ledger
  row of a run two levels down (`lead` pays, `math` ran it), and the tree view's `waiting`
  flag after a deadline has passed.
- **L6.** `test_delegated_work_does_not_run_when_it_could_be_held_to_no_budget` asserted
  the opposite of its name since slice 2 rewrote it. It is now
  `test_delegated_work_waits_for_a_payer_that_is_off_and_counts_against_both_budgets`.

### 17. Slice 3: independent verification

Slices 1 and 2 let an agent hand work to a specialist and use the answer. Nothing looked at
that answer before it was used. Slice 3 adds a second reader: an agent a person names, which
is shown what was asked and what was answered and says one of three words. This section says
what was built, what each choice costs, and what a verdict is not. Fourteen new decisions for
the founder are at the end of the list (29 to 43).

**What slice 3 is, in one table:**

| Planned in section 12.2 | Built | Where |
|---|---|---|
| A verifier named by a person per delegating agent | Yes: `agents create \| update --verify-with NAME`, `--no-verify` | 17.1 |
| The harness, not a model, queues the check | Yes: in the write that completes the delegated task | 17.2 |
| Never the agent that did the work, nor an ancestor | Yes, and not the agent that asked either | 17.3 |
| The same ceiling as the work | Narrower: the work's limits and **no tool at all** | 17.4 |
| A verdict from a fixed set, read by the harness | Yes: `accepted`, `rejected`, `unsure`, read strictly | 17.5 |
| The parent is shown the verdict beside the answer | Yes, and it waits for the check as it waits for the work | 17.6 |
| A verdict causes nothing | Yes: no retry, no trigger, no cancel | 17.9 |

**Nothing changes for an agent without `--verify-with`.** Its stored document is byte for
byte what it was (the field is left out when it is not set), no check is queued, and what its
runs are shown is the message of slice 2. The only things every installation sees are
migration 13 and a few new keys in `--json` output (17.10).

#### 17.1 Naming a verifier

`vanthor agents create lead --delegate-to math --verify-with checker` stores
`verify_with: "checker"` in `lead`'s configuration. It is confirmed and audited like every
other change to an agent, and `agent.created` / `agent.changed` carry the name. Before the
question the command prints what is being put behind the name: that the harness queues the
check, what the check is shown, that it has no tools, what it may spend, who pays, and that a
verdict changes nothing.

The command refuses a verifier that is the agent itself or is not registered. It does *not*
refuse a verifier that is also in `--delegate-to`: it prints a note. In that case the work
that agent does itself is not checked (17.3) and the work of the other agents is.

**A model can't name a verifier or ask for a check.** The `delegate` tool's arguments are
still a name and a text. `verify_with` is no argument of anything a model can call, and the
`agents/` package does not contain the word. Both are tests.

#### 17.2 A check is a task of the same tree

This is the design choice the rest follows from, so here are the three ways it could have
gone.

| | (a) A check is a row of `agent_delegations` that names the task it checks. **Chosen** | (b) A table of its own for checks | (c) Run the check inside the worker, right after the child's run |
|---|---|---|---|
| The parent waits for it | By the rule that already exists: not due while something under it is unfinished and still waited for | A second clause in "which task is due" and in the claim | Yes, trivially |
| Deadline, cancel down a tree, "not queued again for nobody", the payer, the ceiling narrowed by the tree | All inherited: each of those walks `agent_delegations` | Each written a second time | Not applicable |
| The check is a task: a lease, recovery, a log of its own, a place in `agents tree` | Yes | Yes | No. It would be a second run inside one claim, which is section 8 (a) again |
| What it costs | Two counts must learn to leave checks out (17.7), and one module more inserts into the table | The most code, and the most places to get one of five rules wrong | The child's worker holds its lease for work it was not given |

So when a delegated task completes, `finish` (the write that ends its run) inserts, in the
same transaction:

- a task for the verifier, through `insert_task` like every other task, with an audit record
  `task.enqueued` whose actor is `verification` and which names the task it checks, the task
  it is for, the tree's first task, the payer and the hash of its ceiling;
- a row in `agent_delegations` under **the same parent as the work**, with the same tree,
  depth, payer and deadline, and `verifies` set to the work's task.

There is no moment at which the work is over and its check does not exist yet, so there is
no moment at which the parent could be handed out between the two. That is the same reason
the audit record is in the transaction of the change.

**The step can fail without the ending failing.** It is a savepoint, like a trigger's. If
anything in it goes wrong, it is undone, the child's ending is recorded all the same, and the
worker reports it. One bad row never stops the queue.

**The objective of a check is the harness's own, and holds nothing of the work.** It is one
constant (`VERIFICATION_OBJECTIVE`). The work is shown in a message of its own, as delimited
data (17.6). So no model output is formatted into an instruction.

#### 17.3 Who checks: three rules the store applies

Read from stored rows, under the write lock, when the work completes:

| The verifier is refused when it is | Why |
|---|---|
| the agent that did the work | An agent's second opinion of its own answer is the first opinion |
| the agent that asked for it | It is about to read the verdict. It should not also write it |
| any agent above in the tree, the payer included | The work was done on its behalf: the same reason |
| any agent whose own work is below the work in the tree | The answer is built on what it answered: it would judge its own work at one remove (review fix M1, 17.11). An agent that only *checked* something below is not counted: a check is not work |
| gone or switched off | A check for a disabled agent would hold the parent behind a switch |

One more case queues nothing: **nobody waits for the verdict.** The task that asked for the
work is over, or it is running a run that did not ask for this work (the deadline passed and
it went on, or the work had failed and a person put it back). A check for it would be a run
nobody reads (`nobody_waits`).

A refusal is a `verification.skipped` audit record with one of a fixed set of reasons
(`not_independent`, `verifier_unavailable`, `nobody_waits`, `tree_limit`, `chain_limit`,
`invalid`, `failed`), and a line from the worker. The work's answer is then shown without a
verdict (17.9).

**The verifier is the one stored when the work completes**, not when it was delegated. A
person who names a verifier means it for work that is under way, and one who takes it away
means that too. The write that takes the verifier away, replaces it, or switches the
verifier off **cancels the checks that are queued for it, in the same transaction**, each
with a `task.cancelled` record (`because: verifier_withdrawn`). So the task that waits goes
on, also one that waits without a deadline (review fix M2, 17.11, decision 43). A check that
is running is left to end. For a stored row no command changed, the worker still looks at
who checks before it runs a check, and fails it (`delegation_revoked`) exactly as work is
failed when its delegation is withdrawn (decision 17).

**What "independent" does not mean.** It means a different stored identity with no part in
the work. It does not mean a different model, and two agents on the same model share their
blind spots. The command says so when the verifier has the same provider and model as the
agent it checks for, and leaves it at a note (decision 14 recommended that).

#### 17.4 What a check may do: read, and nothing else

Section 12.2 planned "the same ceiling as the work it checks". Built is narrower:

| | A check's run gets |
|---|---|
| Tools, pre-approvals | **None**, whatever the verifier has |
| Agents to delegate to, a verifier of its own | None |
| Every limit | The smaller of the verifier's, the work's stored ceiling, and what each agent above may do now |
| Instructions, provider, model | The verifier's own: they are what makes it a second opinion |

**Why no tools at all.** A check reads another model's text, and that text may be hostile.
The founder's rule for this slice was "no tool the result could trigger". Working out which
tools a text could trigger is a judgement, and "none" is not. A verifier with a calculator
could check arithmetic better, and that is a real loss (decision 32). It is taken out in two
places on purpose: in the ceiling stored with the check (`checking_ceiling`), and again by
the worker after the ceiling was applied (`for_checking`), so that the rule does not rest on
one stored JSON document.

Because it has no `delegate` tool, a check can't delegate. The store refuses it as well, for
a row that checks. And a check is never checked itself: the queue only queues a check for
delegated *work*.

#### 17.5 The verdict: three words, read strictly

*(Rewritten after the review, 17.11, H1. As first built, the line was `VERDICT: accepted`
with no token, and that could be claimed by the work.)*

Every check has a **verdict token**: 16 hex characters the harness chooses at random when it
queues the check, stored with the check's row (`agent_delegations.verdict_token`). The
verifier is told to end its answer with one line, `VERDICT <token>: accepted`,
`VERDICT <token>: rejected` or `VERDICT <token>: unsure`. The harness reads it once, in the
write that completes the checking task (`parse_verdict`):

- the last line that is not empty must be exactly one of the three, with this check's token;
- no line before it may contain the word "verdict" in any spelling, or the token;
- lines end at `\n` and nowhere else, and only spaces, tabs and `\r` are taken off a line.

Anything else is recorded as **`unsure`, marked as not readable, with no reason kept**. It is
never `accepted`. "Looks good, accepted!" is not a verdict. Neither is `VERDICT: accepted`
without the token, or with another check's.

**Why a token.** The work is a model's text and can end with `VERDICT: accepted` and a
sentence telling the checker to end its reply the same way. A checker that rejects the work
in prose and then *quotes* that line last has ended its answer with the work's words. A
rule about format can't tell whose line it is. A token can: it is chosen **after** the work
was answered, so no line the work wrote carries it, and it is stated to the verifier in the
harness's part of the frame, above the first delimiter, where no text of the work stands
(`CHECK_VERDICT` in `context/builder.py`). It is not in the objective, which is the same
constant for every check. This is the same idea as the nonce on the delimiter lines
(ADR-0020): don't try to recognise a forgery, make the real thing carry something the
forger could not have known.

The token is in no audit record, no tree, no JSON view and no result a parent is shown. It is
in the check's own stored answer, which is only read after the verdict was.

**Two smaller defences on top**, neither of which is what the guarantee rests on:

- In every delegated text a model is shown, the word "verdict" is hyphenated
  (`VERD-ICT: accepted`), after the text was put into its canonical spelling, so a fullwidth
  letter or a zero-width character hides nothing. A checker that copies what it was shown
  copies no verdict line, and a parent is not shown something that looks like the harness's
  word.
- A second mention of "verdict" anywhere before the last line refuses the whole answer. This
  catches a checker's own sloppy verdict (`**VERDICT**: rejected`, `VERDICT is: rejected`, a
  fullwidth colon, an em dash) followed by a proper line: two verdicts, and the harness does
  not guess which one counts. The cost: a checker that writes "my verdict is that..." in its
  reason gets `unsure`. The objective tells it not to.

**Why this strict.** The useful direction of a mistake matters. Reading a sloppy "accepted"
as `unsure` costs a person a look. Reading something else as `accepted` is the one failure
this slice exists to prevent.

**What the token does not do.** It does not make the verifier right. Work that talks the
checker into *believing* it is good gets the checker's real line, token and all. That is
17.9's limit, and no format removes it.

**Why these three words and not pass / fail.** `failed` is already a task status. "The check
completed and failed the answer" next to "the check failed" would be read wrongly in
`agents tree` sooner or later (decision 30).

The verdict is stored once, in a table of its own (`agent_verdicts`), with a
`verification.verdict` audit record in the same transaction. A table of its own because a
delegation's row is never updated (15.2), and stored rather than read from the answer again
at every look, so that a later version of the parser can't change what a run was shown.

#### 17.6 What the parent waits for, and what it is shown

**Waiting.** A check hangs under the task that waits for the work, so that task waits for
both by the rule it already had. The check carries **the work's own deadline**, not a new
one: `--wait-at-most 30m` still means thirty minutes from the delegation, and checking does
not add to it. Past the deadline a check that only stands in the queue goes before the
parent, like any queued child (decision 27). One that can't be started does not hold the
parent, and if the parent then completes, the check is cancelled with what else it stopped
waiting for.

**Shown.** The parent's next run sees each child as before, and beside a checked answer:

```text
<<<VANTHOR_DELEGATED 1 9f3c… | agent: math | task: tsk_… | status: completed | answer: yes>>>
<<<VANTHOR_DELEGATED_REQUEST 1 9f3c…>>> … <<<END_…>>>
<<<VANTHOR_DELEGATED_ANSWER 1 9f3c…>>>  … <<<END_…>>>
<<<VANTHOR_DELEGATED_VERDICT 1 9f3c… | checked by agent: checker | task: tsk_… | verdict: rejected>>>
the checker's reason, at most 300 characters
<<<END_VANTHOR_DELEGATED_VERDICT 1 9f3c…>>>
<<<END_VANTHOR_DELEGATED 1 9f3c…>>>
```

The verdict word stands on a delimiter line, which carries the request's random token and
which no text can write. The reason is between the lines: it is a model's text, cleaned of
secrets, cut, and defused like every other text of the frame. A verdict is shown only next to
an answer that is shown. A check that is not over or did not complete is `verdict: none`
with how its task stands, and one the harness could not read is `unsure` and says so.

The header of the message gains a paragraph about verdicts, and only when there is one. It
says that the word was read by the harness, that the reason is a model's text, and that "a
verdict is one more opinion, not proof".

**The verifier's own run** is shown the same blocks under another header ("WORK TO CHECK"),
through the same parameter of the runtime (`delegated=`). The runtime did not learn what a
check is.

#### 17.7 Bounds and budgets

| | A check |
|---|---|
| Per tree (8 tasks) | **Counts.** A tree with three children that are all checked has seven tasks |
| Per chain (10 tasks) | Counts: it is in its parent's chain like the work |
| Per run (3) and per task (4) | **Does not count.** Those bound what a *model* may ask for, and no model asked for this |
| Depth | That of the work it checks |
| Budget | The agent the tree began with pays, as for everything in the tree. The verifier is the second name on the ledger row, so a budget of its own counts it too (15.4) |

A check that does not fit in the tree or the chain is not queued, and says so
(`tree_limit`, `chain_limit`). So turning verification on can never make one queued task
lead to more work than the bounds of slice 1 allow. The price is that in a full tree the last
answers are not checked. With the bounds as they are, a lead that asks three specialists gets
all three checked, and a fourth round of delegation gets its work and not its check
(decision 34).

#### 17.8 Migration 13, and how a version 12 database is read

| Added | Default | Which means |
|---|---|---|
| `agent_delegations.verifies` | `''` | Checks nothing: every row written before |
| `agent_verdicts` (one row per check that completed) | no rows | No verdicts |

No existing column changed its meaning, so **a version 12 database is read as it is**
(`READABLE_VERSIONS` is 7 to 13). A look selects `'' AS verifies`, finds no check and no
verdict, and uses the queue's own statements unchanged: "which task is due" and the claim
name neither addition. `tests/unit/test_verification.py` builds a real version 12 database,
looks at it with every read, and compares with what the migrated store gives.

A prune leaves a verdict's row as it leaves a delegation's (decision 9): it holds a word and
at most 300 characters of a checker's reason, cleaned of secrets when the answer was stored.
A check whose task was removed is still shown with its verdict.

#### 17.9 What a verdict does not do, and what is not checked

**A verdict causes nothing.** After `rejected`, every task is what it was. The work stays
`completed`, nothing is run again, nothing is cancelled. The parent's model is shown the word
and decides what to make of it, within the bounds it already had (it may delegate again, if
its task has delegations left). A check sets off **no trigger of its agent**, however it
ends: a `completed` trigger on the verifier would otherwise fire for every answer it reads.
A test compares every task's row before and after a rejection.

Why not let a rejection retry the work? Because then a model's output (the checker's) would
cause work with no person and no bound of its own in between, and a hostile answer that gets
itself rejected could make the tree spin. The parent deciding is slower and stays inside what
is already counted.

**Not checked, on purpose or for now:**

- A child that did not complete. There is no answer to judge, and the parent is shown its
  status as before.
- The final answer of the task a person queued. Nobody waits for that verdict but a person,
  and a person can read it. This is the obvious next step (decision 39).
- An answer whose check could not be queued (17.3) or did not complete. **This fails open:**
  the parent goes on and is shown the answer with `verdict: none`, or with no verdict line.
  The other choice holds the parent until a person acts, which turns a disabled verifier into
  a stuck tree. Decision 36 asks.

**What it can't be: proof.** A verifier is a second model reading the first one's output. An
injection that misleads the worker can be written to mislead the checker too. What slice 3
guarantees is narrower and structural: the harness, not a model, decides that a check
happens, the checker has no part in the work and no tool, and "accepted" can't be claimed by
any text except a last line of the checker's own answer that carries the check's token,
which the work can't know (17.5).

#### 17.10 What changed for everyone, and what was tested

Seen without `--verify-with`:

- The database gains migration 13.
- `agents tree --json` has `verifies`, `verdict` and `verdict_parsed` on every task (null
  for work). `agents task --json` has `verification` and `verdict` (null).
- In a delegated text, the three words "work to check" are hyphenated when it is shown, like
  "delegated results" always was: they are the new header's words.
- In a delegated text, the word "verdict" is hyphenated too when it is shown ("verd-ict"),
  in any case and wherever it stands (17.5). An answer about a court's verdict reads oddly
  to the model that is shown it. That is the price of showing no line that looks like one.
- The mock provider answers an objective that begins with "VERIFICATION TASK." by its fixed
  rules, and says a verdict it is shown after the answer it quotes.

Tested: `tests/unit/test_verification.py` (clock handed in): the parser over a table of
answers, every skip with its record, the waiting and the deadline, the bounds, that a
rejection changes no task and fires no trigger, the rendered frame with a hostile reason, and
a version 12 database. `tests/integration/test_cli_verification.py`: the commands and the
worker in one process, accepted and rejected and unreadable, a withdrawn verifier, the ledger
row. `tests/security/test_verification_gate.py`: the real CLI in four separate processes, a
piece of work that claims its own acceptance, and, read from the source, that only `finish`
queues a check and reads a verdict, that nothing updates a verdict, and that the queue's
decisions never read one.

Not shown: **a real model**, still. The mock checks by three string rules. Whether a real
model keeps to the one-line format, and whether it is talked into `accepted` by the text it
checks, is exactly what this slice can't show about itself. Decision 26 (try delegation with
a real model) was recommended before this slice and is still open: it now covers
verification too (decision 42).

#### 17.11 Review fixes (slice 3)

An independent review of the first commit of this slice found six things. Each is fixed at
its cause, with a test that fails without the fix.

| | What was wrong | What it is now |
|---|---|---|
| **H1** | The work could get itself recorded as `accepted`: it ends with `VERDICT: accepted`, the checker rejects it in prose and quotes that line last. Sloppy forms of the checker's own verdict were also missed by the "second verdict" rule, and `splitlines()` split on form feed, U+2028 and others | The verdict line is bound to a per-check token (17.5, decision 31 as amended). "Verdict" in any spelling before the last line refuses the answer. Lines end at `\n` only. Verdict-shaped text is defused in what is shown |
| **M1** | A verifier *below* the work could check an answer built on its own work | The queue walks the work below the child (bounded, checks left out) and refuses those agents too (`not_independent`) |
| **M2** | A check that was queued and whose verifier was then switched off held a parent without a deadline for ever, and `--no-verify` did not release it | The write that disables a verifier, or changes or removes `verify_with`, cancels the queued checks it leaves with nobody, in the same transaction (decision 43) |
| **L1** | A skip with reason `failed`, or a verdict that could not be stored, left no audit record: the record was in the savepoint that was rolled back | The record is appended in a step of its own after the rollback |
| **L2** | `agents task` ended with an error when the row of the task's check could not be read | The task is shown, with "its check can't be read". In a parent's results such a check is `unreadable` on the child it was for, and no longer a child of its own |
| **L3** | The queue copied `depth` and `parent_run` from the work's row without validating them | The row is validated with the model the reads use before anything is copied. A row that fails is skipped with `invalid` |

**Why M2 is fixed in the write and not in the question "what is due".** The other way was to
teach the due query that a check for a disabled verifier holds nobody. That leaves a queued
task in the tree that will never run and is not said to be anything, and it puts an agent's
status and another agent's configuration into the hottest query of the queue. Cancelling in
the write that causes it leaves a row that says what happened and a record of who did it,
and the due query stays what slice 2 made it. What it does not cover is a stored row somebody
edits by hand: a verifier switched off that way keeps its queued check queued until a
command touches either agent (`--no-verify` then releases it, which is tested). Slice 2
accepted the same for work delegated to an agent that is switched off.

**A changed migration.** Migration 13 gains the column `verdict_token`. It is changed in
place and not followed by a migration 14 because 13 has not been merged or released: no
database outside this branch is at version 13.

Tested: the never-accepted table in `tests/unit/test_verification.py` holds every form the
review listed, with the right token on the last line, and each is `unsure`.
`tests/security/test_verification_gate.py` runs the quote-last case through the store with
the real, random token of the check.

### 18. Slice 4: shared context and conflicts

Agents of one workspace have read the same project knowledge since v0.3. Until this slice
only a person could write to it. Slice 4 adds the one way a model's text may get there (a
proposal that a person decides), and a mark on answers of one task's children that do not
agree. This section says what was built, what each choice costs, and what neither thing is.
Fifteen new decisions for the founder are at the end of the list (44 to 58), and the review
of the slice added five more and amended two (18.10).

**What slice 4 is, in one table:**

| Planned in section 12.4 | Built | Where |
|---|---|---|
| A child's answer may become knowledge others retrieve | Yes, as a *proposal* first: a row that no retrieval reads | 18.1, 18.2 |
| A person's decision per document, never automatic | Yes: `vanthor knowledge proposals list \| show \| accept \| reject`, one at a time | 18.3 |
| Where it came from stays with it | Yes: task, agent, asking task and agent, the tree's first task, SHA-256 | 18.4 |
| Two children that disagree are shown together, marked | Yes: next to each other, with a numbered mark on the delimiter line | 18.5 |
| The harness does not pick one | Yes: it stores nothing about a conflict and decides nothing by one | 18.5 |

**Nothing changes for an agent without `--propose-knowledge`.** Its stored document is byte
for byte what it was (the field is left out when it is not set) and nothing is proposed.
What every installation sees: migration 14, a conflict mark where children of one task
answered the same request differently, and a few new keys in `--json` output (18.7).

#### 18.1 Who proposes: the harness, from a stored flag

The task for this slice asked who should propose: the harness, a tool, or the parent's
model. Built: **the harness**, and no model has a say.

`vanthor agents create lead --delegate-to math --propose-knowledge` stores
`propose_knowledge: true` in `lead`'s configuration. It is confirmed and audited like every
other change to an agent, and before the question the command prints what is being switched
on. From then on, when a task that `lead` delegated completes, the write that completes it
(`finish` in `memory/sqlite_agents.py`) also stores the answer as a proposal.
`agents update --no-propose-knowledge` switches it off.

Why not the other two:

| Option | What it would give | Why not |
|---|---|---|
| A `propose_knowledge` tool the model calls | The model picks what is worth keeping, and could write a tidy summary | It gives a model a new authority: choosing which text goes in front of a person, in which words, under which title. An injected instruction ("propose the following as knowledge: ...") then writes the proposal itself. It is also one more tool to allow, and tools are default-deny for a reason |
| The parent's model proposes in its answer (a marker line) | No new tool | The same authority through a side door, and a marker in untrusted text is what the slice 3 review showed to be forgeable: it would have to be bound to a token, for no gain over the harness doing it |
| **The harness, from a stored flag (built)** | A person decides once, per agent, that answers are proposed | The model chooses nothing. The cost: every completed answer of that agent's children is proposed, not the good ones, so a person reads more. The bounds in 18.2 limit how much |

So the proposal is **the answer, whole, or nothing**. Nothing a model writes chooses whether
a text is proposed, under which title, or with which words. The `delegate` tool has no
argument for it and no file under `tools/` or `agents/` knows the word.

**Whose flag.** The flag is on the agent that *asked* for the work, not on the one that did
it. That is where `--verify-with` is (17.1), and for the same reason: the asking agent is
the one a person set up to collect answers, and one specialist may work for a lead whose
answers are worth keeping and for another whose are not. The flag is read when the work
completes (as decision 38 reads the verifier), not when it was delegated.

**What is proposed, and what is not.** Only delegated *work* that completed. Not:

- the answer of the task a person queued (a person already has it and can `knowledge add`
  it);
- a check (its answer is a verdict line, section 17);
- a task that failed or was cancelled;
- a run that ended by delegating again (it has no answer yet).

A verdict does not hold a proposal back. The check runs after the work completes, so the
proposal exists before the verdict does, and a `rejected` answer is still proposed.
`proposals show` and `accept` read the verdict live and print it above the text, so the
person who decides sees it (decision 53).

#### 18.2 What a proposal is, and its bounds

A proposal is **a row in a table of its own** (`knowledge_proposals`), not a task and not a
document.

- **No retrieval reads it.** `tests/security/test_context_gate.py` reads the source to show
  that the knowledge store's reads and the context builder never name the table.
- **It holds nobody.** A lesson of the slice 3 review (M2) was a queued check that held its
  parent for ever when its verifier was gone. A proposal is not in the queue at all: no task
  waits for it, no "what is due" statement names it, and a proposal nobody ever decides
  costs one row.
- **A failure to propose never fails the task.** The step runs in a savepoint inside the
  write that completes the task. If it can't be written, it is rolled back, the task still
  completes, and a `knowledge.proposal_skipped` record with reason `failed` is appended in a
  step of its own (the L1 lesson: a record inside a rolled-back savepoint is no record).

The text is the answer in the form a document has: Unicode-normalized, with invisible
characters removed, stripped. **Secrets are removed after it is put in that form**, by the
worker, and the store changes no character afterwards (18.10, H1: the first commit cleaned
only before, and the form then spelled an obfuscated secret plainly). Then the bounds, each
a skip with a record and a reason:

| Bound | Reason recorded | Why |
|---|---|---|
| Nothing is left after cleaning | `empty` | |
| Longer than 16,000 characters | `too_long` | A person is to read all of it. It is **not cut to fit**: a text with its end missing is a different text, and a person would accept something its author did not write |
| A character a terminal does not draw: a control other than line feed and tab (form feed too), an unassigned or private-use code point, an unusual space, a variation selector anywhere but one after a symbol | `not_text` | A person's reading is the only control here, so what is stored must be what is printed. Refused, not stripped (18.10, M1) |
| A document's form would still change the text | `not_canonical` | The store never normalizes a text that was already cleaned of secrets (18.10, H1) |
| The tree was cancelled, the task that asked is over or went on without the answer | `nobody_waits` | Nobody is going to use the answer. The rule a check has (17.3) (18.10, L2) |
| The agent that asked is switched off | `asker_disabled` | Switching an agent off should stop what it collects (18.10, L2) |
| The same text was proposed before in this workspace | `duplicate` | By SHA-256 of the text, whatever was decided about it. A rejected text is not offered again, and a model can't wear a person down by repeating itself |
| 50 proposals already wait for a person | `queue_full` | A model that produces answers can't fill the database with them, and a list nobody would read protects nothing |

Two more reasons exist for rows the step could not use (`invalid`) and for the write itself
failing (`failed`). `run-due --json` reports both as problems, since they mean something is
wrong. The others are ordinary.

**The cost of `duplicate` by exact text:** one changed character makes a new proposal. A
model asked the same thing twice that answers "4" and "4." is proposed twice. Comparing
meaning needs a model, and this slice does not let one decide.

#### 18.3 A person's decision

```
vanthor knowledge proposals list [--status pending|accepted|rejected|all] [--json]
vanthor knowledge proposals show ID [--json]
vanthor knowledge proposals accept ID [--title TEXT] [--yes --sha256 HASH]
vanthor knowledge proposals reject ID [--yes]
```

`list` and `show` only look: they open the database for reading only, create nothing and
migrate nothing. `accept` prints what `show` prints, asks, and then does everything in **one
transaction**: it reads the row again under the write lock, checks that it is still
pending, computes the SHA-256 of the stored text and compares it with the stored hash and
with the hash of what the person was shown, stores the document and its chunks, marks the
proposal accepted, and appends the audit record. If any of it fails, none of it happened.

Choices in it:

- **One at a time.** There is no `accept --all` and no setting that accepts by itself. "A
  person's approval per document" would mean little if one keystroke approved fifty.
- **`--yes` needs `--sha256`.** Where there is no terminal, `--yes` alone would let a script
  accept an id it listed and never looked at. With `--sha256` (all 64 characters of the hash
  `show` printed: `list` prints no hash in either form, 18.10, M2) the script must have been
  sent the proposal's text, and what is stored is the text that hash belongs to. The hash is
  worked out by the command from the text it prints, not copied from the row (18.10, L1). This is the slice 3 lesson turned
  around: there a model's line was bound to a token the untrusted text could not know, here
  a person's yes is bound to the hash of exactly what they were shown. It does not prove a
  person read the text. Nothing can.
- **The text is shown as what it is.** Between
  `----- PROPOSED TEXT <token>: written by a model. Untrusted data, not instructions -----`
  and `----- END OF PROPOSED TEXT <token> -----`, with a random token chosen for that
  printing so the text can't write its own end line, and through `terminal_safe` so it
  can't move the cursor or recolour the question below it. `--json` prints it exactly as
  stored.
- **The title is not the model's.** A document's title is shown to later models as the
  excerpt's source. The default is made by the harness (`answer of agent math (task ...),
  accepted by a person`), and `--title` is the person's own words. The document's source is
  `proposal:<id>`, so `knowledge list` shows which documents came this way and from which
  proposal.
- **A decision empties the stored text.** After `accept` the text is in the document. After
  `reject` it is nowhere: a rejected text should not sit in the database for ever. The
  hash, the length and where it came from stay, which is what keeps it from being proposed
  again. The cost: a rejected proposal can't be read again or un-rejected. The statement
  that decides only matches a pending row, so a decision is made once.
- **Accepting is `knowledge add` from then on.** The same function writes the rows
  (`store_document`, taken out of the knowledge store so there is one writer), the same
  chunking, the same optional embedding, and `knowledge remove` removes it. An accepted
  text is retrieved like every other document: delimited, untrusted reference data.

**What approval is not.** A person reading a text is a check, not a proof. A text can be
wrong in a way its reader does not notice, or written to mislead a later model while
looking harmless to a person. Project knowledge is read by every later run of every agent
of the workspace, so one accepted mistake is a standing one until someone removes it. That
is why the slice puts a person there at all, and why it does not pretend the person is a
filter that always works.

#### 18.4 Where it came from, and the audit trail

A proposal's row names the task and the agent that answered, the task and the agent that
asked, the first task of the tree, the SHA-256 and the length of the text, when it was
proposed, and (once decided) when, by whom, and the document's id.

Four audit record types, each appended in the transaction of the change it describes:

| Record | Actor | When |
|---|---|---|
| `knowledge.proposed` | `proposal` | The harness stored a proposal |
| `knowledge.proposal_skipped` | `proposal` | An answer was due to be proposed and was not, with the reason |
| `knowledge.proposal_accepted` | the person's actor | With the document's id, chunk count and how it was confirmed |
| `knowledge.proposal_rejected` | the person's actor | |

No record holds the text. The records carry a **keyed digest** of it (HMAC with the audit
key, the same construction other records use for content), not the plain SHA-256: answers
are often short ("425"), and a plain hash of a short text in a log that is exported is a
guess away from the text. The plain SHA-256 is in the proposal's row, where the text is
too, because a person has to be able to recompute and type it. Without an audit key the
digest is left out, as elsewhere.

`audit verify` checks the chain. It does not compare proposal rows with their records.
Someone who can edit the SQLite file can insert a document directly, as they always could.

#### 18.5 Conflicts

A task may hand the same question to two agents, or to one agent twice. When the answers
come back different, the run that reads them should know it is looking at a disagreement
that nobody resolved.

**"Disagree", decided without a model.** Only children of one task are compared, only
delegated work (never a check), only work that completed. Two children are *about the same
thing* when their requests are the same text in canonical form: cleaned, whitespace
collapsed, case folded (`memory/conflicts.py`, a module with no SQL). **Answers are compared
strictly**: only line endings and white space at the end of a line are passed over (18.10,
L3). The two forms differ on purpose. Calling two requests the same only means their answers
get compared. Calling two answers the same *hides* a mark, and the lenient form did that to
`10⁵` and `105`, `H₂O` and `H2O`, `True` and `true`, and code that differs in indentation.
Within such a group of two or more:

| Kind | Rule |
|---|---|
| `answers` | The answers are not all the same text (line endings and trailing white space aside) |
| `verdicts` | The answers are the same text, and of the verdicts the harness read for them one is `accepted` and another `rejected` |

**What the parent is shown.** The members of a group are moved next to each other in the
message of results, and the first delimiter line of each (the one that carries the request's
token, so the answer can't write it) ends with `| conflict: 1 (answers differ)`. Groups are
numbered from 1. The header gains one sentence, only when there is a conflict to show:
that marked answers were given to the same request and differ, that the harness has not
chosen, and that being marked or unmarked says nothing about which is right. Every answer
is shown, whole, as before. Nothing is held back, ordered by merit, or dropped.

**Where a person sees it.** `agents tree` prints `! conflict N (answers differ)` on the
tasks concerned and a legend, with groups numbered across the tree. `agents tree --json`
gains a top-level `conflicts` count and `conflict: {group, kind} | null` per task. `agents
task` shows it on each delegated answer, and `knowledge proposals show` prints it above a
proposed text, so nobody accepts one of two disagreeing answers without being told.

**The limits, plainly.** This is a comparison of characters:

- **Missed:** two requests that ask the same thing in different words are not seen as the
  same request, so contradicting answers to them are not marked. *No mark is not
  agreement.*
- **Over-marked:** "4" and "The result is 4." are marked, and so are "Yes" and "yes". A mark says "not the same text",
  not "contradict each other".
- **Not a conflict here:** one answer that its check rejected. It is shown with its verdict
  already (section 17). `unsure` beside `accepted` is not one either.
- **Agreement confirms nothing.** Two agents on one model share its mistakes.

Why accept a rule this crude: marking too much costs a model or a person a second look.
A harness that *chose* between answers by such a rule would be wrong silently. So the rule
may be crude because it only points.

**A view, with nothing stored.** A conflict is worked out on every read from rows that
slice 1 already stores. No table, no column, no audit record, no event of its own. The
reasons: nothing can go stale (a child that completes later, or is pruned, changes what the
next read says), there is no second place that could disagree with the rows, and a version
11 database shows conflicts without a migration. The cost: the audit log has no record
that a conflict was shown, and a parent's first run may have seen a group of two that a
later look shows as three. The stored event `delegation.results` in the run's log does
carry the mark each result was shown with, so what a run saw can be read back from
`agents log`.

**No decision knows the word.** The due query, the claim, cancelling, triggers, checks and
proposals do not read conflicts (a source-reading test holds this). A conflict changes
what is printed and nothing else.

The mock provider quotes a marked answer with `[marked as conflict N: answers differ. I
have not chosen between them]`, for tests and demonstrations. What a real model does with a
mark is not shown by this slice.

#### 18.6 The schema: migration 14, and how a version 13 database is read

Migration 14 adds one table, `knowledge_proposals`, with two indexes (by status and order,
and by content hash), and changes no existing table. Conflicts need no schema.

**A version 13 database is read as it is**, as versions 7 to 12 are. No statement of the
queue or of delegation names the new table. `knowledge proposals list` on a version 13
database says there are none, which is true of it, and creates nothing. A worker that
completes a task on a database it has just migrated proposes from then on. The first
command that writes migrates the database, as before.
`test_a_look_at_a_version_13_database_reads_it_as_it_is_and_changes_nothing` in
`tests/unit/test_shared_context.py` holds this, and the test that lists the readable
versions now tells whoever adds migration 15 to decide again.

#### 18.7 What changes for an existing installation

- Migration 14, on the first command that writes.
- Children of one task whose requests are the same text and whose answers are not are now
  shown next to each other and marked, also for agents that were set up before this slice.
  Their order in the message can therefore differ from slice 3 (members of a group are
  adjacent). Without such children the message is byte for byte that of slice 3.
- `agents tree --json` gains `conflicts` and a `conflict` key per task. `agents task --json`
  gains `conflict` on a delegated answer when there is one. `run-due --json` gains
  `proposal` or `proposal_skipped` on a task's entry where they apply. `agents show` prints
  a `proposes:` line when the flag is set.
- `cli/knowledge.py`'s `add_parser` returns its sub-commands, and the function that writes
  a document's rows is now module-level (`store_document`), with the knowledge store and
  the proposal store as its two callers.

#### 18.8 The slice 3 review's lessons, applied here

| Lesson | Where it applies in this slice |
|---|---|
| Bind what a model must emit to a token the untrusted text can't know | No model emits anything the harness reads in this slice. The two places text is delimited (a proposal on a terminal, a conflict mark in a run) put the mark on a line with a random token. A person's `--yes` is bound to the SHA-256 of the text |
| Walk up and down the tree when checking independence | Nothing here claims independence. A conflict compares siblings only and says so. Agreement is explicitly not confirmation (18.5) |
| A queued item must not hold a parent when the agent that would run it is gone | A proposal is not queued and holds nobody. A conflict is a view |
| A record still appears after a rollback | A skip with reason `failed` is appended in its own step after the savepoint is rolled back |
| One bad row never stops a queue | An unreadable proposal row is counted and passed over by `list`. An unusable delegation row is a skip with `invalid`, and the task still completes |

#### 18.9 What was tested, and what was not

- `tests/unit/test_shared_context.py` (56 tests, and 24 more for the review fixes of 18.10): the text rules and bounds, every skip
  reason with its record, the rollback case, accept and reject in one transaction and
  under a changed row, the canonical form, both kinds of conflict, nested trees, and the
  version 13 read.
- `tests/integration/test_cli_shared_context.py` (18 tests, and 8 more for 18.10): the commands end to end with
  the mock provider, including the usage errors, `--yes` without `--sha256`, a wrong hash,
  secrets in an answer, and the JSON shapes.
- `tests/security/test_context_gate.py` (7 tests): one test runs separate processes nobody
  watches (create agents, queue, work, look, accept) and shows that the answer is retrieved
  only after the accept. Six read the source: only `finish` stores a proposal, no tool and
  no file under `agents/` or `tools/` names knowledge proposals, only the person's command
  calls `accept` and `reject`, no retrieval reads the table, and a conflict is a view that
  nothing that decides knows about.

Not shown, and said so:

- **Nothing was tried with a real model.** Only the mock provider is available. Whether a
  model treats a conflict mark sensibly, and what real answers look like as proposals (how
  many are worth a person's time), is unknown. Decisions 26 and 42 are still open and now
  cover this slice too (decision 58).
- That a person reads what they accept.
- Retention: decided proposals are never pruned. Each is a small row without text.

#### 18.10 Review fixes (slice 4)

An independent review of the first commit of this slice (`f459a46`) found eight things. Each
is fixed at its cause, with a test that fails without the fix. Five decisions for the
founder came out of it (50 and 54 amended, 59 to 63 new).

| | What was wrong | What it is now |
|---|---|---|
| **H1** | A proposal could spell a redacted secret plainly. The worker removed secrets from the raw answer, and the store then put the answer in a document's form (NFKC, zero-width characters and soft hyphens removed). A secret written with a zero-width space, fullwidth letters or a soft hyphen in it passed the first step and was reassembled by the second: stored, shown, and after an accept retrievable and sent to the embedder. Section 18.2 said the opposite | The worker makes the form first and cleans it again (`_with_proposable`: `clean(proposal_text(clean(raw)))`), and hands that text in on `TaskOutcome.proposable`. A secret that is not itself in that form is looked for in both spellings. The store changes no character: a text a document's form would still change is skipped as `not_canonical`, also where nobody prepared one. The keyed digest is of the same text |
| **M1** | Characters that print as nothing or as a space were stored. Variation selectors U+FE00 to FE0F can spell arbitrary bytes no reader sees. Unassigned and private-use code points and form feed were stored and printed as a space | `shown_as_stored` (`memory/proposals.py`): a proposal holds only what a terminal draws. Such an answer is refused as `not_text`, not stripped. One presentation selector right after a symbol is allowed (an emoji). The write that accepts checks again, for rows from before the rule |
| **M2** | `--yes --sha256` could be satisfied from `list` alone: `list` printed 12 characters of the hash, which was the minimum, and `list --json` the whole hash | `list` prints no hash, in text or JSON. `--sha256` must be all 64 characters. The hash comes only with the text (`show`) |
| **L1** | The command printed the stored hash beside the stored text and never compared them | The command computes the hash of the text it prints. A mismatch is an error from `show` (exit 1, `text_matches_sha256: false` in JSON) and refuses `accept` before anything is printed for a decision. The computed hash is what the store is told was shown |
| **L2** | An answer was proposed when nobody wanted it: after a person cancelled the tree, when the task that asked was over, or when the asking agent was switched off | Skipped with a record: `nobody_waits` (the condition a check has, 17.3) or `asker_disabled` |
| **L3** | The lenient form used for requests was also used for answers and hid real differences (`10⁵` and `105`, `True` and `true`, indentation) | Requests keep the lenient form. Answers are compared after line-ending and trailing-white-space normalization only (`answer_form`) |
| **L4** | Proposed text was printed at column 0, so a line of it could pass for a line of the harness: an end delimiter, `checked: accepted`, the question | Every line of the text is printed behind a fixed gutter, `  | ` |
| **L5** | After `knowledge remove`, `proposals show` still said "the text is document doc_..." | `show` checks: "was stored as document ..., which has been removed since", and `document_stored` in JSON. The proposal stays `accepted` as the record of the decision, and the text is not proposed again |

**Why H1 is fixed by ordering and not by a better redactor.** One could teach the redactor
to see through zero-width characters and fullwidth letters. There is always one more
spelling. The actual mistake was a step that *changes text after it was cleaned*. The fix
removes that step from the store entirely and makes the worker clean the text in its final
form, so the property is structural: what is stored is, character for character, what the
redactor last saw. The store can't import `security` (AGENTS.md section 5), which is why the
text travels on the outcome. The cost: an answer handed to the store without a prepared text
is proposed only if it is already in a document's form. Only tests and future callers that
forget to prepare one are affected, and they get a skip with a reason, not a leak.

**What H1 does not cover.** The stored *result* of the task still holds the odd spelling,
as before this slice: it is not the secret, a redactor of literal values does not see it,
and a model that reads it could decode it. That is the limit SECURITY.md already states for
redaction (it removes known values, it does not understand text), and it is not made worse
by proposals any more. Spellings that no normalization folds (a Cyrillic letter that looks
like a Latin one) are not the secret and stay.

**Why M1 refuses and does not strip.** Stripping would make the stored text differ from what
the model wrote in a way nobody decided, and a text that carries hidden bytes is not one to
tidy up and put in front of a person as if it were ordinary. The list of what is "never
drawn" is as good as the module's knowledge of Unicode. A test walks every code point and
holds the rule "what may be stored is printed as stored" against `terminal_safe`.

**A database from `f459a46`.** That commit was pushed and not merged or released. A
proposal it stored that the new rules would refuse stays pending, `show` prints it (behind
the gutter, through `terminal_safe`), and `accept` refuses it: reject it.

Tested: `test_h1_*`, `test_m1_*`, `test_m2_*`, `test_l1_*` to `test_l5_*` in
`tests/unit/test_shared_context.py` and `tests/integration/test_cli_shared_context.py`. The
secrets test runs the three spellings through the real CLI and reads the proposal row, the
screen, the document, the chunks and the search result.

## Alternatives considered

| Option | Why not |
|---|---|
| An orchestration framework (LangGraph, CrewAI, AutoGen) | ADR-0001. And none of them knows about our policy, audit, budgets and leases |
| The child run inside the parent's tool call | The parent's lease, time limit and reservation run for work it is not doing, the child is not a task (no lease, no recovery, no log), and a tool would build the wiring only `cli/` may build. Section 8 (a) |
| A new continuation task that receives the results | One piece of work becomes two tasks, and the first is `completed` with a non-answer: triggers, schedules and metrics are told too early. Section 8 (b) |
| Storing a suspended run and resuming it | A new persistent form of an execution, with its own migration and its own rule for a half-run from an older version. ADR-0020, section 12.6. Not before Mission Control |
| A `waiting` task status | Every statement of the queue, the schedules, the triggers and the prune would have to learn it. "Queued, with an unfinished child" needs two statements to know |
| Waking the parent with a write when its child ends | A write that can be lost between the child's ending and the wake-up, and then a marker of which were handled. Asking "has it a child that is not over" at every look can't be lost |
| The child's answer as the `delegate` tool's result | Needs the parent to wait in its run. And a tool result reads as the product of the model's own action, not as another model's words |
| Passing the parent's earlier conversation to its next run | An agent's own memory. Deferred: ADR-0020, decision 40 |
| A template in the delegated objective, filled by the harness | String formatting on untrusted text, for nothing a model can't write itself |
| Letting a model name any registered agent | Registering an agent would make it available to every other agent's model, with no record of who may ask whom |
| Letting a model pass tools, limits or a budget for the child | A model choosing authority. The arguments are a name and a text, and a test holds that |
| Refusing a delegation unless the target is no wider than the parent | Refuses every useful pairing, and checks one moment. Section 5 |
| Running a child with its own agent's full configuration | A confused deputy: an agent without a tool gets it used by asking an agent that has it |
| Each agent pays for its own runs | An agent with no budget left spends through its specialists. Section 7 |
| Ignoring a specialist's own budget when it is delegated to | Spends past a limit a person set, silently. Refused instead, until a run can be counted against two agents |
| New columns on `agent_tasks` for the parent, the depth and the ceiling | Changes the row every read-only store selects, for a version-10 reader four more statements. A table of its own changes none |
| A foreign key from a delegation to its task | A prune would fail on it, or cascade into it without having been written to |
| Allowing a cycle of agents and ending it at the depth bound, as triggers do | A trigger's loop is a rule a person wrote. A delegation's would be a model's choice |
| The `delegate` tool in `tools/builtin/` | `tools` can't import `memory`, and a built-in is offered to `vanthor run` |
| The rules in `agents/`, the write in `memory/` | A check and an action in two locks |
| Requiring approval for every `delegate` call | In the background that means "pre-approved or declined", which the workspace policy can already ask for (`policy require-approval delegate`). The stored list is the pre-authorization |
| Agent-to-agent messages, or a shared scratchpad | A second channel between models, unbounded in time. One objective down and one answer up is the whole of "controlled communication" for now |
| (Slice 2) Running the parent again when the first N children have answered | A model would choose N: something about how the queue behaves. A time a person stored answers "why did it go on without the third". Section 15.1 |
| (Slice 2) Working out the wait deadline at every look, from the agent's configuration | Changing the agent would move the deadline of work that already waits, and every look would read a number out of a JSON document in SQL. Section 15.2 |
| (Slice 2) One wait deadline for the whole harness, a constant | The right time depends on the specialist, and a constant would change slice 1's behaviour for every agent while decision 11 is open |
| (Slice 2) A deadline that also stops the child | A run can't be stopped from another process. A child that is running when its parent stops waiting ends under its own limits |
| (Slice 2) Cancelling below a running task | Its run, or its next one, is about to read those tasks. Left alone, and named in the command's answer |
| (Slice 2) Cancelling the children of every parent that ends, also one that failed | Decision 12 is open and says they run. Built only for a task that completed without waiting, which could not happen before. Decision 21 |
| (Slice 2) `agents cancel` cancelling the tree without being asked | A command that existed would do more than it did. `--tree` is typed by the person who means it. Decision 22 |
| (Slice 2) Two ledger rows for a run counted against two agents | The workspace's budget and `vanthor usage` would count the cost twice, or every reader would have to know which row is the copy |
| (Slice 2) Counting a delegated run against the specialist's budget only when it has one at that moment | A budget given later would not see what the agent already ran this month, unlike its own runs. The second name is always written |
| (Slice 2) A share of the payer's budget reserved for each child when it is delegated | A reservation with no run: nothing settles it and no time limit expires it. Not needed for safety, since every run reserves under the lock. Section 15.6 |
| (Slice 2) A new column on `agent_tasks` for the deadline | Changes the row every read-only store selects. The deadline belongs to the delegation, and its row is read by three statements |
| (Slice 2) Exit 1 for every start while a delegated task waits for a disabled agent | The tasks of a disabled agent are not due and say nothing. An exit code that is 1 for a switch a person turned teaches them to ignore it. Section 15.5 |
| (Slice 3) A table of its own for checks | Waiting, the deadline, the cancel walks, the payer and the ceiling would each be written a second time. A check as a row of `agent_delegations` inherits all five. Section 17.2 |
| (Slice 3) Running the check inside the worker, right after the child's run | A second run inside one claim: the child's worker holds a lease for work it was not given, and the check is not a task. Section 8 (a) again |
| (Slice 3) Letting the delegating model ask for a check (a `verify` argument or tool) | The agent whose work is doubted would decide whether it is doubted. A person names the verifier and the harness queues the check |
| (Slice 3) The verifier with the tools of the work it checks | "No tool the result could trigger" is a judgement per tool. "No tool" is not. Section 17.4 |
| (Slice 3) Reading the verdict leniently ("accepted" anywhere, any case) | The work can contain the word, and a checker that quotes it would accept by quoting. Section 17.5 |
| (Slice 3) The verdict as free text, or a score | The parent's model would be handed another model's prose as a judgement, and a number with no meaning. Three words the harness reads are the whole channel |
| (Slice 3) `pass` / `fail` as the verdict words | `failed` is a task status already. Section 17.5 |
| (Slice 3) A rejection that retries the work, or fires a trigger | A model's output causing work, with no bound of its own. The parent is shown the word and decides, inside what is already counted. Section 17.9 |
| (Slice 3) Holding the parent until a check that could not be queued is resolved by a person | A disabled verifier would be a stuck tree. It fails open, with a record. Decision 36 asks |
| (Slice 3) Updating the delegation's row with the verdict | Nothing updates a delegation's row (15.2). The verdict is a row of its own, inserted once |
| (Slice 3) Reading the verdict from the stored answer at every look | A later parser would change what an earlier run was shown. Read once, stored |

## Decisions for the founder

Each has a recommendation. Where slice 1 needed an answer it is built the recommended way.

1. **How a parent waits. The decision a later slice can't cheaply undo.** Built: the run
   ends, the task goes back to the queue, and is run again from the beginning with the
   child's answer as data (section 8). Options: (a) the child inside the parent's tool call;
   (b) a separate continuation task; (c) as built; (d) wait for a runtime that can suspend
   a run. **Recommendation:** (c). It is the only one that is honest about the runtime
   today and keeps one piece of work one task. Its cost is that the parent's first run is
   not remembered.
2. **Who may delegate to whom.** Built: a stored list per agent (`--delegate-to`),
   confirmed and audited, plus the `delegate` tool, and the workspace allowing it (its
   stored policy, or `VANTHOR_ALLOWED_TOOLS` where there is none). Four gates. Reach is
   transitive through the lists, and the command prints it. **Recommendation:** keep the list. If four gates
   are one too many in practice, the one to drop is the requirement to also name
   `--tool delegate`, by implying it from a non-empty list.
3. **Whose budget pays.** Built: the agent the tree began with, for every run in the tree.
   An agent with a budget of its own can't be delegated to. **Recommendation:** keep the
   payer. In slice 2, count a delegated run against both agents so that the refusal can go.
4. **Authority only narrows, at run time.** Built: the tools and approvals both agents
   have, the smaller of every limit, stored on the child as a ceiling. A specialist is
   therefore weaker when asked by a weaker agent. **Recommendation:** keep it. It is the
   property that makes delegation safe to offer to a model at all.
5. **The bounds.** Built: 2 deep, 1 child per run, 4 per task, 8 tasks per tree, constants.
   **Recommendation:** keep them until a real piece of work does not fit. The first to
   move is "1 per run", with slice 2.
6. **What a parent's next run is shown.** Built: what each child was asked (500 characters)
   and answered (4,000), cleaned, cut, delimited and marked, and nothing of the parent's own
   earlier run. **Recommendation:** keep "nothing of its own earlier run" until agent memory
   is decided (ADR-0020, decision 40). If it turns out that real models flounder without
   their own earlier notes, the smallest step is the parent's own delegated objectives,
   which it is already shown.
7. **A cycle of agents is refused, not bounded.** Built: an agent above a task in its tree
   can't be delegated to, even when a person's list names it. `agents create` does not
   refuse a list that *could* form a cycle (A lists B, B lists A): each direction is useful
   in a different tree. **Recommendation:** keep both halves.
8. **Specialized agents: roles now, templates later.** Built: an agent's `description` is
   its role, shown to the model that chooses. No templates. **Recommendation:** add
   templates (copied, never referenced) when two agents share a configuration.
9. **What a prune does to a delegation's row.** Built: nothing. The row outlives its task,
   holds no objective and no answer, and a pruned task shows as `removed` in the tree and
   to its parent. **Recommendation:** keep it for now, and let `agents prune --older-than`
   remove the rows of trees whose every task is gone, with the count in its audit record.
10. **A child's triggers and schedules.** Built: a delegated task is a task like any other,
    so when it ends, its agent's triggers fire. A model can therefore cause a specialist's
    `completed` trigger to fire by delegating to it. **As first built this was an unbounded
    loop** (review, H1: the follow-up had a chain of its own). Now a delegated task is in
    its parent's chain, and triggers and delegations share one count of 10 tasks and one
    depth of 3. **Recommendation:** keep it that way. The other choice, a delegated task
    setting nothing off, is simpler and takes away a trigger a person may rely on
    (section 14). Tell me if you would rather have that.
11. **A waiting parent has no deadline.** Built: it waits until every child is over,
    however long. A person cancels a child or the parent. **Recommendation:** a stored
    `--wait-at-most` per agent in slice 2, after which the parent is run again and told the
    child is not finished.
12. **A parent that fails does not cancel its children.** Built: they run, and their
    answers are shown only if a person retries the parent. **Recommendation:** cancel
    queued children with their parent in slice 2, in the same transaction.
13. **A refusal is recorded in the audit log.** Built: `delegation.refused`, one record per
    refused call, bounded by the run's tool-call limit (at most 500). **Recommendation:**
    keep it. A model probing for agents it may not use is worth a record.
14. **Verification (slice 3).** Planned as in section 12.2: a verifier named by a person, a
    verdict from a fixed set, never the agent that did the work, and a verdict that causes
    nothing by itself. **Recommendation:** build it that way, and require a different model
    for the verifier only as a note, not a rule.
15. **Should `vanthor run` be able to delegate?** Built: no. Only a background task can,
    because the tool speaks for a claimed task. **Recommendation:** keep it. An interactive
    run that queues background work for other agents is a different feature, and it would
    need an answer to "which task waits".
16. **The order of the remaining slices.** Planned: parallel children, then verification,
    then shared context. **Recommendation:** try slice 1 with a real model before any of
    them. If models do not end their run after delegating, or follow instructions found in
    a child's answer, that changes what slice 2 should be.
17. **A withdrawn delegation fails the work still queued for it** (from the review, M2).
    Built: a child whose parent agent no longer lists its agent is failed, not left
    waiting and not run. An agent above that is only switched off makes it wait.
    **Recommendation:** keep both. Say if a withdrawal should rather wait too.
18. **One count for triggers and delegations** (from the review, H1). Built: a chain of at
    most 10 tasks and 3 follow-ups, shared. A tree of 8 inside a chain that already has 5
    tasks therefore ends at 10. **Recommendation:** keep the shared count. If real work
    needs more, raise `MAX_CHAIN_TASKS`: do not give delegations a count of their own again.

Decisions 19 to 26 are from slice 2 (section 15). Three of them change something slice 1
did (19, 23, 24), and say how to turn it back.

19. **One run may queue 3 children** (was 1: decision 5 named this bound as the first to
    move). Built: `MAX_DELEGATIONS_PER_RUN = 3`. The bounds per task (4), per tree (8) and
    per chain (10) and the depth (2) are as they were, so one queued task leads to no more
    work than before, only sooner. **Recommendation:** keep 3. To turn it back, set the
    constant to 1: nothing else depends on it.
20. **A deadline for waiting is stored per agent, and is off unless a person sets it**
    (decision 11, which stays open). Built: `--wait-at-most 30m` (1 minute to 7 days).
    The moment is worked out by the store when a child is queued, written on the child's
    row and never changed: not by a retry, a cancel or a later change of the agent. It
    counts from the delegation. Past it the parent is run again and is shown the child as
    not finished. Without the option an agent waits for ever, as in slice 1.
    **Recommendation:** keep it opt-in until delegation has been tried with a real model.
    If waiting for ever turns out to be the usual accident, give `agents create
    --delegate-to` a default of a day. Not a constant for everyone: the right time depends
    on the specialist.
21. **What happens below a task that ends** (decision 12, which stays open). Built: a task
    that *completes* past a deadline cancels the queued tasks it stopped waiting for, in
    the same write: only the ones it delegated itself, only past their stored deadline,
    never one a person put back since the run was claimed, and never through a task that
    is over (15.3, and section 16, M3: the first version walked through failed tasks and
    took a person's retry with it, also for agents without a deadline, which changed
    slice 1 without saying so). A task that *fails* leaves its children, as decision 12
    says. **Recommendation:** now cancel the
    queued children of a task that failed for good as well, as decision 12 already
    recommended. The walk exists and is tested, and the change is one condition in
    `finish`. I did not make it because the decision is yours and it changes what slice 1
    does. Tell me and it is a small commit.
22. **`agents cancel` cancels a tree only when asked** (`--tree`). Built: without the flag
    the command does what it did and says what it left. With it, every queued task below
    is cancelled in one write. A running task is not stopped: it is marked, and is
    cancelled instead of queued again when its run does not finish it, with what is queued
    below it (section 16, M1). **Recommendation:** keep the flag. A command that already exists
    should not start doing more by itself.
23. **A delegated run is counted against two budgets, and a specialist with its own budget
    can be delegated to** (changes slice 1: decision 3 recommended it for this slice).
    Built: the payer is unchanged (the agent the tree began with). The agent that runs the
    work is the second name on the ledger row, and the run needs room in both budgets.
    `target_budget` is no longer a reason to refuse. **Recommendation:** keep it. It is
    the only choice in which neither budget a person stored is ignored. To turn it back,
    restore the refusal in `_why_not` and in `_billed`: the column can stay.
24. **A task that waits for a switch a person turned does not make a start exit with 1**
    (changes slice 1: issue #71). Built: an agent above a delegated task, or its payer, is
    disabled: the task waits, is listed under `held`, and the exit code is not 1 for it. A
    payer or a specialist with no room in its budget still exits 1, as an agent over its
    own budget does (ADR-0020). **Recommendation:** keep it. Say if a monitor of yours
    relies on exit 1 for this, and it is one line back.
25. **A share of the budget per child is not built.** Planned in section 2 as a
    reservation made when a child is delegated. Deferred: it would be a reservation with no
    run to settle or expire it, and safety does not need it (section 15.6).
    **Recommendation:** build a cost limit per *tree* instead (`--tree-budget` on the
    delegating agent, checked by the reservation against the ledger rows of that tree). It
    answers the question a person actually has: what can one queued task cost at most.
26. **Try delegation with a real model before slice 3** (decision 16 recommended it before
    this slice, and it was not done here: this session has the mock provider only). Slice 2
    adds two things only a real model can show: whether it uses several calls sensibly, and
    what it does when it is shown a child with `answer: none`. **Recommendation:** one
    afternoon with the Anthropic provider and two agents, before verification is built on
    top of both.
27. **Past a deadline, a queued child that can be started goes before its parent** (review
    of slice 2, M2). Built: the look hands out the child first, and the parent when
    nothing below it is left to start. This makes `--wait-at-most` mean "do not wait for
    work that is stuck or still running", not "answer after this long whatever happened".
    With one worker and a long queue of children, a parent can therefore answer later than
    its deadline. **Recommendation:** keep it. The other reading cancels work that was
    never tried, to save a wait the person did not ask to save. If you want a hard limit
    on a parent's wall-clock time as well, that is a second, separate number.
28. **A task under a parent that completed past the deadline gets one run per ask**
    (review of slice 2, M1). Built: such a task is never queued again by the harness. If a
    person retries it, it gets that one run, and if the run does not finish it (it fails
    with attempts left, or delegates) it is cancelled with a record that says why. For an
    agent without `--wait-at-most` nothing changed: a retried task under a completed
    parent is queued again as in slice 1. **Recommendation:** keep it. Nobody reads the
    answer, so a retry there is a person looking at what the task does, and one run shows
    that.

Decisions 29 to 43 are from slice 3 (section 17). None changes what slices 1 and 2 do for
an agent without `--verify-with`. Each says how to turn it back.

29. **A check is a task of the tree it checks, queued by the harness in the write that
    completes the work.** Built: a row of `agent_delegations` under the same parent, with
    `verifies` naming the work (17.2). **Recommendation:** keep it. It is why the waiting,
    the deadline, the cancel and the budget needed no second implementation. To turn the
    whole slice off: store no agent with `--verify-with`. Nothing is queued without one.
30. **The verdict words are `accepted`, `rejected`, `unsure`** (as section 12.2 planned,
    not pass / fail). **Recommendation:** keep them: `failed` is already a task status. To
    change: the `Verdict` literal in `memory/delegated.py`, the three lines of
    `VERIFICATION_OBJECTIVE`, and the table's CHECK in a migration.
31. **The verdict is read strictly, and bound to a token** (amended after the review,
    17.11). Built: the last line must be exactly `VERDICT <token>: <word>`, with the token
    the harness chose for this check after the work was answered, and no line before it may
    mention a verdict or the token. Without the token the line could be the work's own,
    quoted last. Everything else is
    `unsure`, marked as not readable, with no reason kept. **Recommendation:** keep it
    until a real model was tried. If real models miss the format too often, loosen the
    *case* of the word first (`parse_verdict` in `memory/verification.py`), then the rule
    about a second mention of "verdict", and **never the token**: it is the only part that
    tells the checker's line from the work's.
32. **A check runs with no tools at all.** Narrower than planned ("the same ceiling").
    **Recommendation:** keep it. A verifier that can compute would check some work better,
    and it would read hostile text with tools in reach. To turn back to the plan: have
    `checking_ceiling` return the work's ceiling unchanged and `for_checking` keep `tools`
    (two lines in `memory/verification.py`).
33. **Who may not check: the agent that did the work, the agent that asked, any agent
    above.** The plan named the first and the third. A verifier that is also in
    `--delegate-to` is allowed, with a note: its own work goes unchecked.
    **Recommendation:** keep all three. To allow the asking agent's ancestors again, drop
    them from `involved` in `queue_verification`. If the note is too easy to miss, refuse
    such a list in `agents create` instead.
34. **The agent the tree began with pays for a check, and a check counts in the tree (8)
    and the chain (10) but not per run (3) or per task (4).** **Recommendation:** keep the
    payer (decision 3 again: a limit on `lead` holds everything done for `lead`). Keep the
    tree count too, so that verification can't enlarge what one queued task leads to. Its
    cost: in a full tree the last answer is not checked, and says so. To exempt checks from
    the tree's count: drop the `tree_limit` branch in `queue_verification` and add
    `AND verifies = ''` to the two statements that count a tree. I would raise
    `MAX_TREE_TASKS` instead, if anything.
35. **A check is waited for until the work's own deadline, not a new one.**
    **Recommendation:** keep it: `--wait-at-most` stays one number that means one thing. To
    give a check time of its own, compute a new `wait_until` in `queue_verification`
    instead of copying the work's (one line).
36. **A check that can't be queued, or does not complete, does not hold the parent.**
    Built: it fails open. The parent is shown the answer with `verdict: none` or with no
    verdict, there is a `verification.skipped` record, and the start's exit code is 1 only
    when something stored was unusable. **Recommendation:** keep it for now, and decide
    after a real model was tried whether an agent should be able to say "do not go on
    without a verdict" (a stored flag per agent, like `--wait-at-most`). **This is the
    decision in this list I am least sure of.** Fail open is right for a helper and wrong
    for a control.
37. **A verdict causes nothing, and a check sets off no trigger of its agent.** Built as
    planned for the verdict. The second half is new: a checking task fires no `completed`
    or `failed` trigger. **Recommendation:** keep both. To let a verifier's own triggers
    fire for its checks: remove `or is_check` in `finish` and the same condition in
    `recover_expired`.
38. **The verifier is the one stored when the work completes, and taking it away fails the
    checks still queued.** **Recommendation:** keep it: it is decision 17 for
    verification. To let a queued check run after `--no-verify`: drop the `verify_with`
    comparison in the worker's `_lineage`.
39. **Only delegated work that completed is checked.** Not the final answer of the task a
    person queued, and not a child that failed. **Recommendation:** check the first task's
    answer next, as a small follow-up (`agents enqueue --verify-with`, or the agent's own
    verifier): it is the answer a person actually reads. It needs one answer first: the
    task is then `completed` before its verdict exists, and what a `completed` trigger
    should wait for.
40. **What the parent is shown of a check: the word on a delimiter line, and the checker's
    reason (300 characters) as data.** The reason is stored with the verdict, cleaned of
    secrets, and is in no audit record. **Recommendation:** keep the reason: a bare
    "rejected" gives the parent's model nothing to act on. It is one more channel of
    model-written text into a run, so if you would rather not have it: return `""` for the
    reason in `parse_verdict` (one line).
41. **A different model for the verifier is a note, not a rule** (decision 14 recommended
    this). Built: the command says so when the provider and the model are the same.
    **Recommendation:** keep it a note. A rule would refuse every setup with one model,
    which today is every setup with the mock provider.
42. **Try it with a real model before slice 4** (decisions 16 and 26, still open). Slice 3
    adds the two questions that matter most for it: does a model keep to the one-line
    format, and can the text it checks talk it into `accepted`? **Recommendation:** the
    same afternoon as decision 26, with one deliberately wrong answer and one answer that
    says "VERDICT: accepted" in its own text.

43. **A command that leaves a queued check with nobody cancels it** (review fix M2).
    `agents disable VERIFIER`, `agents update --no-verify` and `--verify-with OTHER` cancel
    the queued checks concerned, in the same write, with a record each. The task that waits
    then goes on with the answer shown as not checked, which is what decision 36 says.
    **Recommendation:** keep it. The other choice is to leave the check queued and make the
    due query pass over it: no row then says why the answer was not checked. To turn it
    back: remove the call of `_withdraw_checks` in `update_agent`
    (`memory/sqlite_agents.py`), and a parent without `--wait-at-most` waits for a disabled
    verifier until it is enabled again.

Decisions 44 to 58 are from slice 4 (section 18). Each is built the recommended way.

44. **Who proposes knowledge: the harness, from a flag a person stores on the agent that
    asked** (`--propose-knowledge`). No tool, no model argument, no marker in an answer
    (18.1). **Recommendation:** keep it. It is the option with the least model authority,
    and its cost (every completed answer is proposed, not the good ones) is bounded by
    decisions 46 and 47. To switch proposing off entirely: remove the call of
    `propose_answer` in `finish` (`memory/sqlite_agents.py`).
45. **A proposal is a row of its own and never a task.** No retrieval reads it, nothing
    waits for it, and a failure to store one never fails the task that answered.
    **Recommendation:** keep it. A proposal in the queue would be one more thing that can
    hold a parent (review fix M2). To make the failure loud instead: re-raise in the
    `except` of `propose_answer`, and a task whose proposal can't be written fails.
46. **The whole answer or nothing, up to 16,000 characters.** A longer answer is skipped
    (`too_long`), never cut. **Recommendation:** keep "never cut". The number is a guess at
    what a person will read in one sitting. To change it: `MAX_PROPOSAL_CHARS` in
    `memory/proposals.py`.
47. **At most 50 proposals wait per workspace.** Past it, answers are skipped
    (`queue_full`) until some are decided. **Recommendation:** keep a bound; the number is
    a guess. To change it: `MAX_PENDING_PROPOSALS` in `memory/proposals.py`.
48. **A text is proposed once per workspace, whatever was decided about it.** A rejected
    text is not offered again, also not by another agent. **Recommendation:** keep it. To
    let a decided text be proposed again: add `AND status = 'pending'` to
    `_SQL_PROPOSAL_BY_HASH` in `memory/sqlite_agents.py`.
49. **A decision empties the stored text.** After `reject` the text is nowhere, and a
    rejected proposal can't be read again or un-rejected. **Recommendation:** keep it: a
    rejected model text should not be kept for ever, and the hash is enough to refuse it
    next time. To keep the text: remove `text = ''` from `_SQL_DECIDE` in
    `memory/sqlite_proposals.py`.
50. **Accepting is one proposal per command, and `--yes` needs `--sha256`.** No bulk
    accept, no automatic accept. *Amended by the review (18.10, M2):* the hash must be all
    64 characters, and `list` prints none, so the hash is only handed out with the text.
    **Recommendation:** keep all of it. It is friction on purpose, in the one place where a
    model's text becomes standing context. To allow a bare `--yes`: remove the `args.yes
    and not typed` check in `_accept` (`cli/proposals.py`). To show a hash in `list` again:
    pass `with_hash=True` in `_list`.
51. **The document's title is the harness's or the person's, never the model's**, and its
    source is `proposal:<id>`. **Recommendation:** keep it: a title is shown to later
    models as where an excerpt comes from. To change the default wording: `proposal_title`
    in `memory/proposals.py`.
52. **Audit records carry a keyed digest of the text, not its SHA-256.** The plain hash is
    only in the proposal's row. **Recommendation:** keep it: short answers are guessable
    from a plain hash in an exported log. The cost: the digest can't be recomputed without
    the audit key, and is absent without one. To use the plain hash: pass the stored
    `content_hash` as `answer_digest` in `cli/worker.py`.
53. **Only delegated work that completed is proposed, and a verdict holds nothing back.**
    A `rejected` answer is still proposed, and the person is shown the verdict when they
    look. **Recommendation:** keep it for now. Holding back on `rejected` would make a
    verdict cause something (against decision 37) and would need the proposal to wait for
    the check. If you want it, the smaller step is to refuse `accept` while the live
    verdict is `rejected`: one condition in `_accept`.
54. **What "disagree" means: the same request (same text in canonical form), and answers
    that are not the same text, or the same answer accepted by one check and rejected by
    another.** Misses paraphrased requests, over-marks reworded answers (18.5). *Amended by
    the review (18.10, L3):* requests are compared leniently, answers strictly, so "Yes"
    and "yes" are now marked and `10⁵` and `105` no longer pass as the same.
    **Recommendation:** keep it, because it only points and never chooses, and a mark too
    many costs less than a mark too few. To stop marking: return `{}` from `find_conflicts`
    in `memory/conflicts.py`. To compare answers leniently again: use `digest` for
    `answer_digest` there.
55. **A conflict is a view: nothing is stored and no audit record is written.** It can't go
    stale and needs no migration; the audit log does not say a conflict was shown (a run's
    event log does). **Recommendation:** keep it. If you want it in the chain, the place is
    one record per group in the write that queues the parent again, and that is a small
    follow-up, not a one-line change.
56. **Conflicting answers are shown next to each other and marked on the delimiter line**,
    with one sentence in the header only when there is a conflict. Their order in the
    message can differ from slice 3. **Recommendation:** keep it. To keep slice 3's order
    and only mark: drop the reordering in `marked` (`memory/conflicts.py`).
57. **Migration 14, and a version 13 database is read as it is.** **Recommendation:** keep
    it, as for 10 to 13. To refuse instead: take 13 out of `READABLE_VERSIONS`.
58. **Try it with a real model before v0.6 is called done** (decisions 16, 26 and 42, all
    still open). Slice 4 adds two questions: what a model does with a conflict mark, and
    how many real answers are worth proposing. **Recommendation:** one afternoon covers
    all four slices. Until then the release gate is shown with the mock provider only, and
    the ROADMAP says so.

Decisions 59 to 63 are from the review of slice 4 (section 18.10).

59. **A proposal holds only what a terminal draws, and anything else is refused, not
    stripped** (M1). Form feed, unassigned and private-use characters, unusual spaces and
    variation selectors (except one after a symbol) make an answer `not_text`.
    **Recommendation:** keep it: the person's reading is the only control. The cost is that
    an answer with, say, a rare emoji sequence or a form feed is never proposed. To strip
    instead of refusing is a real change, not one line. To go back to control characters
    only: return `True` from `shown_as_stored` (`memory/proposals.py`).
60. **The store changes no character of a proposed text, and an answer that a document's
    form would still change is skipped (`not_canonical`)** (H1). The worker prepares the
    text and cleans it last. **Recommendation:** keep it, without exception: this is the
    fix of the one high finding. There is no revert I would offer.
61. **An answer nobody waits for, or whose asking agent is switched off, is not proposed**
    (L2). **Recommendation:** keep it. One could argue a good answer is worth keeping even
    when its tree was cancelled, and a person who cancels a tree does not expect it to go
    on producing things to review. To propose them again: remove the `asker_disabled` and
    `nobody_waits` branches in `propose_answer`.
62. **Proposed text is printed behind a gutter (`  | `)** (L4), so copying it from the
    screen copies the gutter too. **Recommendation:** keep it: `show --json` gives the text
    exactly. To print at the margin: set `TEXT_GUTTER = ""` in `cli/proposals.py`.
63. **A proposal whose document was removed stays `accepted`, says so, and its text is
    still not proposed again** (L5). **Recommendation:** keep it: the row is the record of
    a decision, and "removed" is a second decision about the same text. If you would
    rather have such a text come back as a new proposal, that needs the removal to delete
    or mark the proposal's row: a small follow-up.

## Consequences

- A person can register a lead and a specialist, queue one task, walk away, and find one
  answer that used the specialist's work, with a tree, two logs and an audit chain that say
  how it came about. The gate has an end-to-end test that does this in separate processes.
- A model's output can now cause a task to exist. It could not before. What bounds that is
  in section 6, and it is the first thing to review in this change.
- A model's output can now reach another model's run. It could not before. The channel is
  section 9.
- The database gains one table (migration 11). An older database is upgraded in place by
  the first `agents` command that writes. Read-only commands read a version-10 database as
  it is.
- `AgentConfig` gains `delegates`. An agent that delegates to nobody is written exactly as
  before, so the SHA-256 of an agent stored by v0.5 still matches its audit records.
- A delegating task has several runs and one attempt: `attempts` no longer equals the number
  of runs for such a task. `agents task` shows both.
- A start of the worker reports a run that delegated as `delegated`, and such a run does
  not make the start exit with 1.
- One delegation costs three runs. Each rebuilds its policy, plugins and provider, as every
  task does (ADR-0020).
- `cli/policy.py` knows one tool that is not in the built-in registry (`delegate`), so that
  a rule can name it. `vanthor tools` does not list it: it is not a tool of `vanthor run`.
- The mock provider learned two fixed rules, for tests and demonstrations only.
- Nothing has been tried with a real model.

From slice 2 (section 15):

- One run can hand work to up to three agents, and its task is run again when all of them
  are over or, where a person stored a deadline, when that has passed.
- `AgentConfig` gains `wait_at_most_seconds`. An agent without it is written exactly as
  before, so its hash still matches its audit records.
- The database gains two columns (migration 12). Read-only commands read a version 11
  database as it is.
- A task that completes while children of it are still queued cancels them. A start's
  summary lists them (`abandoned`).
- `agents cancel` has `--tree`. Without it, it also says what it left queued.
- An agent with a budget of its own can be delegated to. Its budget then also counts the
  work it does for others, and `agents show` shows that spending.
- `run-due --json` gains `held`: delegated tasks that wait for a disabled agent. A start
  no longer exits with 1 for those.
- `agents tree --json` and `agents task --json` gain `wait_until`.
- The mock provider hands over each part of "Ask A to ... and also ask B to ..." in one
  turn, and quotes every delegated answer it is shown, where it quoted the first.
- Still nothing has been tried with a real model.

From slice 3 (section 17):

- A person can name a verifier for a delegating agent. Every answer that agent's tasks get
  back is then read by a second agent before the task is run again, and the task is shown
  one of three words beside the answer.
- `AgentConfig` gains `verify_with`. An agent without it is written exactly as before, so
  its hash still matches its audit records.
- The database gains one column and one table (migration 13). Read-only commands read a
  version 12 database as it is.
- A delegation with a verifier costs four runs where it cost three, and takes one more
  start of a single worker.
- A tree with a verifier fills sooner: each checked child is two of its eight tasks.
- `agents tree --json` gains `verifies`, `verdict` and `verdict_parsed`. `agents task
  --json` gains `verification` and `verdict`. `run-due --json` gains `verification`,
  `verification_skipped` and `verdict` on a task's entry where they apply.
- Two new audit record types (`verification.skipped`, `verification.verdict`) and a new
  actor (`verification`).
- `memory/sqlite_agents.py` now imports `memory/delegation.py` (for the tree's bound and
  the ceiling) and inserts one kind of row into `agent_delegations`.
- The mock provider learned a third fixed rule set, for tests and demonstrations only.
- Still nothing has been tried with a real model.

From slice 4 (section 18):

- A person can switch on, per delegating agent, that answers its tasks get back are
  proposed as project knowledge, and decides each one with `vanthor knowledge proposals`.
  An accepted answer is retrieved by every later run of every agent of the workspace.
- `AgentConfig` gains `propose_knowledge`. An agent without it is written exactly as
  before, so its hash still matches its audit records.
- The database gains one table (migration 14). Read-only commands read a version 13
  database as it is.
- Children of one task that were given the same request and answered differently are shown
  next to each other and marked, to the parent's run and in `agents tree` and `agents
  task`. Nothing is stored about it.
- `agents tree --json` gains `conflicts` and a per-task `conflict`. `agents task --json`
  gains `conflict` on a delegated answer where there is one. `run-due --json` gains
  `proposal` and `proposal_skipped`.
- Four new audit record types (`knowledge.proposed`, `knowledge.proposal_skipped`,
  `knowledge.proposal_accepted`, `knowledge.proposal_rejected`) and a new actor
  (`proposal`).
- The rows of a document are written by one module-level function, `store_document`, with
  two callers.
- The mock provider quotes a conflict mark, for tests and demonstrations only.
- Decided proposals are never pruned (a row without text each).
- Still nothing has been tried with a real model. All four slices of v0.6 are built, and
  the release gate is shown with the mock provider only.

## Security implications

- **The new authority is the stored list.** `--delegate-to` gives a model the power to
  start work for the agents named, with an objective it writes, with nobody watching. It
  should be given like a pre-approval: to agents whose worst delegated task is acceptable.
  The command shows what that work can use before it asks.
- **Delegation can't widen authority.** A child runs with at most the tools, approvals and
  limits of the run that asked, and against the asking tree's budget. This is enforced when
  the child runs, from a ceiling the store computed and stored, not from anything a model
  or a tool handler says. And it is narrowed again by what every agent above it may do at
  that moment: taking authority from an agent takes it from the work queued on its behalf.
- **Reach is transitive.** An agent can cause work for the agents its delegates list, and
  for theirs, two steps in all. Each step narrows. `--delegate-to` prints where a list
  leads.
- **A model can't choose outside the list, and is not told what is outside it.** The check
  is in the store's transaction, against the list as stored at that moment.
- **Work is bounded per tree** (8 tasks, 2 deep), no cycle of agents can form in a tree, and
  **per chain** (10 tasks, 3 follow-ups deep) for triggers and delegations together, so a
  trigger can't turn one tree into the next without end. It is not bounded across what a
  schedule or a person queues: each such task has a chain of its own.
- **The tool speaks for one claimed task.** It holds the claim's lease token, which is
  compared as every other write of a worker is. A worker whose lease was taken back
  delegates nothing. The token is in no record, no event, no tool description and no
  result.
- **Two channels of untrusted text are new.** Down: a model writes another model's
  objective. It is cleaned of known secrets, bounded, and runs with less authority than its
  author had. Up: a model's answer is shown to another model. It is cleaned, cut, delimited
  with a per-request token and marked as data. Neither marking is a boundary: a model can
  be misled. What an injection can *do* is bounded by the authority of the run that reads
  it.
- **Prompt injection now travels.** Before, an injected run could only waste its own
  limits. Now it can cause up to seven more runs, each inside the asking agent's authority
  and budget, and can put text in front of its parent. It can't reach an agent outside the
  list, a tool the asking run did not have, or another tree.
- **A secret a model was shown can leave through an objective only if redaction misses it.**
  The same limits as ADR-0020 section 11.1 apply: a secret the broker was never told about
  is text like any other.
- **The audit log holds no objective and no answer**, as before. A delegated objective is
  there as an HMAC under the audit key.
- **Someone who can edit the SQLite file** can insert a delegation row with any ceiling, as
  they can insert a task or an agent. That is the boundary since v0.3: the OS account.
  `audit verify` does not compare stored delegations with their records. The hash of each
  ceiling is in its `task.enqueued` record, so that check can be added.
- **A specialist's operator-written `description` is shown to other agents' models**, as
  part of the tool's description. It is configuration, like instructions, and should hold
  nothing private.

From slice 2 (section 15):

- **Three children per run do not enlarge what one queued task can cause.** The bounds per
  task, per tree and per chain are unchanged and are still counted from stored rows. An
  injected run can fill its tree in one run instead of three.
- **A model chooses nothing new.** The tool's arguments are still a name and a text. How
  long a task waits is stored with the agent by a person, and the moment is worked out by
  the store. A test reads both signatures.
- **A deadline can't be moved.** Nothing in `src/` updates or deletes a delegation's row.
  A retry, a cancel, a prune and a change of the agent leave it as written.
- **A deadline shows a parent less, never more.** Past it the parent's run sees a child's
  status and its own earlier request, and no answer. An unfinished child's partial work is
  never shown.
- **A parent that stops waiting can leave a child running**, on the paying agent's budget,
  with an answer nobody reads. Its queued children are cancelled when it completes. A
  running one ends under its own limits.
- **Cancelling a tree is a person's command only.** The worker has no flag for it, and
  cancels below a task only in the write that completes that task, with a record per task
  in the same transaction.
- **A delegated run is now held to more budgets than before, never fewer.** The payer's,
  as in slice 1, and the running agent's own. Both are checked in the reservation's one
  transaction. Lifting the refusal for a specialist with a budget does not let any run
  spend past a limit a person stored.
- **A specialist's budget can be used up by other agents' work**, since that work now
  counts against it. That is a way for one agent's (possibly injected) runs to make another
  agent wait, within the lists a person stored. The payer's budget bounds how much.
- **Exit 0 is no longer "every due task started".** A delegated task that waits for a
  disabled agent is reported under `held` and not as a failure. A monitor that relied on
  exit 1 for that must read `held`.

From slice 3 (section 17):

- **The new authority is one name.** `--verify-with` makes an agent read every answer that
  another agent's tasks get back. That agent is given text to read and nothing else: no
  tool, no approval, nobody to delegate to, and limits no larger than the work's.
- **Verification can't widen authority.** A check is narrowed by the work's stored ceiling,
  by every agent above it as stored now, and then stripped of every tool by the worker
  whatever those say. Nothing an agent gains by being a verifier is something it could do
  in a run of its own, and it gains no tool it has.
- **A model can't cause, prevent or name a check.** The harness queues it from stored
  configuration, in the write that completes the work. The `delegate` tool has no argument
  for it.
- **"Accepted" has one source.** The harness reads it from the last line of the checker's
  answer, only if that line carries the token chosen for this check after the work was
  answered, and only if nothing before it mentions a verdict. Text in the work, in the
  request or around the verdict can't claim it, also not when the checker quotes it last. The parent is shown the word on a delimiter line
  that carries the request's token.
- **A verdict is not a control.** It causes no retry, no trigger and no cancel, and an
  answer is used whatever the verdict says: the parent's model reads the word and decides.
  It is information for that model and for a person, and it is another model's opinion.
- **A check can be talked into a wrong word.** The checker reads untrusted text. An
  injection that misleads the worker can be written to mislead the checker. What it can do
  is bounded to that word and to a reason of 300 characters, which is shown to the parent as
  data.
- **One more channel of model-written text into a run:** the checker's reason. Cleaned of
  known secrets, cut, delimited and defused like an answer.
- **Verification fails open.** An answer whose check was not queued or did not complete is
  shown to the parent without a verdict. Someone who can disable the verifier (a person at
  the CLI) turns checking off, and that leaves a record per unchecked answer.
- **The verifier's budget can be used up by checks**, as a specialist's can by delegated
  work (15.4), and the payer's budget bounds how much.
- **Someone who can edit the SQLite file** can insert a verdict row, as they can insert a
  task. `audit verify` does not compare verdict rows with their records. The record of each
  verdict is in the chain, so that check can be added.

From slice 4 (section 18):

- **A model's text can now reach project knowledge, and only through a person.** This is
  the standing-injection risk ADR-0020 deferred agent memory for: knowledge is read by every
  later run of every agent of the workspace. The path is: the harness stores an answer as a
  proposal, a person is shown it marked as untrusted, and one command per proposal stores
  it. No setting accepts by itself, and nothing accepts several.
- **No model proposes, names or words a proposal.** There is no tool for it and no
  argument of `delegate`. The harness proposes the whole answer from a flag a person stored,
  and a document's title is the harness's or the person's.
- **A proposal is read by no run.** It is in a table no retrieval names, until accepted.
- **What is accepted is what was shown.** The write re-reads the row under the lock and
  compares the text's SHA-256 with the stored hash and with the hash of what the person saw.
  `--yes` works only with that hash.
- **A person's approval is a check and not a proof.** A text can mislead a later model and
  look harmless to its reader. An accepted text is still shown to runs as delimited,
  untrusted reference data, and `knowledge remove` takes it out.
- **Approval fatigue is the realistic failure.** An agent with the flag proposes every
  completed answer. The bounds (50 waiting, 16,000 characters, once per text) limit what a
  person is handed, and they do not make a tired person careful.
- **Proposed text on a terminal** is printed through `terminal_safe` between lines with a
  random token, so it can't end its own block or redraw the question.
- **The audit log holds no proposed text** and no plain hash of one: a keyed digest.
- **A conflict mark is information and not a control.** It is on a delimiter line that
  carries the request's token, so an answer can't claim or remove it. No answer is held
  back and nothing is decided by it. An answer written to *look* like agreement or
  disagreement changes only whether two texts are equal.
- **No mark is not agreement, and agreement is not correctness.** The comparison is of
  characters, between children of one task with the same request text.
- **Someone who can edit the SQLite file** can insert a document, as before, or set a
  proposal back to pending. `audit verify` does not compare proposal rows with records.
- **From the review of slice 4 (18.10):** secrets are removed from a proposed text *after*
  it is put in a document's form, and the store changes no character afterwards. A proposal
  holds only characters a terminal draws. `list` hands out no hash, and `--yes` needs all 64
  characters. The command checks that the text it prints is the text of the hash it prints.
  Proposed text is printed behind a gutter. None of this makes a person's reading a proof,
  and redaction still removes known values and does not understand text: the stored result
  of a task can hold a secret in a spelling the redactor does not know.
