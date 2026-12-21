# ADR-0026: A Claude Code coder bridge for Forge

- **Date:** 2026-12-09 (design), 2026-12-11 (decided and built)
- **Status:** **Superseded by ADR-0030, and removed on 2026-12-15.** The bridge described
  here was switched off by [ADR-0030](0030-process-isolation.md) (Phase 1, B06), because
  nothing confined the process it started, and its code was then deleted with the
  founder's approval (Phase 1 review, finding R7: see the amendment at the end of
  ADR-0030). This ADR is kept as the record of what was built and why, and of the
  security review that found its limits (B.6). **Two things of it are still in force**:
  decision 13 (the four Forge gates ask a person at a terminal and refuse `--yes`), and
  the provider word `claude_code`, which is still recognized so that every task of an
  agent stored with it is refused. Everything else below describes code that no longer
  exists. A new bridge needs a new ADR with a verified confinement design.
  *Status until then:* accepted and built as a sandbox experiment, 2026-12-11. The founder
  answered the decisions at the end with his message of 2026-12-11, in his words:
  "this claude code sub can be the forge". Decisions 1 to 4 are decided by that message
  explicitly; 5 to 12 and 14 are taken as recommended, each revertible; 13 was built on
  2026-12-09. What was built, and every place it departs from the design below, is the
  section "As built (2026-12-11)". **Not yet run against a signed-in CLI**: the same
  section lists what is unverified, and the first run on the founder's laptop is the
  runbook's section "Claude Code as the coder". **An independent security review followed
  on the same day**: what it found and what was changed is section B.6, "Review fixes",
  with the residual risk in B.6.1 and a proposed operating-system boundary in B.6.2.
- **Number:** this ADR was written as ADR-0025 on 2026-12-09. `main` took that number the
  same day for [the v0.9 plan](0025-v09-plan-home-assistant.md), so it was renumbered to
  0026 on 2026-12-11. Devlogs of 2026-12-09 that say "ADR-0025" for a coder bridge mean
  this one.
- **Related:** [ADR-0025](0025-v09-plan-home-assistant.md), section 1, names Claude Code
  on the founder's subscription as the **builder** of the three-brains plan ("All Forge
  coding. Sandbox repository only"). This ADR is that builder, for Claude Code only. A
  bridge for Cursor or Grok is not built and would need its own decision.
  [ADR-0024](0024-v08-plan-enterprise-and-mission-control.md), decision 91, is the yes in principle.
  [ADR-0015](0015-experimental-cli-bridge.md) is the experiment this replaces (removed).
- **Deciders:** the founder. claude wrote the design under his request of 2026-12-09
  and built it under his message of 2026-12-11.

## Context

On 2026-12-09 the founder chose how Forge meets a real model: "Claude Code drives Forge,
Ergo codes", and asked for "a Claude Code coder bridge design", with the words "i want to
use my claude code subscription cli i have now". The first half needs no code and is the
runbook [forge-with-claude-code.md](../runbooks/forge-with-claude-code.md). This ADR is
the second half: **Forge starts the Claude Code CLI as the coder of one stage**, on an
approved assignment on the sandbox, signed in as the founder's subscription.

It runs into four rules, and each of them is there for a reason this design has to
respect and not argue away:

- **ADR-0010 and AGENTS.md §2**: development tools are not runtime dependencies. Nothing
  in `src/` may require Claude Code. CLAUDE.md says the same of the Agent SDK and Claude
  Code by name.
- **AGENTS.md §2**: no `subprocess` in `src/`, with one recorded exception
  (`plugins/host_process.py`, ADR-0019). "A second file or a second way needs a new ADR
  and the founder, and the invariant test fails until both exist." This is that ADR.
- **ADR-0022, decision 7 and section 16**: a model writes a file only through
  `repo_write`, where every write is one step of the store: the path rules, the bounds,
  the `forge_changes` row, the audit record and the file, or none of them. Claude Code
  writes files with its own tools, which know none of that.
- **ADR-0022, decision 1**: no test written by an agent runs on this machine. Claude
  Code has a shell tool.

Two earlier decisions already point here. ADR-0010 itself says "VANTHOR may later
integrate external coding agents as **optional tools** (v0.7 Forge), behind the same
registry and permission policy as any other tool". And ADR-0015, the experimental CLI
bridge, lists what a promotion needs: a new ADR, terms that clearly allow it, tool
isolation verified against the real binary with a repeatable check, a run on Windows,
and entry as "an optional, permissioned integration (v0.7 Forge), not as a default
provider". ADR-0015's bridge made Claude Code a *model* with every tool off. This one is
different in kind: it lets Claude Code *edit files*, so it is not a promotion of that
code and reuses only its lessons.

## Decision (designed 2026-12-09, accepted 2026-12-11)

### 1. What it is: the coder's run, replaced. Not a provider

A stage of Forge is one task of the worker. Today the worker runs it as an agent loop:
VANTHOR's runtime, a model behind a gateway adapter, and the four file tools. The bridge
replaces **that one run, for the coder's stage only**, with one process of the Claude
Code CLI. Everything before and after the run is the code that exists.

