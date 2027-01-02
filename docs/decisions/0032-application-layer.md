# ADR-0032 — An application layer: one place that builds a turn

**Accepted 2026-12-27 by the founder ("New application layer"), for Phase 2,
item A2. Proposed 2026-12-22.** It changes the dependency direction of
AGENTS.md §5 and the module map of ARCHITECTURE.md by one row. Built on the
day it was accepted; what the building added is in the sections at the end.

## Context

A turn needs about twenty things put together: a model, tools, a policy, an
approver, an audit log and its key, limits, prices, a context builder, a
session store, knowledge, a spending ledger, a stop check, secrets, a
cleaner. `AgentRuntime` takes them as arguments and is the same for everyone.
The putting together is not. It is written out by hand in three places (until
A6, last section):

| Place | For |
| --- | --- |
| `_cmd_run` in `cli/main.py` | `vanthor run` |
| `Conversation.turn` in `cli/chat.py` | `vanthor chat` |
| the task run in `cli/worker.py` | a queued task |

(A fourth, smaller one in `cli/chat.py` writes a summary after a turn, and
a fifth in `cli/chat_eval.py` asks a model the questions of `vanthor chat eval`.
Corrected on 2026-12-27: the proposal had missed the fifth. Neither is a
turn of a person's, and A2 leaves both.)

That costs two things.

- **An interface other than the terminal can't have a turn.** The local
  control center (v0.10), voice (v0.13) and a phone would each have to
  import `cli`, or be a fourth copy.
- **A copy can lose something without a sign.** Most of the arguments have
  a harmless default: leave out the stop check and nothing ever stops,
  leave out the cleaner and a credential goes to the model. A1 broke the
  copies in 27 ways. One of them, a policy that is not told of
  `--deny-tool`, passed the 87 existing tests that touch it (devlog of
  2026-12-22).

The recordings of A1 also show that the copies already differ in ways nobody
decided: `run --deny-tool` still offers the tool to the model and refuses
the call, `chat --deny-tool` does not offer it.

## Decision

### 1. A package `vanthor/application`, between the interfaces and the runtime

```text
cli  (and later: control center, voice)
  → application
    → runtime → context, gateway, tools, security, observability, memory → core
```

It begins with one module, `application/turn.py`. It may import what the
runtime imports, and the runtime. It may not import `cli`, `config`,
`plugins`, `forge` or any `memory/sqlite*` module, read `os.environ`, open
a file or print. A test pins that, as for the other packages. Nothing below
it may import it.

### 2. What goes in, and what comes out

- **`Turn`**, the question: scope, text, session and (optionally) the
  revision the caller last saw, agent name, the features this turn is
  permitted, and the cancellation token. The features are named one by one:
  the tools denied, tools at all, memory, saving, streaming.
- **`TurnParts`**, what the interface opened: the provider, stores,
  approver, event sinks and so on. **No part has a default.** A caller that
  has no stop check has to write `stop_check=None`. This is the control for
  the quiet mistake above: the type checker finds what is left out.
- **`TurnResult`**: how the turn ended, the answer, usage and cost, the
  sources it was shown, each tool that ran and whether its outcome is known,
  and whether the turn is stored, kept in memory only, or not kept.

### 3. What stays where it is

- **The command line** keeps parsing, opening the database and the key
  file, building the provider, asking the person, turning Ctrl-C into a
  cancellation, every line it prints, and exit codes.
- **The runtime** keeps the loop, the limits, and the order of policy,
  audit and effect. The service builds a runtime. It does not get between
  the runtime and a tool, and it decides nothing about permission.
- **The worker** is not touched before A5.
- **What the assistant remembers** (pinned facts, summaries, recall) is
  still collected by `cli/chat.py` in A2 and handed over. A4 gives it a
  narrow interface and moves it.

### 4. How it is moved

`run` first, then `chat`, each its own commit. The recordings of A1 must
match without being written again, and the in-memory half of the parity
tests then uses the service instead of its hand-built copy. The old wiring
stays in the file until A6, and one constant chooses between the two, so
going back is a one-line change. The two never run for the same turn.

The differences A1 found are carried over as they are. Which meaning
`--deny-tool` should have is a question for A3, where there is one policy to
put the answer in.

### 5. The one new ability

A caller may name the session revision it last saw. If the stored session
has another one, the turn ends as `session_conflict` before the model is
asked. Today a turn loads whatever is stored at that moment and answers from
it, and only a change made while the turn runs is found, when it is saved.
The command line does not name a revision, so nothing changes for it. An
interface that keeps a page open needs it: the person there answers what
they see, not what was stored since.

## Alternatives

- **Put the service in `runtime/`.** No new layer, and one import rule less
  to keep. The runtime is now the part that enforces, and is handed
  everything. A service in it would choose policies and context builders
  for named interfaces, in the same package that must not know them. The
  file is also 2,056 lines long already.
- **A shared module in `cli/`.** The smallest change. It ends the copies
  and not the first problem: a control center would import `argparse`
  handlers to get a turn, and everything `cli` imports with them, the
  plugin loader and Forge included.
- **Leave it.** The copies cost nothing on the day they are written. There
  are three, and v0.10 and v0.13 add two.
- **A container that hands out services by name.** Rejected by the spec,
  and for a reason: a missing part is then found when it is asked for, not
  when the turn is built.

## Consequences

- One more package, and one more step to follow when reading how a turn
  starts. That is a real cost for a codebase one person is learning.
- `cli/main.py` and `cli/chat.py` get shorter only in A6, when the old
  wiring goes. Until then there is more code, not less.
- A new part of a turn has to be named by every interface, or the type
  check fails. That is the intent, and it will be felt.
- No migration, no dependency, no setting and no change of a command.

## Added while it was built (2026-12-27)

- **The runtime records which tools it started** (`Execution.tool_runs`),
  each with whether it answered. `TurnResult.effects` is that list. A
  service that worked it out from events would have to guess what a missing
  event means; the runtime writes the entry before the handler starts and
  completes it when the handler answers, so a turn that ends inside a call
  leaves the entry as it is: not answered.
- **The revision check is in the runtime**, where the session is loaded.
  The service comparing first and the runtime loading after would leave a
  gap between the two.
- **What a turn switches off is switched off in the service**, whatever the
  parts hold: tools, a denied tool, what is remembered. An interface that
  opens too much does not permit too much. The in-memory half of the parity
  tests opens too much on purpose.
- **A turn that is to be kept and has no store for it is refused**
  (`ValueError`), before anything runs. Answering and then not keeping it
  would be the quiet mistake this layer is there to end.

## What item A4 moved (2026-12-31)

Section 3 said A4 would give what the assistant remembers a narrow interface
and move it. It is `application/assistant_memory.py`. `cli/chat.py` opens the
stores and hands them over.

- **The interface is written where it is used.** `RememberedStore` names the
  12 methods a conversation calls, `SessionReader` one, `TaskReader` one. The
  SQLite stores fit without knowing it. *The alternative* was one interface
  per store, beside the store, with everything it can do. Then the code that
  collects a turn could also delete a memory or change who work may be
  handed to, and only a reader would notice. Now it can't be written: the
  type has no such method.
- **The runtime asks for less too.** `SessionLog` is loading a session and
  appending to it. Listing, renaming and deleting stay in `SessionStore`,
  which only commands use.
- **A transaction belongs to the store that keeps the promise.** A summary,
  its pieces and the mark are one method. The use case never begins, holds or
  commits anything. *The alternative*, a unit of work that the use case opens
  around several calls, makes every caller responsible for the rule, and one
  of them would hold a write lock while a model answers.
- **What two windows can do to each other is refused by the store**, inside
  the transaction that writes: a summary of turns that another window
  summarised meanwhile is a `SessionConflict`, as a changed conversation was
  already. A check before the model call can't see what happens during it.
- **The use case prints nothing.** It says what happened (`Notice`). The
  words, and which command helps, are the interface's.
- **The memory is held against the conversation for every turn.** See the
  note at decision 95 of ADR-0024.

**What stayed in the command line, on purpose:** queueing a hand-off, storing
a fact and taking the last one back. Each follows a person's yes at the
terminal, and moving the write away from the question would hide which
question allowed it.

**An assistant with a memory of its own fits.** `MemoryParts.store` is handed
in, and the use case never asks whose it is. A store bound to one assistant
satisfies `RememberedStore` as it stands. Whose memory it is belongs in the
store and its tables, and needs a decision of its own.

The old wiring is `cli/old_chat_memory.py`, chosen by the same constant as
the rest, until A6. It keeps the faults it had. The store's new refusal holds
for both.

## What item A5 moved (2027-01-02)

The run of a queued task is built by the same service. What only a task has
is in the turn, named:

- `agent_tools`: what its agent was given, under the ceiling of whoever
  delegated the task. `run` and `chat` say `None`, no agent narrows them.
- `unknown_outcomes`: the tools whose last call ended without an answer.
- `TaskContext`: the agent's standing instructions and what other agents
  answered. The instructions come after the harness's rules, and the service
  puts them there, so no interface can put them instead of the rules.

**The worker says `person=False`**, also when it was started at a terminal.
From then on no yes counts that was not given before the run (ADR-0033), and
that is decided in the service, not in the worker.

**What stayed in the worker:** the claim and its lease, whether a task may
run at all (a missing tool, a credential, a stage of an assignment), the
stored event log, and the write of the outcome. They are about the queue.
*The alternative* was a use case "run a task" that has all of it. It would
be one caller's code in a shared place, and its protocols would be the
queue's whole interface.

**What guards a write is not moved and not copied.** The record of a call
and the write of a file each ask the database whether the claim is still
this worker's. Neither knows who built the run.

**A task and a foreground run are compared.** Both are asked the same
questions, and a test holds the two recordings against each other whole.
What may differ is a list in that test, each with its reason.

## What item A6 deleted (2027-01-02)

The constant that chose between two wirings, the branches it chose, and
`cli/old_chat_memory.py`. Both recording suites passed with old and new on
the last commit that had both. Going back is now a `git revert`, no longer a
one-line change. Phase 2 added no migration, so the database does not stand
in the way of it.

**`vanthor chat eval` asks the service too.** A2 left that fifth copy alone,
because nobody's turn depended on it. It had gone wrong in the meantime, in
the way this record describes. Its instructions told the model about
`remember`, which the evaluation does not offer. A chat turn stopped doing
that on 2026-12-21, and the copy was not told. *The alternative* was to fix
the copy and keep it. Then the evaluation measures a request that
`vanthor chat` does not send, again, the next time one of them changes.

**The rule is a test now, not a sentence.** `AgentRuntime`, `ExecutionPolicy`
and the context builders are named in `application/` and where they are
defined, and nowhere else in `src/`. The one other builder is the run that
writes a summary: no tool, no session, no person, and its own two limits. It
is in `application/` as well. Folding it into `Turn` would add a switch to
every turn for something that is not one.
