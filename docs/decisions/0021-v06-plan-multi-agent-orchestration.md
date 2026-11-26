# ADR-0021: v0.6 plan: multi-agent orchestration

- **Date:** 2026-11-26
- **Status:** Proposed. Slice 1 (the release-gate core: delegation) is implemented with this
  ADR on `feat/v06-plan`. Slices 2 to 4 are planned here and not built. Nothing under
  "Decisions for the founder" is decided: each is built the recommended way where slice 1
  needed an answer, and is easy to change.
- **Deciders:** claude (plan, slice 1), founder (everything under "Decisions for the founder")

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
| **2. Parallel children and waiting** | More than one child per run. What a parent is shown when some children are over and one is not (wait for all, a deadline, the first N). Cancelling a tree: cancelling a parent cancels its queued children. A share of the budget per child, reserved when it is delegated. Charging one run to two agents' budgets, so that a specialist with a budget of its own can be delegated to | Planned |
| **3. Verification** | A verifier agent, named by a person per delegating agent, that is shown a child's answer and the objective and answers with a verdict from a fixed set. The verdict is what the parent is shown beside the answer. The verifier is never the agent that did the work and has no tool that the work's result could trigger | Planned: section 9 |
| **4. Shared project context and conflict resolution** | Agents of one workspace already share project knowledge (v0.3). What is new: a child's answer becoming knowledge others can retrieve (a person's decision per document, never automatic), and what happens when two children answer the same question differently (the parent is shown both, marked as in conflict: it is not resolved by the harness) | Planned: section 10 |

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
| Independent verification | Slice 3 |
| Shared project context | v0.3 knowledge is per workspace, so agents of a workspace already share it. Writing to it: slice 4 |
| Controlled communication | Slice 1: the one channel between agents is a delegated objective going down and an answer coming up, both cleaned, bounded and marked. There is no agent-to-agent message and no shared scratchpad |
| Resource allocation | Slice 1: one payer per tree, and limits that only narrow. Shares per child: slice 2 |
| Conflict resolution | Slice 4 |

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
| **Per run.** Children one run may queue | 1 | A fan-out in one run. More than one is "parallel work": slice 2 |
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
| The running agent's own `budget_day` / `budget_month` | **Not supported in slice 1:** an agent that has one can't be delegated to |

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
slice 2. And a parent that failed after delegating leaves a child that still runs: its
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

**12.2 Independent verification (slice 3).** A verifier is an agent a person names per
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

**12.4 Shared context and conflicts (slice 4).** Agents of one workspace already retrieve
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
