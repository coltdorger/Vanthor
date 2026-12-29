# ADR-0033 — One execution policy: every layer can only narrow

**Accepted 2026-12-29 by the founder ("Hide it everywhere, block hand-offs"),
for Phase 2, item A3. Built the same day.**

## Context

Four parties have a say in what a run may do: the workspace, the agent, the
run itself, and the interface it was started from. Each says it in another
place today. ("Today" is before this record was built.)

| Who | What they say | Where it is applied |
| --- | --- | --- |
| Workspace | which tools are granted, and which need a yes | `WorkspacePermissionPolicy` |
| Operator | `VANTHOR_ALLOWED_TOOLS` | the same |
| Agent | its tools, limits and approvals given beforehand, under the ceiling of whoever delegated to it | `tools=` of the runtime, and `BackgroundApprover` |
| Run | `--deny-tool`, `--no-tools` | in `run`: the workspace's policy. In `chat`: the registry and `AssistantPolicy` |
| Interface | whether a person can be asked, and the assistant's own tools | which approver was passed, and `AssistantPolicy` |

Each of them only narrows, and the runtime puts them in one order. But no
one object is the answer to "may this run call this tool", so no one test
can ask it. Read against the code and tried on 2026-12-29, that has these
effects:

1. **`--deny-tool` means two things.** `run` shows the tool to the model
   and refuses the call. `chat` doesn't show it, and refuses the call too.
2. **A hand-off gets round it.** In `vanthor chat --deny-tool calculator`
   the model can call `hand_off`. After a person's yes to the hand-off, the
   agent's task runs with the calculator. It was tried: the audit log has
   `policy.allowed tool=calculator` for work that came from a conversation
   without it. The question the person answered does not say so. A
   *delegated* task carries a ceiling (ADR-0021). A handed-off one doesn't.
3. **"Nobody can be asked" rests on one argument.** A worker can't get a
   person's yes because `cli/worker.py` passes a `BackgroundApprover`. If it
   passed the other one, by a mistake in one line, a queued task started
   from a terminal would ask at that terminal, and nothing in the policy
   would object.

What was tried and is right: a tool the workspace denies after a task was
queued is refused when the task runs. The worker opens the policy again for
each task.

## Decision

### 1. One object, built once per run

`security/execution.py` holds `ExecutionPolicy`: the workspace's policy, the
agent's tools (or "not an agent's run"), what the run denies, and what the
interface can do. It is pure, like the policies it is made of. The turn
service builds it for `run` and `chat`, and the worker for a task. It
replaces `AssistantPolicy`, and `WorkspacePermissionPolicy` loses its
`denied`. The runtime keeps asking a `PermissionPolicy` and doesn't change.

### 2. The strictest answer wins

Deny beats ask, and ask beats allow. Only the workspace can grant. An agent,
a run or an interface can take away or ask for a yes, and has no way to say
"allow". The capabilities a tool is handed come from the workspace's answer.

The one exception exists today and stays: the assistant's own tools
(`remember`, `hand_off`) have no stored rule. The interface offers them, and
every call asks a person.

### 3. Switched off is not shown. Not granted is shown and refused

- A tool that the agent, the run or the interface **takes away** is not
  offered to the model, and is denied if the model names it anyway.
- A tool that the **workspace does not grant** is offered and refused, as
  today. The model is told why, and the refusal is a record in the audit
  log that a person may want to act on.

So `vanthor run --deny-tool calculator` changes: the model no longer sees
the calculator. That is what `chat` does since decision 96 of ADR-0024. A
model that is shown a tool it can't have spends a call to find out. If it
asks for the tool all the same, the record is `tool.rejected` instead of
`policy.denied`. The README uses this command to show the policy refusing a
tool. That example becomes `vanthor policy deny calculator`.

### 4. A yes counts only where there is a person

The interface says whether a person is there. Where nobody is, a yes with
the method `interactive` is not a yes, whichever approver returned it. Only
an approval stored with the agent, for a tool from the same origin, counts.
A worker started from a terminal is an interface with nobody there.

### 5. Every run gets its policy new, and a retry is a run

Nothing of an earlier attempt's policy is kept. A retry reads the workspace,
the agent and the ceiling as they are now, so what was switched off since
stays off. A test holds that for the workspace, for the agent and for a
delegated task.

### 6. A conversation can't hand off what it denies

`hand_off` refuses an agent that has a tool the conversation denies, and
says which one. The other way is to store a ceiling with the task, as a
delegation does. That is a migration, for a case where a person is present
and can take the flag away. If hand-offs come from interfaces where nobody
is, the ceiling is the right answer.

## Alternatives

- **Show the denied tool everywhere**, as `run` does. The model is told why
  it can't have it, which makes a clearer answer. It costs a model call each
  time, and undoes decision 96.
- **Leave both meanings.** Then the policy has a rule that depends on which
  command was typed, which is what this item is to end.
- **A policy language** with priorities. Four parties that can only narrow
  need no priorities.

## Consequences

- One place to read and one place to test. The tests can go through every
  combination of the four parties and check that none widens another.
- `run --deny-tool` answers differently. The recording of that case changes
  on purpose, in the commit that changes it.
- `hand_off` refuses in a case where it worked.
- The worker is changed in how it builds its policy, and in nothing else.
  The rest of it moves in A5.
- No migration, no dependency and no new setting.

## Added while it was built

- **Whose wording.** A tool taken away is refused with the party that took
  it: "this run has no tools", "is denied for this run", "is not one of this
  agent's tools". Because such a tool isn't offered, the runtime answers
  `unknown_tool` before it asks the policy. The policy's own refusal is what
  is left if the offering is ever wrong.
- **The hand-off is checked twice**: when the list of agents is made, and
  again after the person's yes, because an agent can be given a tool while
  the question is open. The conversation says at its start which agents are
  left out, and because of which tool.
- **`person=True` for `run` without a terminal.** Somebody typed the command,
  or a script did. Which of the two is known only to the approver, and it
  declines without a terminal, as before. `person=False` is for an interface
  that is known to have nobody, which is the worker.
- **What is not covered.** An external agent on the hand-off list has no
  tools VANTHOR knows of, so there is nothing to compare. Those are simulated
  today. A real bridge has to answer this question. And an agent that is
  given a denied tool after the task was queued runs with it: that is a
  person changing an agent, not a model getting round a flag.
