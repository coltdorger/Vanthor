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

**Tradeoff.** Work that used to finish, degraded, now stops and waits for a
person. That is the intent: a restriction that is invisible in the results
is one nobody will remember when confinement is designed, and "completed"
should mean the run that was asked for.
