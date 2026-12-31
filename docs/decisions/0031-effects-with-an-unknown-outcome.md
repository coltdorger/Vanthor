# ADR-0031 — A tool call that ended without an answer is not repeated without a person

Accepted 2026-12-21 by the founder for Phase 1, B10 part B ("Both parts, A
then B"). It adds to the retry rules of ADR-0020 and the approval rules of
ADR-0018, and it is the first part of the "cross-run deduplication" that the
Phase 0 baseline listed as open.

## Context

A tool that changes something can end in a way that tells its caller
nothing: it runs past its timeout, its code fails with an error nobody
planned for, the run is stopped while it is under way, or the process dies.
In each case the change may have happened, may happen a moment later, or may
never happen. VANTHOR could not tell, and it did not behave as if it could
not tell:

- **In one run.** The model was told "timed out" and asked for the same call
  again. The harness ran it. The reproduction in the devlog of 2026-12-21
  (part B, case 1) shows a tool that sends something delivering twice:
  once from the call that was given up on, once from the repeat. An
  approval given before the run covered both. ADR-0005's amendment of
  2026-12-16 had already made the message honest ("a change may still
  complete"). It did not stop the repeat.
- **Between runs.** A task with attempts left went back in the queue after
  any failed run. The next run started from the same objective and knew
  nothing of what the failed one had already done. A worker that died inside
  a call was treated the same way.
- **By a person.** `vanthor agents retry` put any failed task back in the
  queue, with nothing shown.

A model cannot be the control here. It only knows what the harness tells
it, and "try again" is the reasonable thing for a model to do after
"timed out".

## Decision

### 1. Calls that may change something are recorded before they start

A tool whose risk level is anything other than `read_only` "changes
something" (`Tool.changes_something`). In a worker, each call of such a tool
is written to the table `agent_task_effects` **before** its handler starts,
and the row is closed when the call answered. If the row cannot be written,
the tool is not run (`effect_unrecorded`). A row that was never closed is
what a dead process or a stopped run leaves behind, and it reads as
"unknown".

The order matters. Recording after the call would lose exactly the cases
this is for: the process that dies in the middle never gets to write
anything.

A row holds the task, the run, the tool's name, whether it is safe to
repeat, the times, and the harness's own code for how it ended. It holds
**no arguments and no result**. Those are in the run log under that log's
own rules (cleaned of secrets, bounded, pruned), and a second copy would
need the same care for no gain.

### 2. What counts as "no answer"

`tool_timeout` and `tool_crashed`, and a row that was never closed. A tool
that raises its own error (`ToolExecutionError`: "the file is not there",
"nothing was delegated") **has answered**. It said what happened, and the
model may act on it.

`tool_crashed` is on the list although many crashes happen before anything
was changed. The harness cannot see where in the handler the exception came
from, and guessing "probably nothing happened" is the mistake this ADR
removes.

### 3. In the same run, the tool is not run again on the model's word

After a call of a tool ended without an answer, a later call of the same
tool in that run needs a person's approval, whatever the policy says about
the tool otherwise. (A tool the policy denies stays denied.) The person is
shown the harness's sentence about the earlier call first, then the new
call.

Only an answer typed at a terminal counts. The runtime itself checks that
the approval's method is `interactive`, so this does not depend on every
approver being written correctly: an approval stored beforehand
(`--approve`, an agent's `preapproved` list) was given for the tool's calls,
not for doing one of them twice. In a worker nobody can be asked, so the
call is refused and the model gets the error `effect_unknown`, with the
advice to check with a tool that only reads, and to say in its answer what
it could not confirm.

When a person says yes, the tool is unblocked until another of its calls
ends without an answer.

### 4. The queue does not try such a task again by itself

When a run ends in a way that would put its task back in the queue, and
that run left a call from section 2 behind (of a tool that is not safe to
repeat, see section 6), the task becomes `failed` with the error code
`effect_unknown` instead, with its attempts left unused. The same holds for
a task taken back from a dead worker. The queue reads this from the recorded
rows inside the same write that ends the run. It does not take the worker's
word for it.

`vanthor agents task ID` shows the calls. `vanthor agents retry ID` refuses
such a task. `vanthor agents retry ID --effects-reviewed` lists the calls
and asks at a terminal whether the task may run again. There is no `--yes`
for this question: an agent with a shell must not be able to answer it
(the same reasoning as decision 13 of ADR-0026 for Forge's gates). The
audit record `task.requeued` then carries how many calls were reviewed and
that the confirmation was interactive, and each row keeps who looked and
when.

### 5. A later run of the task is told

A run of a task that has such calls behind it gets a note appended to its
objective, in the harness's words, naming the tools, the runs and the
codes, and saying whether a person has looked. If no person has (this
happens when a run delegated work and completed, so the task continues
without being a retry), the tools in question start that run already
blocked, as in section 3.

The note is built only from tool names, run numbers, times and the
harness's codes. Nothing a model wrote goes into it.

### 6. A tool can declare that it is safe to repeat

`Tool.repeat_safe` says: calling this again with the same arguments leaves
the same state as calling it once. Such a tool is still recorded, and is
exempt from sections 3 and 4. Of the built-in tools only Forge's
`repo_write` declares it: it writes whole files under a revision check, so
a second identical write changes nothing or is refused. `delegate`,
`remember` and `hand_off` do not: each call adds something.

A plugin cannot declare it. The loader sets it to false whatever the
plugin's code says. A claim that turns off a safety rule is not something
to accept from the code the rule is about. If plugins need it later, it
belongs in the manifest, where a person approves it with the rest.

## Alternatives considered

**Idempotency keys** (give every call an ID the tool passes to the system
it changes, so a repeat is recognised there). This is the real fix, and the
only one that makes a retry *safe* instead of *stopped*. It needs every
effectful tool, and the system behind it, to support such a key. None does
today. It can be added per tool later, and a tool that has it can then
declare itself `repeat_safe` truthfully.

**Ask the tool what happened.** A tool could offer a "did it happen?"
check. `delegate` could: the queue knows whether the task was queued. This
was left out to keep the change small, and it costs something real, see
"What this costs" below.

**Block the exact call, not the tool.** Blocking only a call with the same
arguments looks more precise. A model that retries rarely repeats its
arguments byte for byte, and "send 50 to A" after an unknown "send 50.00 to
A" is the case that matters. Blocking the tool is coarser and cannot be
talked around.

**Let the model decide, with a better error message.** Cheap, and no
control at all: it is the state before this ADR with nicer words.

**Fail the whole run at the first unknown outcome.** Simple, and it throws
away runs that could finish honestly ("I sent it, the confirmation timed
out, here is what I could not verify").

**Put the rows in the run log.** The run log is evidence that may be cut,
filtered and pruned on its own schedule. A rule that decides whether a task
runs again needs rows the queue owns, written under the same claim check as
everything else a worker writes to a task (a worker that lost its task
records nothing, and then runs nothing).

## What this costs

- **More tasks wait for a person.** A task that used to recover by itself
  now stops when its failed run had an unanswered call. That is the point,
  and it is also friction: someone has to look and type a command at a
  terminal.
- **`delegate` is the visible case today.** A worker loads no plugins
  (ADR-0030), so `delegate` is the tool this rule meets most in a worker.
  For `delegate` the old behaviour was often harmless: the retried run was
  shown the answer of the task that had been queued and used it. Now a
  person is asked first. Teaching `delegate` to look in the queue for its
  own unanswered call would remove that stop without weakening the rule.
  It is a follow-up, not part of this change.
- **False alarms.** A run stopped between the record and the handler's first
  line leaves an open row although nothing happened. A crash before any
  change counts as unknown. Both err toward asking.
- **One table and a write before each effectful call** (migration 27).
  Tools that only read are not recorded and cost nothing.

## Consequences and security implications

What is enforced, and where:

| Rule | Enforced by |
| --- | --- |
| No record, no call | Runtime, before the handler. The store refuses a write from a worker that no longer holds the task |
| No repeat in the run without a person | Runtime: requires an approval whose method is `interactive` |
| An earlier approval does not cover a repeat | Runtime (above), and both approvers decline it on their own |
| No automatic retry | The queue's own write that ends a run or takes a task back |
| A person's retry is a person's | The command asks at a terminal and has no `--yes`. The store refuses without the reviewed flag |
| Plugins cannot opt out | The plugin loader |

What this does **not** do:

- It does not find out whether the change happened. It stops VANTHOR from
  acting as if it knew.
- It does not stop a different tool from doing the same thing. If two tools
  can both send a payment, the block on one does not hold the other.
- It does not cover a foreground `vanthor run` or `chat` across runs. Those
  have no task and so no rows. The rule inside one run (section 3) applies
  there, and at a terminal the person is asked.
- It does not undo anything, and it does not stop a tool that is still
  running after its timeout. The limit in ADR-0005's amendment stands: a
  timed-out handler's thread may finish later.
- A person at the terminal can say yes without having looked. The record
  says who did.

A database at version 26 is still read (it has no such rows, which is true
of it). Migration 27 only adds a table. Rows are removed with their task by
`vanthor agents prune`.

Evidence: `tests/integration/test_effect_unknown.py` (the rule in a run),
`tests/unit/test_task_effects.py` (the rows and the queue),
`tests/integration/test_cli_effects.py` (through the worker and
`vanthor agents`), and the before and after output in
`docs/devlogs/2026-12-21.md`.
