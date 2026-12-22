# ADR-0030 — Restrict plugins to interactive use and disable the coder bridge

Accepted 2026-12-15 by the founder for Phase 1, B06. This changes the
execution rules in ADR-0019, ADR-0020 and ADR-0026.

## Context

An enabled plugin runs code at import time, before a tool call reaches
permission checks. A synthetic plugin loaded by the worker created a
marker outside its working directory in both plugin modes. A separate
process, filtered environment and temporary directory leave the operating
system account's access to files and network intact.

The Forge coder bridge has the same limitation. Giving the CLI a copy
of a checkout restricts what Forge imports. It cannot prevent the CLI
from reading other files or using credentials available to the account.

## Decision

| Entry point | Behavior |
| --- | --- |
| Foreground `run`, `chat`, `tools` | Enabled, trusted plugins may load only when standard input and standard error are both terminals. Existing policy and approval rules still apply. |
| Redirected input or standard error, failed terminal check, chat evaluation | No plugin code runs. Built-in tools remain subject to the usual settings. |
| `agents run-due` and `agents work` | Skip plugin discovery and loading even at a terminal. Preapproval cannot add a missing tool. |
| Forge `claude_code` coder | Refuse the stage before copying the checkout and independently refuse direct launcher calls. No setting overrides either check. |

*(The next paragraph was replaced on 2026-12-15. See the amendment at the end.)*

The worker keeps its existing behavior for unavailable tools. It can
complete work using the tools that remain. An agent that relies on a plugin
may therefore produce a different answer. A blocked coder stage fails with
`forge_coder_process_off` and never falls back to another provider.

## Alternatives considered

Disabling every plugin would also remove trusted interactive workflows.
Continuing unattended execution with only timeouts, process groups or job
objects would limit some cleanup costs while leaving account access intact.
An OS sandbox needs a separately designed and tested backend for each
supported platform.

## Consequences and security implications

Terminal detection is a routing check. A pseudo-terminal can satisfy it.
Enable only plugins trusted with full account access. In-process debugging
also gives the plugin access to the harness's memory. An operator who can
modify Python code or its environment is outside this boundary.

Before enabling unattended execution, verify access restrictions from
inside the confined process using synthetic fixtures. Include a permitted
file, denied reads and writes outside the allowed tree, inaccessible dummy
credentials, prohibited network access and a descendant process. Verify
that missing confinement prevents launch. Repeat on every supported OS.
The current tests verify refusal and trusted foreground behavior. They
make no claim of independent OS confinement.

## Amendment, 2026-12-15: a worker does not run a task without its plugin tool

Accepted by the founder on 2026-12-15, after the independent review of
Phase 1 (finding R3). Everything about what may load and launch stands.
One consequence is reversed.

The first version kept the worker's rule for a tool that is gone: say so
on the console and run the task with the tools that remain. That rule was
written for a rare case, a tool taken out of a workspace after an agent was
configured. B06 made it the normal case for every agent that uses a plugin:
its tool is never there in a worker. The review ran such a task. It ended
as `completed`, with exit code 0, no problem reported and nothing on the
error stream. An answer made without the tool the agent was built around
looked exactly like one made with it.

Now a worker compares the tools an agent names with the tools the
workspace's enabled plugins were approved with (the stored grants, so no
plugin is discovered or imported to answer). If the agent names one that
the run does not have, the task is not run:

- it fails with `tool_unavailable` and a message that names the tool and
  says what to do (run the work in the foreground with `vanthor run`, or
  take the tool from the agent, and retry);
- no model is asked, and the failure is final: the next attempt would meet
  the same worker;
- `agents run-due` exits with an error, as for any failed task.

A review (a check) names no tool and is not affected. A tool that is
missing for another reason (taken out of `VANTHOR_ALLOWED_TOOLS`, a
plugin that was disabled) keeps the old rule. That case is left for B12:
it deserves the same treatment, and it changes behavior that predates
Phase 1.

*(Added 2026-12-21.)* It has the same treatment now: a task whose agent
names a tool the worker's registry does not have fails with
`tool_unavailable`, final, before a model is asked, whatever the reason
the tool is gone (its plugin was disabled or removed, or a version has no
such tool). The message says which of the two cases it is.