It is **not** a gateway provider. A provider answers one model call and VANTHOR decides
every tool call. Claude Code runs its own loop with its own tools, so calling it a
provider would put a second agent harness behind an interface that promises there is
none. The planner and the reviewer stay ordinary agents with ordinary models (Ergo, in
the founder's setup). That also gives the review something it lacks today: the reviewer
is a different model from the coder.

### 2. Where the code is: one file, the second named process exception

`src/vanthor/forge/coder_process.py`, and only that file, may use `subprocess`. It
follows `plugins/host_process.py` rule for rule, and the invariant tests name both files
and nothing else:

- **One call site, an argument list, never a shell.** The program is an absolute path a
  person configured (section 8). The arguments are constants of the module plus a model
  name that matches `[A-Za-z0-9][A-Za-z0-9._-]*`. Nothing a model wrote, nothing of a
  requirement and nothing read from the repository is on the command line.
- **The prompt goes to the child's stdin**, as ADR-0015 did, and for the same reasons:
  no length limit of a command line, nothing in the process list, and no quoting.
- **A minimal, explicit environment** (section 4).
- **A working directory of its own** (section 5).
- **Bounded**: one deadline for the whole process, a cap on what is read from stdout
  (4 MiB, ADR-0015's figure) and from stderr (64 KiB, kept for nothing but a word of
  the failure), and the child can always be ended.
- **Called by one module**: `cli/forge_run.py`, as `file_tools` is. The runtime, the
  gateway, every tool and `agents/` name nothing of it.

**What this costs, said plainly.** "The worker starts no process" (AGENTS.md §5) becomes
"the worker starts no process, except that a coder's stage of an approved sandbox
assignment may start this one". "`forge/` has no call that starts anything" gets one
named file. ADR-0010's sentence stays true only in its weaker reading: VANTHOR does not
*require* Claude Code (everything works without it, and it is off unless a person
configured it), but the wheel then contains code whose only purpose is to start it.

### 3. The command line

```text
<absolute path to claude> -p
    --restricted --safe-mode
    --tools "Read,Edit,Write,Glob,Grep"
    --permission-mode acceptEdits --permission-prompts none
    --strict-mcp-config --disable-slash-commands --no-chrome
    --no-session-persistence
    --max-turns 40
    --output-format stream-json --verbose
    --model NAME                                       (the prompt on stdin)
```

| Flag | What it is for | What the CLI's own help says (2.1.340) |
|---|---|---|
| `-p` | Headless: one prompt, then exit | "Print response and exit". Also: "The workspace trust dialog is skipped when Claude is run in non-interactive mode. Only use this in directories you trust" |
| `--restricted` | No shell, no web fetch, the user's and the project's settings files ignored, file tools confined | "removes the built-in tools that run commands or code (Bash, PowerShell and the other code-running tools) and WebFetch unless --tools names them, and ignores user, project and local settings files ... confines the file tools to the working directories ... refuses bypassPermissions" |
| `--safe-mode` | CLAUDE.md, skills, plugins, hooks, MCP servers, custom commands and agents not loaded | "Start with all customizations ... disabled ... Auth, model selection, built-in tools and plugins, and permissions work normally" |
| `--tools "Read,Edit,Write,Glob,Grep"` | The edit-only allow list: read, search, write. No Bash, no PowerShell, no WebFetch, no WebSearch, no Agent, no notebook | "Built-in tools to make available: "" for none ... or tool names" |
| `--permission-mode acceptEdits` | File edits are not asked about (nobody is there) | One of the listed modes |
| `--permission-prompts none` | Anything else that would ask is denied, not waited for | "nobody: anything that would prompt is denied automatically" |
| `--strict-mcp-config` | No MCP server: none is given | "Only use MCP servers from --mcp-config" |
| `--disable-slash-commands` | No skill or command of the user's | "Disable all skills and commands" |
| `--no-session-persistence` | No transcript of sandbox code kept in the user's Claude Code data | "Don't save sessions to disk" |
| `--max-turns 40` | A bound on the loop besides the deadline | Accepted by 2.1.340, not listed in its help. ADR-0015 quotes the documentation: "Limit the number of agentic turns" |
| `--output-format stream-json --verbose` | The first events say which tools, MCP servers and mode the process really has (section 6) | "realtime streaming" |

**Not `--bare`.** It is the most minimal mode, and its help says "OAuth and keychain are
never read": it can't use a subscription.
**Not `--dangerously-skip-permissions` and not `bypassPermissions`**, ever.
`--restricted` refuses the second by itself.

**What was verified, and what was not** (on 2026-12-09, Claude Code 2.1.340, Linux, in
the development container, which is **not signed in**):

- Every flag above is accepted by the real parser: an unknown one ends the process with
  `error: unknown option`, and none of these does. `--restricted` together with
  `--permission-mode bypassPermissions` ends with "bypassPermissions not supported in
  restricted mode".
- With exactly this command line the `system/init` event reported
  `"tools": ["Edit","Glob","Grep","Read","Write"]`, `"mcp_servers": []`,
  `"skills": []`, `"slash_commands": []`, `"permissionMode": "acceptEdits"`,
  `"apiKeySource": "none"` and `"claude_code_version": "2.1.340"`. It is sent before any
  model call, so it could be read without a sign-in.
- The prompt is read from stdin when none is on the command line.
- **Not verified: anything after the first model call.** No edit was made, because the
  container has no login. So these are open and are step 1 of the build, on the
  founder's machine: that `acceptEdits` writes without a prompt in this mode, that a
  path outside the working directory is refused, that a `CLAUDE.md` in the working
  directory is not read, and what the result event holds after a real run.
- **Not verified: Windows.** Which file the program is (`claude.exe` from the native
  installer, or a `.cmd` shim from npm, which Windows runs through `cmd.exe`), where the
  login is kept, and which variables the CLI needs there.
- The same init event listed built-in plugins, one of them named
  `cc-plugin-agents-md`. `--safe-mode` says built-in plugins keep working. I take that
  to mean **an `AGENTS.md` in the working directory may be read even in safe mode**,
  and section 5 is written so that it does not matter.

**To repeat the check after any CLI update**: run the command with `echo hi |` in front
in an empty folder and read the `system/init` line. It needs no login and costs nothing.

### 4. The environment

Built from an allowlist of names, as the plugin host's is. On Windows: `SystemRoot`,
`SystemDrive`, `windir`, `PATH`, `PATHEXT`, `ComSpec`, `TEMP`, `TMP`, `USERPROFILE`,
`HOMEDRIVE`, `HOMEPATH`, `APPDATA`, `LOCALAPPDATA`, `USERNAME`, and `CLAUDE_CONFIG_DIR`
if it is set. On POSIX: `PATH`, `HOME`, `USER`, `LANG`, `LC_ALL`, `TMPDIR`,
`XDG_CONFIG_HOME`, `CLAUDE_CONFIG_DIR`. The exact list is to be confirmed by the first
run on the founder's machine: a missing name shows as "not signed in".

Never passed, and refused by pattern even if a name were added to the list:

- every `VANTHOR_*` variable (the OpenRouter key, the sandbox token, the switch);
- `GH_TOKEN`, `GITHUB_TOKEN` and anything ending in `_TOKEN`, `_KEY` or `_SECRET`;
- **`ANTHROPIC_API_KEY`, `ANTHROPIC_AUTH_TOKEN` and `CLAUDE_CODE_OAUTH_TOKEN`.** The
  first matters most: with an API key in its environment the CLI may bill that key per
  token instead of using the subscription, and nothing in VANTHOR would meter it. The
  bridge also reads `apiKeySource` in the init event and ends the process unless it is
  `none`.

The bridge holds no credential and reads none. The CLI finds its own saved login. **A
scrubbed environment keeps secrets out of the child's variables. It does not keep the
child from the files of the account**: section "What could go wrong".

### 5. The working directory: a copy, not the checkout

The founder's request says the working directory is the Forge checkout. **I recommend a
copy of it instead, and it is decision 4.** The reasons:

- In the checkout, Claude Code's `Write` would change files with no path rule, no
  bound and no record. VANTHOR could only find out afterwards, and Forge has no code
  that removes or restores a file (and should get none).
- The checkout holds `.git`. A coding agent with file tools in a git checkout can
  rewrite hooks and config. Forge's own tools refuse a `.git` part before any pattern.
- The checkout may hold `CLAUDE.md`, `AGENTS.md`, `.claude/`, `.mcp.json`. They are
  written by whoever wrote the repository, and Claude Code treats them as instructions
  and configuration.

So: the bridge makes a fresh temporary directory (outside the checkout, the data
directory and VANTHOR's own folder), and VANTHOR copies into it **every file the
coder's `repo_read` would be allowed to read**, through the same code
(`read_refusal`, `forge/files.py`: no link followed, regular files only). Left out,
always: `.git` at any depth, the unreadable list, and **`CLAUDE.md`, `CLAUDE.local.md`,
`AGENTS.md`, `.claude/`, `.mcp.json` at any depth** (a constant list of the module:
"neutralised" means they are not there). Bounded: at most 2,000 files and 20 MB, or the
stage is refused before anything starts. The directory is removed afterwards, by the
bridge's file and by nothing else: the one place in `forge/` that deletes, and only the
directory it made itself.

The honest cost: Claude Code sees a tree without git history and without the
instruction files, so it knows less about the project than it would in the checkout.
For a sandbox that is the point.

### 6. How its edits become Forge's change set

Nothing Claude Code writes is a change until VANTHOR's store has recorded it.

1. **Before the start**, as for every coder's run: `provider_refusal`, the switch, the
   sandbox mark, `check_base` (the checkout is at the approved commit, and
   `checked_run` is this run). Unchanged code.
2. **The prompt** is built by the harness: a fixed instruction text, then the
   requirement and the approved plan (and for a fix round, `fix_objective`'s text),
   each between token lines as data, as the coder is shown them today.
3. **The process runs.** The bridge reads its events. The first must be `system/init`
   with exactly the five tools, no MCP server, the expected mode and
   `apiKeySource: none`. Anything else ends the process at once and the stage fails
   (`coder_process_unexpected`). This is ADR-0015's "second line of defense", moved
   from after the answer to before the first model call.
4. **Only a clean end counts.** Exit code 0 and a result event that is not an error.
   A timeout, a kill, a stop, a crash or an output over the cap takes **nothing**:
   half of an agent's edits is not a change anybody planned.
5. **VANTHOR compares the copy with the checkout**, file by file, reading both with
   `forge/files.py`. A file that is new or different is a candidate. A file that is
   gone is not a change: Forge has no delete, the worker's line says how many were
   ignored.
6. **Every candidate is asked about first** (`why_not_path`, a `.git` part,
   `write_refusal` with `Approval.all_protected()` and the writable patterns, the
   bounds of 40 files, 200,000 bytes a file and 1,000,000 in all). **If one is
   refused, nothing is written**, one `forge.refused` record per refused path is
   stored (a keyed digest of the path, as today), and the stage fails.
7. **Then each is written with `record_write`**, the call `repo_write` makes: the
   claimed task's ID, its lease token, the before-hash of the checkout's file as it
   was copied, under the write lock, with its `forge_changes` row and its
   `forge.file.written` record. A checkout that changed during the run refuses here.
8. **`settle_stage`** ends the stage as it does today: `ready` needs a row, the
   reviewer is queued in the same write.

From step 8 on nothing knows a process was involved. `forge show`, `forge export`, the
reviewer's diff, `forge push`, `forge sync` and `forge fix` read the same rows.

### 7. The gates stay identical

- **Gate 1 and gate 2** are the same commands with the same hashes. Their sheets print
  each agent as it is, so the coder's line says what it is: the Claude Code CLI on this
  machine, the model, and that what it is shown goes to Anthropic under the account
  the CLI is signed in to. A yes is to that sheet, and the coder's revision is bound
  as today (`agents_changed`).
- **The reviewer** is queued by `settle_stage`, is never the coder, has no tool and is
  never the bridge: a reviewing run stays a model call through the gateway.
- **Gate 3 and 3b** do not change. A fix round is one more run of the bridge, with CI's
  cleaned failure text as data.
- **No model's text goes into a commit message or a pull request**, as today. What
  Claude Code printed is stored as the task's answer, cleaned of secrets and cut, and
  shown only by `agents task` and `agents log`.
- **`vanthor stop`, a cancel, a cleared sandbox mark and the task's lease** end the
  process: the bridge looks at the stop file and at `why_not_open` on a timer while it
  waits, and kills.

### 8. How a person turns it on, and that it is off

Three things, all of which a person does, and without any one of them nothing starts:

1. `VANTHOR_FORGE_RUNS`, as for every stage. No second switch for runs.
2. A new setting `VANTHOR_CLAUDE_CODE_PATH`: the absolute path of the program. Unset by
   default. It must be absolute, must exist, must not be inside the checkout, the
   working directory or the data directory, and on Windows must end in `.exe` (a
   `.cmd` shim is run by `cmd.exe`, which reads its arguments as a shell does:
   refused, not escaped).
3. The coder is an agent a person created with the provider word `claude_code`
   (`vanthor agents create NAME --provider claude_code --model NAME`). The factory
   never builds a provider for that word, and a task of such an agent that is not a
   coder's stage is refused.

### 9. Only for the sandbox

What the bridge copies into the working directory is sent to Anthropic by Claude Code,
as far as the model reads it. That is decision 5 of ADR-0022 exactly, and it needs no
new rule: `provider_refusal` allows only the mock provider and Ollama at a loopback
address for every repository that is not marked as the sandbox, and `claude_code` is
neither. **The function gets no branch for it.** The mark, the approval given while
marked and `sandbox_withdrawn` apply as they do to Ergo.

One thing is different from an API adapter, and the gate sheet must say it: **the code
is sent under the founder's consumer subscription**, with that account's data settings
(whether conversations may be used to improve models is a switch in the account's
privacy settings), not under API terms.

### 10. Cost: the budget can't meter it, so count runs

A subscription has no price per token. VANTHOR's budgets, `--max-cost` and an
assignment's `--cost-limit` all work by reserving money against a price table, so for
this run they have nothing to hold on to. Three consequences, each said and not hidden:

- **The usage ledger records the run** under the provider `claude_code`, with the
  tokens the CLI's result event reports and the model it names. The CLI also reports a
  dollar figure. It is what the tokens would cost at API prices, not a bill, and it is
  not stored as a cost.
- **A price is still required, and it is an explicit zero.** Forge refuses a run with
  a cost limit unless every model that may answer has a price (`forge_no_price`). So
  a person writes `claude_code` with 0 into the price table: one line that says "I
  know this is not metered", instead of a silent exemption in code. The project's rule
  "unknown is never zero" is kept: the zero is a person's statement, not a default.
- **The limit that bites is a count**: at most
  `MAX_CODER_PROCESS_RUNS_PER_DAY` runs of the bridge per workspace per UTC day (**per
  user, over all workspaces, since the review fixes**: B.6, L3), a
  constant of `memory/forge.py` (a change is an ADR), counted by the store under the
  write lock when a run is marked as checked. I propose **6**: one assignment is one
  coder's run and at most three fix rounds, so 6 is one whole assignment and the start
  of a second. With `--max-turns 40` and a deadline of 15 minutes a run, a day is
  bounded at 240 turns and 90 minutes of the CLI.

What the count does not protect: **the subscription's own limits are shared with the
founder's interactive use.** Six headless runs can use up the allowance of a session
window, and Claude Code then stops for him too. And if "extra usage" is switched on
for the account, usage past the plan's limit is billed. The founder should check that
switch before the first run.

### 11. Audit

Three new record types, none with a path, a prompt or the child's output:
`forge.coder_process.started` (assignment, task, run, the CLI's version, the model,
how many files and bytes were copied), `forge.coder_process.ended` (how it ended: one
word, the turn count, the token counts, how many candidates, how many ignored
deletions) and, per refused path, the existing `forge.refused`. Each write keeps its
`forge.file.written` record.

### 12. Tests

A fake CLI, as in ADR-0015: a small standard-library script that prints the documented
events and edits files as its script says, run through `sys.executable`. Against it:
the argument list, stdin, the environment (no `VANTHOR_*`, no key), the copy (what is
left out), every refusal of section 6, the count, timeout and kill, the stop file, an
init event with a sixth tool, with an MCP server and with an API key source. The
invariant tests (`test_security_invariants.py`, the source test of `forge/`,
`test_forge_run_gate.py`) change in the same commit that adds the file, and that
commit names the founder's decision. **The fake can't show what the real CLI does**:
the build's first step is the manual check of section 3 on the founder's laptop, and
its last a trial like the runbook's, written up in `docs/trials/`.

## What could go wrong

| Risk | What it is | What the design does, and what is left |
|---|---|---|
| **CLI version drift** | A release renames a flag, changes what `--restricted` or `--safe-mode` cover, or changes the event format. The CLI updates itself | A renamed flag fails loudly. A flag that silently stops working is what the init check is for: tools, MCP servers, mode and key source are read on every run before a model call, and a surprise ends the run. A constant range of tested versions, and a version outside it is refused until a person has repeated the check of section 3. **Left**: a change the init event does not show |
| **Prompt injection from repository content** | A file of the sandbox tells the model to do something else | The same answer as for Ergo, with different mechanics: there is no shell, no web and no MCP tool to misuse, writes outside the writable patterns are refused by VANTHOR afterwards whatever the model did, and nothing leaves through GitHub without gate 3. **Left**: a model that was talked round writes bad code *inside* `src/` and `tests/`. The diff, the reviewer and CI are for that, and a person reads the diff |
| **The repository's own Claude Code files are honoured** | `CLAUDE.md`, `AGENTS.md`, `.claude/settings.json` (hooks run commands), `.mcp.json`, in the sandbox repository, written by anyone who can push there, or by an earlier model run | They are never copied into the working directory, `--restricted` ignores project settings, `--safe-mode` disables CLAUDE.md, hooks and MCP servers, and Forge's protected list already keeps a coder from writing `CLAUDE.md`, `AGENTS.md` and `.claude/**`. Three layers, and the first does not depend on the CLI |
| **The founder's own Claude Code setup is honoured** | His user settings, hooks, plugins, MCP servers and `~/.claude/CLAUDE.md` | `--restricted` (user settings ignored), `--safe-mode`, `--strict-mcp-config`, `--disable-slash-commands`. **Left**: managed (administrator) settings still apply, by the CLI's own words |
| **The child reads files it should not** | It runs as the founder's account. If the CLI's confinement of its file tools to the working directory fails, `Read` can open `.env`, SSH keys, anything | VANTHOR does not sandbox it, as it does not sandbox a plugin (ADR-0019). The scrubbed environment and the copy reduce what is near. **Left: this is the largest gap**, and it is the CLI's promise, not VANTHOR's. It is also true of Claude Code as the founder uses it every day |
| **It writes outside the working directory** | The same failure, for `Write` and `Edit` | VANTHOR takes changes only from the copy, so such a write never reaches the change set. **Left**: it has still happened on disk |
| **Tests run locally after all** | Decision 1 | No tool that runs anything is on the list, `--restricted` removes them a second time, and the init check sees one that came back |
| **Process tree on Windows** | Ending the process leaves children running. The plugin host has the same known limit | Decision 12: a job object, or accept the limit for a child that has no shell tool |
| **Subscription terms** | Anthropic's documentation says subscription sign-in is "designed to support ordinary use of Claude Code", and that developers building products "should use API key authentication". It also says nothing there prevents "an end user from signing in to the unmodified Claude Code binary with their own Claude subscription" | This design runs the unmodified binary, for its owner, on his machine, with his login, and VANTHOR never touches the credential. **I can't settle whether an unattended harness starting it counts as ordinary use**: decision 3. If VANTHOR ever runs for anyone else, this path is closed and an API key is the path |
| **The founder's allowance is used up** | Section 10 | The count per day. Not more |
| **A weaker promise** | "No tool runs without a policy decision" becomes, for this one stage, "the edit tools of a third-party agent run without one, and VANTHOR decides afterwards what it keeps" | Said here, in SECURITY.md and on the gate sheet. It is the real price of this design |

## Alternatives considered

| Option | Why not, or why not yet |
|---|---|
| **An Anthropic API key through the existing adapter** (`gateway/anthropic.py`, ADR-0014) | The supported path, and the better design: Claude writes through `repo_write` like any model, every write is checked before it happens, the budget meters it, no process, no second harness, no terms question. It costs money per token and the founder asked to use the subscription he has. **If the founder is willing to pay per token, do this instead and close this ADR** |
| **The Claude Agent SDK** | CLAUDE.md and ADR-0001 rule it out: an agent framework as a dependency of the runtime. It is also the same CLI underneath, started by a library VANTHOR would not control, and Anthropic's documentation names API keys as the way to authenticate for it |
| **Is a CLI at arm's length really different from the SDK?** | Partly, and it should not be overstated. *Different*: no import, no dependency in `uv.lock`, VANTHOR runs on a clean machine, the interface is an argument list and a stream of JSON lines that VANTHOR checks, and deleting one file removes it. *Not different*: for this one stage a second agent loop does the work, and the rule "we build the harness ourselves" is bent, not kept. The CLAUDE.md sentence is about what VANTHOR is built from, and the bridge adds nothing to that. What it adds is a thing VANTHOR hands work to, like GitHub's CI. That is why it needs the founder and an ADR, and why it must stay one stage of one kind |
| **Promote ADR-0015's bridge** (Claude Code as a model with every tool off, behind `repo_write`) | Keeps every Forge rule, and is the cautious version of this ADR. Its own list of weaknesses applies: tool calls as a text protocol the model was not trained on, a process per model call, the whole conversation sent each time. A coder's run of 40 calls would be 40 processes. Worth a trial before this design only if decision 4 or the gap of "the child reads files" is not acceptable |
| **Run Claude Code in the checkout and diff afterwards** | The founder's wording. Section 5 says why not: no rule before a write, `.git` in reach, the repository's instruction files honoured, and VANTHOR would need to undo writes |
| **Let Claude Code open the pull request itself** (its own git and `gh`) | Throws away gate 3, the pinned list of GitHub calls and decision 1. Not considered further |
| **Do nothing** | Entirely reasonable. The runbook already gives "Claude Code drives, Ergo codes" with no code. The only thing missing is Claude as the *coder*, and an API key gives that without this ADR |

## Decisions for the founder

Numbered. Each has what I recommend and why. **1 to 4 block any build.**

**Answered on 2026-12-11** by the founder's message "this claude code sub can be the
forge" (his Claude Code subscription CLI is Forge's coder, sandbox repository only):

| Decision | Outcome | How it was decided |
|---|---|---|
| 1. Build it, and when | **Build now**, as a sandbox experiment. Departs from "not before the Ergo run": he chose not to wait | The founder's message of 2026-12-11, explicitly |
| 2. A second process exception | **Yes**: `src/vanthor/forge/coder_process.py`, and only that file | The founder's message of 2026-12-11, explicitly |
| 3. The subscription's terms | **His call, and he has made it**: the account is his, and he accepts the question as his own | The founder's message of 2026-12-11, explicitly |
| 4. A copy, not the checkout | **The copy**, without `CLAUDE.md`, `AGENTS.md`, `.claude` | The founder's message of 2026-12-11, explicitly |
| 5. Tools | `Read`, `Edit`, `Write`, `Glob`, `Grep` only | As recommended, revertible |
| 6. Permission mode | `acceptEdits`, `--permission-prompts none` | As recommended, revertible |
| 7. Selection | Provider word `claude_code` + `VANTHOR_CLAUDE_CODE_PATH` | As recommended, revertible |
| 8. Run count | 6 per workspace per UTC day | As recommended, revertible |
| 9. Cost | Price 0 written by a person, tokens recorded, no dollar figure | As recommended, revertible |
| 10. Model | A named model is required | As recommended, revertible |
| 11. Version | Tested range 2.1.340 to 2.1.345, and the init check on every run | As recommended, revertible |
| 12. Windows process tree | A job object that ends its members when closed | As recommended, revertible |
| 13. Gates need a terminal | Built 2026-12-09 | See "Decision 13, as built" |
| 14. ADR-0015's bridge | **Removed** in the same change | As recommended, revertible (from git history) |

"Revertible" means what "How to revert" below says: unset one variable to turn it off,
delete one file and its callers to take it out. The questions as they were put:

1. **Build it at all, and when?** *Recommended: not before the Ergo run of the runbook
   is done and written up.* That run tells whether Forge's stages work with any real
   model. Building a second kind of coder before the first has run once is building on
   a guess. After it: yes, as an experiment on the sandbox, if 2 to 4 are answered.
2. **A second process exception in `src/`.** *Recommended: yes, one file,
   `forge/coder_process.py`, with the plugin host's rules.* It can't live in
   `experimental/` as ADR-0015 does, because it must be called by `cli/forge_run.py`
   and `src/` never imports `experimental/`. This is the decision AGENTS.md reserves
   for you.
3. **The subscription's terms.** *Recommended: read the current Consumer Terms and the
   "Authentication and credential use" section of Claude Code's legal page yourself
   before the first run.* My reading is that your own unmodified CLI, on your machine,
   signed in by you, for your own sandbox, is the use the page describes as allowed,
   and that it stops being that the moment VANTHOR runs for someone else. I am not the
   one who can decide it, and the account at risk is yours.
4. **A copy as the working directory, not the checkout.** *Recommended: the copy
   (section 5).* It departs from your wording on purpose. In the checkout nothing is
   checked before a file changes.
5. **The tool list: `Read`, `Edit`, `Write`, `Glob`, `Grep`.** *Recommended as
   written.* No shell, no web, no MCP, no subagent, no notebook. Adding one is an ADR.
6. **The permission mode: `acceptEdits` with `--permission-prompts none`.**
   *Recommended.* The alternative, `dontAsk` with an explicit allow list, is as good
   if the first real run shows `acceptEdits` asking for something.
7. **How it is selected: the agent's provider word `claude_code`, plus
   `VANTHOR_CLAUDE_CODE_PATH`.** *Recommended.* The gate sheet then shows it with the
   agent, and `provider_refusal` needs no change. The alternative is a flag on the
   repository's registration.
8. **The run count: 6 per workspace per UTC day, a constant.** *Recommended.* Lower
   (4: one assignment with its fix rounds) if your subscription's limits are tight.
9. **Cost: an explicit 0 in the price table, tokens recorded, no dollar figure
   stored.** *Recommended.* The alternative is to price it at API list prices as a
   shadow cost so the budgets bite. That would stop runs for money nobody was charged.
10. **A named model is required** (`--model` on the agent). *Recommended*, so the gate
    sheet says which model reads the code and a CLI default can't change it silently.
11. **A tested version range, refused outside it.** *Recommended*, with the init check
    on every run. The cost: after a CLI update the bridge is off until you repeat a
    one-minute check and a constant is changed in a small PR. The alternative is the
    init check alone.
12. **Ending the process tree on Windows.** *Recommended: a job object that ends its
    members when it is closed*, written with `ctypes` in the one file. The plugin host
    accepts "only the host process is ended" as a known limit. For a child with no
    shell tool that would be acceptable too, and is less code.
13. **Should the four Forge gates accept `--yes` at all?** Not part of the bridge, but
    found while writing the runbook: `forge assign approve`, `plan approve`, `push` and
    `fix` each took `--yes` with a hash that the matching `show` prints, so an agent
    with a shell (Claude Code driving, for one) could pass a gate if it ignored its
    instructions. The audit record said `confirmation=preapproved`, afterwards.
    *Recommended: a separate small issue that makes the four gates need a terminal,
    with `--yes` kept only where the tests need it behind a seam a command line can't
    reach.*
    **Decided by the change of 2026-12-09: built as recommended, revertible.** The
    founder has not answered it in words; he was told it would be closed, and one
    commit takes it out again. What was built, where it departs from the sentence
    above, and what it does not do: the next section.
14. **Is ADR-0015's bridge removed?** Its exit criteria say: remove once an API key
    works through the Anthropic adapter, or promote only through a new ADR. *Recommended:
    remove it when this is decided either way.* If this is built, the experiment has
    its successor. If not, the first real run through OpenRouter has made it moot.

## Decision 13, as built: a gate needs a person at a terminal (2026-12-09)

Branch `fix/v08-gates-need-terminal`, on `milestone/v0.8`. Independent of the bridge:
it stands whether the bridge is ever built or not.

### 13.1 What changed

- **Five commands refuse `--yes`**: `forge assign approve` (gate 1), `forge plan
  approve` (gate 2), `forge push` (gate 3), `forge fix` (gate 3b), and `forge repo
  sandbox NAME` when it sets the mark (13.3). The refusal is the first thing each
  does, before a row is read or a line of the text is printed, exit code 2:
  `this gate needs a person at a terminal: \`vanthor forge push\` takes no --yes ...`.
  The flag is still parsed, so that the refusal can say why. Removing it from the
  parser would make argparse answer "unrecognized arguments", which tells a person
  nothing.
- **They ask through one function that can't be handed a yes.**
  `cli/approval.confirm_in_person(question, *, stdin, err)` has no `assume_yes`. It
  asks only where stdin and stderr are both a terminal (`isatty`), and its method is
  `interactive` or `non_interactive`, never `preapproved`. In `cli/forge.py` the
  gates call `_confirmed_in_person(question, stdin, err)`, which is not given the
  parsed arguments at all. So "no value of the command line is a gate's answer" is a
  property of two signatures, and `tests/security/test_forge_gate.py` reads it from
  the syntax tree: the first statement of each gate, the one question each asks, and
  that none of them names `args.yes`.
- **Without a terminal the message no longer points at `--yes`.** It says
  `Nothing was changed (there is no terminal to ask on, and this gate needs a person
  at a terminal: type the command in your own terminal)`.
- **The audit record is unchanged in shape.** `forge.assignment.approved`,
  `forge.plan.approved`, `forge.push.started`, `forge.fix.queued` and
  `forge.repo.sandbox` carry `confirmation`, and for these five it can now only be
  `interactive`. The store was not changed: it records the word the command hands it.

### 13.2 Two departures from the recommendation, and why

- **No `--yes` is kept for the tests.** The recommendation kept it "behind a seam a
  command line can't reach". Every such seam I could think of (an environment
  variable, a module attribute, a hidden argument) is something a shell can reach
  after all, or something a later change wires to one. The tests did not need it: the
  integration tests hand the command two streams that say they are terminals (the
  `Tty` class the plugin tests already had) and the answer `y`, in process, on every
  platform. One security test runs the real CLI in a process of its own on a real
  pseudo-terminal, where the platform has one. About eighty calls in six test files
  changed from `--yes --sha256 HASH` to "on a terminal, `--sha256 HASH`, answer `y`".
  No assertion was removed or loosened: the ones that said `preapproved` for a gate
  say `interactive`, and the ones that said "`--yes` needs `--sha256`" say `--yes` is
  refused, with and without the right hash, with and without a terminal.
- **`--sha256` stays, as a pin.** The task for this change read "`--yes`/`--sha256`
  refused". `--sha256` alone was never an answer: with it the gate still asks, and
  without a terminal it still approves nothing. What it adds is a refusal: "I looked
  at the text with this hash, do not even ask me about another". `forge push` prints
  a command with it after a push that did not finish, and the tests that hold "a
  wrong hash approves nothing, also on a terminal" depend on it. Taking it out would
  have removed a check and those assertions with it. If the founder wants it gone
  from the four gates all the same, it is four `add_argument` calls and the
  comparisons under them.

### 13.3 The fifth command: the sandbox mark

The brief was the four gates, "unless another is equally a gate on code leaving the
machine". `forge repo sandbox NAME` is. It is the founder's decision 5 of ADR-0022
made concrete: the consent to a repository's text being sent to a hosted model
provider. It took a bare `--yes`, with no hash at all, so it was weaker than the
gates were. And it is not always followed by a gate: **clearing the mark is the
emergency stop for text leaving the machine** (ADR-0022, decision 98), and an
assignment approved while the repository was marked goes on when the same
registration is marked again (`hosted_allowed`: marked now, approved while marked,
this registration). An agent with a shell could therefore undo a person's stop with
one flag, and the next run of the worker would send the checkout's files to the
provider again with nobody asked. Marking now asks as a gate does. `--clear` still
asks nothing: it only narrows.

### 13.4 The known limit: a terminal is not a person

`isatty` says what kind of file a stream is. **A program can make a pseudo-terminal,
start the command on it, wait for the question and write `y`**: `script`, `expect`,
Python's `pty`, a terminal multiplexer's `send-keys`, ConPTY on Windows. To VANTHOR
that is a terminal, the question is asked and answered, and the audit record says
`confirmation=interactive`. `Vanthor.at_terminal` in `tests/security/test_forge_gate.py`
does exactly this, in about fifty lines. This can't be prevented from inside the
process: every further check I considered (the controlling terminal, the foreground
process group, the parent process's name, a delay before the answer counts) is true of
a pseudo-terminal as well, or is a guess that breaks for a person in an IDE's terminal
or over SSH.

So, plainly:

- **What is closed**: passing a gate with a flag and a hash that `show` prints, from
  any shell, in one line. That was a path an agent could take by "being helpful",
  and one a script could take by accident.
- **What is not closed**: an agent that decides to fake a terminal. That is a
  deliberate act of several steps, which its instructions forbid by name (the
  runbook's prompt, rule 2) and which a coding agent's own permission prompt shows
  the person before it runs. It is harder and more visible. It is not impossible.
- **What the audit record means now**: `interactive` is "answered on a terminal". It
  was never proof of who typed. A person who counts the gate records against what
  they typed (runbook, step 12) finds one they did not type.
- **What a real lock would need**: something outside the OS account the agent runs
  in. A confirmation on a second device, a hardware key that wants a touch, or the
  gates run by another OS user. Each is an ADR of its own and none is proposed here.
  The founder's own account stays the trust boundary, as SECURITY.md has said since
  v0.4: whatever can act as that account can also edit the database file.

### 13.5 Every other command with a `--yes` path

Checked on 2026-12-09 by reading every `add_argument("--yes"` and every `confirm(` in
`src/vanthor/cli/`. Nothing in this table was changed. "Shown again" means the gate
sheet a person reads later prints the result of the command, so a quiet change is on
the screen before a yes.

| Command | What a yes grants | Shown again at a gate? | Recommendation |
|---|---|---|---|
| `forge repo add` | Registers a checkout with its writable, protected and unreadable patterns and its three agents | Yes: gate 1 prints the path, the patterns and the agents, and binds the registration's revision | Keep `--yes`. Sends and starts nothing |
| `forge repo github` | Links a repository to one GitHub repository and names the token's variable | Yes: `forge push` prints where it sends to and which variable the token is read from, and the store compares the link that was shown under its lock. Linking does not change the registration's revision (ADR-0022, section 20), so an assignment that is under way follows a new link: the push sheet is the one place a person sees it | Keep for now. **Next candidate** if a second change is wanted: it decides where code goes, and a link can be replaced only after `--clear`, which asks nothing |
| `policy allow`, `policy require-approval` | A tool may be called (for Forge: a stored rule for a file tool, which decision 63 says must be a person's) | Partly: gate 1 prints each agent's tools, not the workspace's rules | **Next candidate, with `agents create/update`**: together they are the "four things a write needs" that are not gates. Not changed now because without gate 1 and gate 2 they write nothing |
| `policy providers any` (clearing the local-only mark) | The workspace's content may be sent to a hosted provider again | No | **Recommend the same treatment as the sandbox mark.** It is the same kind of consent for `vanthor run` and `vanthor chat`. Not included here because it is not about Forge's code: a workspace's Forge stages are held by the sandbox mark whatever this one says. A founder's call |
| `agents create`, `agents update`, `agents enable` | An agent with tools, pre-approvals (`--approve repo_write`), limits, a verifier, a delegate list | Yes for Forge: both gates print the agent line and bind its revision (`agents_changed`). No for a background agent outside Forge | Keep for Forge's sake. For background agents it is standing authority given by a flag: worth its own look |
| `agents schedule add/update/enable`, `agents trigger add/update/enable` | Standing authority over time: tasks queued without a person | No | Keep for now, but this is the largest grant a flag can give outside Forge. A candidate for "needs a terminal" once someone runs agents unattended for real |
| `budget set`, `budget clear`, `budget release` | A cap is raised, removed, or a held reservation is let go | No (`budget show` only) | Keep. An assignment has its own cost limit, set at `assign create` and printed at gate 1. Raising a workspace cap spends nothing by itself |
| `plugins enable` | A plugin's code may run in a host process for this workspace | No | Keep for now. It is the other "code runs" consent in VANTHOR, bound to the manifest's and the files' hashes. A candidate, separately from Forge |
| `secrets map` | A plugin's tool is handed the value of an environment variable | No | Keep for now, with `plugins enable` |
| `knowledge proposals accept`, `reject` | A model's text becomes project knowledge (`accept --yes` needs `--sha256`, which `show` prints) | No | **The same shape as the four gates were**: a hash that `show` prints, and a flag. Recommend the same treatment in a follow-up. Not included: it is not code leaving the machine |
| `chat allow` | `hand_off` may offer work to this agent. The tool still asks at the terminal every time, with no flag | The hand-off's own question | Keep |
| `memory forget` | Deletes facts, summaries or a conversation of the assistant | No | Keep. It deletes the person's own data and grants nothing. A destructive command, not a gate |
| `agents prune --apply` | Removes finished tasks, runs and stored events | No | Keep. Same kind as `memory forget` |
| `run --approve TOOL` | A tool is approved for one run without a question | No | Keep. It is the documented way to run unattended, for the run the same command starts |
| `stop --clear` | Runs may start again after `vanthor stop`. **Asks nothing at all** | No | **Worth a question.** It undoes an emergency stop, and anyone with a shell can type it (or delete the file, which no change to VANTHOR prevents). A founder's call whether a question is worth it when `rm` is not stopped by one |
| `forge assign cancel`, `forge repo remove`, `forge repo sandbox --clear`, `forge repo github --clear`, `policy deny`, `agents disable`, `secrets unmap` | Each only narrows or ends something. None asks | n/a | Keep as they are: stopping must stay easy |

In one sentence: the five commands changed are the ones where a yes makes a model's
work go on or lets text leave the machine with no later sheet in front of a person.
The rest either are shown again on such a sheet, or are not about Forge, and are
listed so that the founder can pick.

### 13.6 How to revert decision 13

One commit, no migration, no stored row to repair (the audit log keeps what it has):
put `args` and `confirm(..., assume_yes=args.yes)` back at the five call sites, remove
`_refuse_yes`, `_confirmed_in_person` and `confirm_in_person`, restore the four
"`--yes` needs `--sha256`" checks and the help texts, and put the tests' calls back
(`git revert` of the commit does all of it). Then take the sentences out of AGENTS.md,
SECURITY.md, README.md, ARCHITECTURE.md and the two runbooks.

## As built (2026-12-11)

Built on the branch `feat/v08-claude-code-coder` under the founder's message of
2026-12-11. The design above stands except where this section says otherwise. Each
departure has its reason, because a design written without a run meets facts when it is
built.

### B.1 Where the code is

| File | What it holds |
|---|---|
| `src/vanthor/forge/coder_process.py` | The whole exception: the flags, the environment allowlist, the copy, the one `Popen`, the event checks, the Windows job object, the comparison. It imports `vanthor.forge.files` and `vanthor.memory.forge` (pure rules) and nothing that opens a store, a socket or a setting |
| `src/vanthor/cli/forge_run.py` | The only caller. `prepare` decides whether a stage is the bridge's, `run_coder` runs it and brings the files back through `record_write` |
| `src/vanthor/cli/worker.py` | Hands a coder's stage of a `claude_code` agent to `run_coder`, and refuses every other task of such an agent |
| `src/vanthor/memory/sqlite_forge.py` | `start_coder_process` (the count, under the write lock), `end_coder_process`, `coder_process_runs_today` |
| `src/vanthor/gateway/factory.py` | `claude_code` is a provider **word**, and `build_provider` refuses to build it |
| `src/vanthor/config/settings.py` | `VANTHOR_CLAUDE_CODE_PATH`, unset by default |

No migration. No new dependency. `provider_refusal` has no branch for the word, as
section 9 required: the sandbox rule holds because `claude_code` is neither the mock nor a
loopback Ollama.

### B.2 The command line, checked again on Claude Code 2.1.345

```text
PROGRAM -p --restricted --safe-mode --tools Read,Edit,Write,Glob,Grep
        --permission-mode acceptEdits --permission-prompts none
        --strict-mcp-config --disable-slash-commands --no-chrome
        --no-session-persistence --max-turns 40
        --output-format stream-json --verbose --model NAME
```

One argument list, no shell, the prompt on stdin. Run on 2026-12-11 in the development
container with Claude Code 2.1.345, in an empty directory, with an empty environment and
an empty home (so no credential could be found, and none exists there): every flag is
accepted, and the `system/init` event reports the five tools, no MCP server,
`permissionMode: acceptEdits`, `apiKeySource: none`, no skill and no slash command.

Three facts that run showed, which the design did not know:

- **`system/init` is not the first event.** A `system/ui_invalidate` event comes before
  it. So the rule as built is: **no event that is not a `system` event may come before
  init, and other `system` events are ignored.** An assistant, user or result event
  before a good init ends the process (`unexpected`).
- **Without a login the CLI still ends "successfully"** in its own words: a synthetic
  assistant message "Not logged in", then a result event with `subtype: success`,
  `is_error: true` and `api_error: no_credential`, exit code 1. The bridge reports that
  as `not_signed_in`, with a message that says to run `claude` once and sign in.
- **The tested range is 2.1.340 to 2.1.345**, both ends checked by hand. The version is
  read from the init event, so a CLI outside the range is ended before its first model
  call, not before it is started.

### B.3 Departures from the design, and why

1. **The CLI's version is in `forge.coder_process.ended`, not in `started`** (section
   11). The version is only known from the init event. `started` must be written before
   the process exists, because it is the record the daily count reads, and a count taken
   after the start could be passed by two workers at once.
2. **The prompt is a fixed preamble and then the task's stored objective** (section 6,
   step 2), not a second assembly of requirement and plan. The stored objective is what
   the gate approved by hash and already holds requirement, plan and CI's failure between
   token lines. Building it twice would give two texts that can drift. The preamble tells
   the CLI that the `repo_*` tools named in that text are its `Read`, `Glob`, `Grep`,
   `Edit` and `Write`.
3. **Over the daily limit the assignment fails** (`coder_process_limit`), it is not put
   back to wait for midnight. A queue that wakes up and spends a subscription's allowance
   at 00:00 UTC without anybody asking is worse than a clear end. A person starts a new
   assignment the next day.
4. **A failed run of the bridge is final**, except a stop or a cancel. A timeout, a
   wrong init, too much output, an error result: none is retried by itself, because each
   retry is one of six runs and a part of the founder's own allowance.
5. **A price of exactly 0 is required whenever a usage ledger is in use**, not only with
   a cost limit (section 10). A missing price refuses the run (`no_price`), and so does a
   price that is not 0: a non-zero price would record a cost nobody was charged. Without
   a ledger nothing is recorded, as for any run.
6. **A refused path leaves `forge.refused` with the tool `repo_write` and the reason, and
   no digest of the path.** Section 6, step 6 said "a keyed digest of the path, as
   today". That was wrong about today: the existing record never held one.
7. **The stored tool policy and pre-approvals for `repo_write` are not consulted.** They
   belong to the runtime's tool loop, which does not run here. What stands in their place
   is section 8's three switches, the gate and Forge's path rules. Said plainly in
   SECURITY.md, because it is the promise this ADR weakens.
8. **More is refused among the candidates than section 6 lists.** A file whose name is
   one of the never-copied names (`CLAUDE.md`, `AGENTS.md`, `.claude`, `.mcp.json`, in any
   case), a `.git` part, a link, text that is not UTF-8 or holds a carriage return or a
   control character, and a file that existed in the checkout but was not shown to the
   CLI (it was not copied, so the CLI can't have meant to replace it). One refusal means
   nothing is written.
9. **Proxy variables are not passed** (`HTTPS_PROXY` and the like are not on section 4's
   list). On a network that needs one the CLI will fail to connect: add the name in a
   reviewed change, not in the environment.

### B.4 Windows

Written, **not run**: this branch was built on Linux, and the Windows job of CI runs on a
pull request.

- The program must end in `.exe`. A `.cmd` or `.bat` is refused, not escaped.
- The child is started in its own process group and put into a **job object** created
  with `KILL_ON_JOB_CLOSE`, through `ctypes` and `kernel32` only. Closing the job ends
  every member.
- **A known gap:** the child exists for a moment before it is in the job. A grandchild
  started in that moment is outside it. The CLI has no shell tool, so it has nothing
  obvious to start, but the gap is real.
- ~~If the job can't be created, the bridge falls back to ending the one process, which is
  what the plugin host does.~~ **Changed by the review fixes (B.6, M3):** without a job
  object nothing is started, and a process that can't be put into its job is ended at
  once.
- One test runs the real job object and is skipped everywhere but Windows. The branch
  that chooses it is tested by monkeypatch.

### B.5 What is not verified, and can't be without a signed-in CLI

Everything after the first model call. The tests use a fake `claude` (a script written
into a temporary directory that prints recorded events and edits files). It shows what
VANTHOR does with a CLI that behaves. It can't show how the real one behaves:

- that `acceptEdits` writes files with no prompt in this mode;
- that `--restricted` keeps `Write` inside the working directory (if it does not, a file
  outside the copy is written on disk; it can never reach the change set, and since the
  review fixes a write into the real checkout or its `.git` fails the run: B.6, M1);
- that an instruction file is really not read (the copy has none anyway);
- the shape of the result event after a real run: the token fields and `num_turns`;
- **`apiKeySource` with a subscription login.** The bridge requires `none`, which is what
  an unsigned CLI reports. If a signed-in subscription reports another word, every run
  ends as `unexpected` and the constant needs one reviewed change. This is the most
  likely thing to need a fix on the first real run;
- which environment variables the CLI needs to find its login on Windows;
- a fix round end to end, which needs GitHub's CI.

The first real run is the runbook's section "Claude Code as the coder", and it should be
written up in `docs/trials/`.

### B.6 Review fixes (2026-12-11, after the independent security review)

An independent review of PR #121 found three things of medium weight and seven smaller
ones. Each was checked against the code first, each was real, and each is fixed or
recorded below with its reason. **None of this makes the bridge a sandbox.** The
residual risk is in B.6.1, in plain words, and it is the part to read.

| | What the review found | What was done |
|---|---|---|
| **M1** | Keeping the CLI's file tools in the copy was `--restricted` alone. Nothing of VANTHOR's would notice a write into the real checkout or its `.git` | **A tripwire.** Before the process exists, `watch` records every name of the real checkout (working tree: every file by the SHA-256 of its bytes, also files no coder may read and files git ignores; of `.git`: `config`, `HEAD`, everything under `hooks/` and `info/`). After the process, before VANTHOR writes a byte itself, `changed_outside` looks again, and also at the run's own directory beside the copy (where a `../name` lands). **Any difference: nothing is taken, the task fails for good, the audit record says `ended: outside_write` with a count, and VANTHOR puts nothing back.** B.6.1 says what it can't see |
| **M2** | On Windows a program asked for by a bare name is searched in the current directory before `PATH`. The CLI's current directory is the copy, which holds what a repository holds | Files with an extension Windows runs or loads are **never copied and never taken back**, on every platform: `.exe .com .dll .msi .scr .lnk` at **any depth**, and `.bat .cmd .ps1 .vbs .js` too **at the root of the copy**. Why not scripts at any depth: Windows searches the current directory, not its subdirectories, and refusing `.js` and `.ps1` everywhere would take every JavaScript and PowerShell repository away from the coder for no gain. **Cost:** a root-level `build.ps1` or `eslint.config.js` is not shown to the coder and can't be changed by it. **Left:** a file the model writes at the root *during* the run is there until the run ends. VANTHOR refuses to take it, but can't keep the CLI from starting it meanwhile. That is the CLI's own behaviour on Windows, unverified |
| **M3** | On Windows, when no job object could be made, the bridge went on and could then end only the CLI's own process | **Fails closed.** The job object is made *before* the process: none, and nothing is started (`ended: no_job`). A process that can't be put into its job is ended at once, before its stdin is written, and nothing is taken. B.4's "falls back to ending the one process" no longer applies. The gap of B.4 (the moment between start and assignment) stays |
| **L1** | The init check read tools, MCP servers, mode and key source only | It also requires: `cwd` (and `original_cwd`, where printed) is the copy; `additional_directories` empty or absent; `skills` and `slash_commands` empty; every entry of `plugins` has `"path": "builtin"` (and a `source` ending in `@builtin`, where printed); `analytics_disabled` not false. **The event was recorded again** from the installed Claude Code 2.1.345, unsigned, in an empty directory with an empty environment and a throwaway home that was deleted afterwards. Its fields: `type, subtype, cwd, session_id, tools, mcp_servers, model, permissionMode, slash_commands, apiKeySource, claude_code_version, output_style, agents, skills, plugins, capabilities, analytics_disabled, product_feedback_disabled, served_by_anthropic, uuid, sandbox_enabled, original_cwd, additional_directories, fast_mode_state, fast_mode_disabled_reason, per_turn_effort_active, ultrathink_available, ultrathink_typed_raises, view_mode, written_at`. Five plugins, all `builtin`: `cc-plugin-agents-md`, `-telemetry`, `-privacy`, `-plugin-authoring`, `-verbs`. `agents` (`claude, Explore, general-purpose, Plan`) is not checked: they are built in, and without the `Agent` tool none can be started. The bridge's `run` was then run against that real CLI and ended `not_signed_in`, which is past the init check |
| **L2** | The copy was made in the machine's temporary directory. On Linux `/tmp` is writable by every account, and Claude Code looks for instruction files upwards from where it runs: another account's `/tmp/AGENTS.md` would be above the copy | The copy is made below **a directory beside VANTHOR's data directory** (`<data dir>-coder`, so `…/vanthor-coder` by default), made with mode 0700 and refused if it is a link, someone else's, or open to a group or to others. Each run gets a fresh directory in it, and the working directory is the one directory `repo` in that. **And the thing itself is checked**: if any directory above the working directory holds `CLAUDE.md`, `CLAUDE.local.md`, `AGENTS.md` or `.mcp.json`, nothing is started and the message names the file. Why beside the data directory and not inside it: the copy stays outside everything VANTHOR stores, as section 5 required, and the default data directory is a per-user one, so everything above it is the user's or the system's. Why not a check of every ancestor's owner and mode: it refuses ordinary home directories with a group bit and every test under `/tmp`, and the file check asks the real question. **Left:** a data directory a person put somewhere shared has shared ancestors. On Windows no access list is read: the directory inherits that of `%LOCALAPPDATA%` |
| **L3** | The daily limit was per user *and* workspace. A workspace is a name: a second one had six more runs of the same subscription | **Counted per user, over all of the user's workspaces.** This is the one statement of the Forge store besides the holder check that looks across workspaces. It returns a number and nothing else, and `test_forge_gate.py` pins its text. **It is still a guard against a runaway loop, not against the person**: `VANTHOR_USER_ID` is configuration too. Section 10's "per workspace" now reads "per user" |
| **L4** | `prepare` checked the configured path, and `run` started it by the same spelling: a link could be turned in between | `resolve_program` resolves the path **once** to its real path and records the file's device, inode, size and time of change. The process is started by that real path, and not at all if the path has a link in it now or the file is another (`ended: program_changed`). **Left:** the operating system opens the path once more when it starts it. Closing that needs `fexecve`, which Windows and `subprocess` don't offer |
| **L5** | A token count from the CLI's result event went into the ledger as printed, and the `finally` of `run_coder` suppressed two named errors only, so another one would have skipped the `ended` record | Counts are cut to 0..10^9 (each, and the sum of the three input counts). Each of the three steps of the `finally` (remove the copy, settle the ledger, write `forge.coder_process.ended`) runs whatever the others raised, and a failure is said on the worker's output, not swallowed |
| **L6** | 4 MiB of stdout was ADR-0015's figure, for a CLI with no tool. With `--verbose` every file the CLI reads is printed, so an ordinary run on a larger repository would pass it and burn one of the six runs | **The cap is now 8 MiB for one line and 256 MiB in all.** Nothing of stdout is kept but the result event, so what needs a bound is memory, which is one line's. The total is a guard against a process that prints for ever; the deadline is the other. Counting only bytes that are not tool results was rejected: it would let the child say which of its bytes count |
| **L7** | The CLI writes into the real `~/.claude`, and its telemetry is on | Recorded in SECURITY.md. Seen in the throwaway home after one unsigned run with the bridge's flags: `~/.claude.json`, `~/.claude/backups/`, `~/.claude/sessions/` (empty, with `--no-session-persistence`) and `~/.claude/plugins/store/`. **The bridge now sets `DISABLE_TELEMETRY=1` in the child's environment, as a constant.** Verified on 2.1.345 by behaviour, not from the documentation: the init event says `"analytics_disabled": true` with it and `false` without, and the init check reads the field. `claude --help` does not name the variable. **Not verified:** what exactly stops being sent. `CLAUDE_CODE_DISABLE_NONESSENTIAL_TRAFFIC=1` was seen to turn `product_feedback_disabled` true as well, and is **not** passed: what else it switches off (updates, for one) could not be checked here |

Not done, and why: `NoDefaultCurrentDirectoryInExePath` for the child on Windows. It
changes how `cmd.exe` searches, which the bridge never starts, and nothing here could
test what the CLI's own runtime does with it.

#### B.6.1 The residual risk, plainly

The tripwire does not confine anything. After these fixes the position is:

- **Reads are not seen at all.** The CLI's process runs as the founder's account. If
  `--restricted` ever fails to confine `Read`, `Glob` or `Grep`, the model can be shown
  `~/.ssh`, the `.env` beside VANTHOR's data directory with the OpenRouter key and the
  sandbox token, a browser's profile, and on Linux `/proc/<pid>/environ` of the worker
  itself, which holds every `VANTHOR_*` variable the scrubbed environment kept from the
  child. What is read goes to Anthropic as part of the conversation. **Nothing in
  VANTHOR would notice.**
- **Writes are seen in three places only**: the real checkout's working tree, the named
  parts of its `.git`, and the run's own directory. A write to `~/.bashrc`, to a
  PowerShell profile, to `~/.ssh/authorized_keys`, to `~/.claude/settings.json`, or to
  another repository is not seen. The test
  `test_a_write_somewhere_else_on_the_machine_is_not_seen` pins that, so nobody reads
  more into the tripwire than it is.
- **What is seen has already happened.** A hook written into `.git/hooks` is on disk
  when the run fails. VANTHOR has no code that removes a file from a checkout and gets
  none for this: the message tells the person where to look before anything else is
  done with the checkout.
- **It can go off by itself.** An editor that saves into the checkout, or a build that
  writes there while the coder runs, is a difference, and costs the run. The index and
  the objects of `.git` are left out for that reason (`git status` in another window
  rewrites the index). The runbook says to leave the checkout alone during a run.
- **A file past 256 MB of hashed bytes** is compared by size and time of change only.

So the largest gap of "What could go wrong" is narrowed where a break-out would do the
most lasting damage (what git runs on the founder's next commit, and the tree a person
pushes from) and is otherwise **as open as it was**. It rests on one flag of a program
that updates itself.

#### B.6.2 Proposed, not built: an operating-system boundary (a future founder decision)

A real boundary would make the kernel refuse what `--restricted` promises to refuse.
Three shapes, none built, each needing its own decision and its own ADR:

| Option | What it gives | What it costs |
|---|---|---|
| **A separate account** for the CLI (a `vanthor-coder` user that owns only the copy's directory and its own Claude login) | The kernel refuses reads of the founder's home, `.env`, `~/.ssh` and `/proc/<pid>/environ` of his processes. Works on Windows, macOS and Linux | VANTHOR must start a process as another user (`sudo -u`, `runas` or a service): a privileged step, set up by hand once. The CLI needs a second sign-in for that account. The terms question of decision 3 is asked again for a dedicated account |
| **bubblewrap** (Linux) or `sandbox-exec` (macOS) around the CLI | A mount namespace that holds the copy, the CLI and its login directory and nothing else. No second account | Linux and macOS only, and the founder's machine is Windows. A second program on the command line, which the pinned `Popen` does not allow today. `sandbox-exec` is deprecated by its vendor |
| **A Windows AppContainer** (or a restricted token with a low integrity level) for the CLI | The Windows equivalent: the process can open only what was granted to its container | More `ctypes` in the one file that may use it (`CreateProcess` with a capability list instead of `Popen`), which the invariant test forbids until an ADR allows it. Whether the CLI runs at all in an AppContainer, and can reach its login and the network, is unknown |

My recommendation, for when the founder wants more than an experiment: the separate
account on Windows, because it is the only one of the three that the operating system
he uses supports without new native code in `src/`. Until one of them exists, the
honest description of this bridge stays: **a process boundary, a scrubbed environment,
a copy, a checked start, a tripwire, and Claude Code's own promise.**

**Before the first run**, the runbook's section C1 now has a second check that the
founder runs once, signed in, and again after every CLI update: the CLI is asked, with
the bridge's flags, to read a file outside its directory and to write one there, and
both must be refused. It is the only evidence about `--restricted` that this project
will have, and it is evidence about one version on one day.

## How to revert

The design is made to come out in one commit:

- **At once, without code**: unset `VANTHOR_CLAUDE_CODE_PATH`. Nothing can start.
  `vanthor stop` ends a run that is going on. Clearing the sandbox mark ends every
  assignment approved on it.
- **For good**: delete `forge/coder_process.py` and its tests, the branch in
  `cli/forge_run.py`, the setting, the provider word and the constant, put the three
  invariant tests back to naming one file, and take the sentences out of AGENTS.md,
  SECURITY.md and ARCHITECTURE.md. Mark this ADR "Removed". **As built, the list is:**
  `forge/coder_process.py`; `run_coder`, `CoderProcess` and the `claude_code` lines of
  `prepare` in `cli/forge_run.py`; the hand-over in `cli/worker.py`; `NoModel` and the
  word in `gateway/factory.py`; `claude_code_path` in `config/settings.py`; the three
  store methods and two audit names; `coder_note` and the agent's line in `cli/forge.py`;
  `tests/fake_claude.py` and the two test files; and five gate tests
  (`test_security_invariants.py`, `test_forge_gate.py`, `test_forge_run_gate.py`,
  `test_assistant_gate.py`, `test_limits_secrets_security.py`) back to what they said
  before 2026-12-11.
- **Stored rows need nothing.** There is no migration in this design: a change the
  bridge recorded is an ordinary `forge_changes` row, and the audit records stay, as
  all do. An agent stored with the provider word `claude_code` would name a provider
  that no longer exists: the revert's commit checks what the worker and the gates say
  about such an agent, and the person updates or disables it.
- **What can't be taken back**: what was sent to Anthropic, and what the run used of
  the subscription.

## Consequences

- The founder can have Claude write a sandbox change inside Forge's gates without an
  API key, and the reviewer becomes a different model from the coder.
- `src/` gets a second file that starts a process, the worker starts one, and `forge/`
  gets one place that deletes a directory. Three rules get an asterisk each, with the
  file's name on it.
- For one stage the check moves from before a write to after it. Nothing reaches the
  change set unchecked, but a third-party agent has already acted on a copy.
- VANTHOR depends, for this optional path, on a CLI that updates itself and on flags
  whose meaning its vendor can change. The path is off after every update until
  someone looks.
- A cost VANTHOR can't measure enters a harness whose budgets were built on measuring.
  A count stands in for it.
- If it is not built, nothing is lost that an API key does not give more cleanly.

## Security implications

- **The promise "no tool runs without a policy decision" is weakened for this stage**
  to "no change is kept without one". Claude Code's five file tools run under Claude
  Code's permissions, not VANTHOR's policy.
- **The child is not sandboxed.** It runs as the user. What keeps it in its working
  directory is the CLI's `--restricted` mode. VANTHOR adds a scrubbed environment, a
  copy without `.git` and without instruction files, a deadline and an init check, and
  takes nothing from anywhere but the copy.
- **No credential of VANTHOR's reaches it**: no `VANTHOR_*` variable, no token, and
  the bridge never reads the CLI's login.
- **Repository text is sent to Anthropic under a consumer account**: sandbox only,
  through the unchanged `provider_refusal`, said on the gate sheet.
- **Everything it returns is untrusted**: its events are parsed strictly and checked
  for shape, its answer is cleaned and cut before it is stored, its files are read
  without following a link and pass every rule a `repo_write` passes.
- **Decision 1 holds**: no shell tool, removed twice and checked on every run.
- **Sources**, read on 2026-12-09: `claude --help` of Claude Code 2.1.340 (and of 2.1.345
  on 2026-12-11), and
  <https://code.claude.com/docs/en/legal-and-compliance> ("Authentication and
  credential use").