The sentence above was wrong about one of its examples, and the fix did
not follow it. A tool that `VANTHOR_ALLOWED_TOOLS` leaves out is not
missing: the run has it, each call is put to the policy and refused, and
the refusal is in the run's log and in the audit record. That is a
decision about a call (a rule can depend on the arguments), so it cannot
be made before the run, and it is recorded where it is made. It is
unchanged, and a test now marks where the one rule ends and the other
begins.

**Tradeoff.** Work that used to finish, degraded, now stops and waits for a
person. That is the intent: a restriction that is invisible in the results
is one nobody will remember when confinement is designed, and "completed"
should mean the run that was asked for.

## Amendment, 2026-12-15: the coder bridge is removed, not kept switched off

Accepted by the founder on 2026-12-15, after the independent review of
Phase 1 (finding R7). The decision table above stands. How its last row is
kept changes.

B06 left the whole bridge in the source: 1,408 lines that copy a checkout,
start the Claude Code CLI and read back what it wrote, behind two checks
that each return a constant refusal. Its tests switched one of those checks
off with a patch and ran the rest against a fake CLI. The review's concern
was not that the checks could be passed today. They could not. It was what
the arrangement would become:

- **Re-enabling it was a one-line change.** Deleting a guard would have
  restored a launcher that this ADR says does not confine anything. A
  restriction should not depend on nobody tidying up a function that
  "always returns the same thing".
- **The tests exercised a path production could never take**, so a green
  suite said nothing about the product, and kept code alive that could
  drift without anyone noticing.
- **It kept a second process exception open** in the rules for agents
  (`AGENTS.md`), with `ctypes`, for something that could not run.

So the launcher is deleted: `forge/coder_process.py`, the function in
`cli/forge_run.py` that called it, the store's count of runs per day, the
setting that named the CLI's path (`VANTHOR_CLAUDE_CODE_PATH`), the line of
`vanthor status` about those runs, and their tests and fake CLI. The
subprocess exception is one file again (the plugin host, ADR-0019), and the
invariant test says so.

**What is kept, on purpose.** The provider word `claude_code` is still
recognized. A person may have stored an agent or an assignment with it, and
removing the word would either make those rows unreadable or, worse, let
such an agent be handed to a model. So:

- an agent stored with the word is read and shown as before;
- a coder's stage of such an agent is refused with `forge_coder_process_off`
  before anything of the checkout is read, the assignment fails, and the
  sheet of the plan's gate says so before a person answers;
- any other task of such an agent is refused with
  `forge_coder_process_only`;
- no model is asked in its place, in any of these;
- the two audit types the bridge wrote (`forge.coder_process.started`,
  `forge.coder_process.ended`) stay named in `memory/audit.py`, because an
  append-only log written before the removal still holds them.

**Tradeoff.** The work of ADR-0026 is not lost: it is in the history of the
repository (the last commit that holds it is `60a0909`) and in that ADR. But
it will not come back by reverting a commit, and it should not. The copy,
the allowlisted environment and the tripwire on the checkout were sound
ideas around a missing centre: an operating-system boundary. A new bridge
starts from the last section above ("Before enabling unattended
execution..."), with that boundary designed, approved and demonstrated
first, and gets its own ADR.

**Known rough edge.** A person can still create an agent with
`--provider claude_code` and approve an assignment that names it, and only
then see it refused (the gate's sheet does warn). Refusing the word when an
agent is created or a repository is registered would be kinder. It is left
for B12, because it changes two commands that Phase 1 has not touched.

*(Added 2026-12-21.)* Half of that edge is closed: `agents create` and
`agents update` refuse the word where it is typed (`model_provider_name`
in `gateway/factory.py`), with the sentence a run of such an agent gets.
Nothing is stored. What "kept, on purpose" lists is unchanged: the word is
still a provider's name to everything that reads, so an agent that has it
from before is shown, can be changed in every other way, and becomes an
ordinary agent when it is given a model provider. The other half stays: a
repository can still be registered with such an agent in a role, and the
gates refuse it as before. Closing that too would leave no way to reach
those gates through the commands, and they are the ones that matter if a
row is ever wrong.
