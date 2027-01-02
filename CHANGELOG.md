# Changelog

All notable changes to VANTHOR are documented here. The format follows
[Keep a Changelog](https://keepachangelog.com/en/1.1.0/), and the project uses
[Semantic Versioning](https://semver.org/).

## [Unreleased]

### Removed (Phase 2, A6)

- **The old wiring of `run`, `chat` and the worker**, with the constant that
  chose it and `cli/old_chat_memory.py`. Nothing outside `application/` puts
  a run together any more, and a test says so. No command, setting or table
  changed. [Setup](docs/development/setup.md#updating-a-copy-you-already-have)
  says what updating past Phase 2 takes, and how to go back.

### Fixed (Phase 2, A6)

- **`vanthor chat eval` measured a request that `vanthor chat` does not
  send.** Its instructions described `remember`, which the evaluation does
  not offer. It now asks the same service as a chat turn. Scores from before
  are not exactly comparable with new ones.

### Changed (Phase 2, A5)

- **A queued task is run by the service `run` and `chat` use.**
  `cli/worker.py` put its own runtime together. It now asks
  `vanthor.application` and keeps what is about the queue: the claim, the
  lease, the stored log, the outcome. What a task does is unchanged. 15
  cases were recorded from the old worker first, and a test compares each
  with the same question asked with `vanthor run`.

### Changed (Phase 2, A4)

- **What the assistant remembers is behind a narrow interface.** Collecting
  facts, summaries and recalled turns for a line, and summarising afterwards,
  moved from `cli/chat.py` to `vanthor.application.assistant_memory`. It
  names the few things it needs of a store, and deleting or editing a memory
  is not among them. No command, setting or table changed. The old code
  stays behind the same constant as the old wiring until A6.

### Fixed (Phase 2, A4)

All four need the same conversation in two windows, or a conversation
changed by a command while it is open.

- **A deleted conversation was sent once more.** After `sessions delete` (or
  a rewind) in another window, an open `vanthor chat` sent its summary and
  recalled turns to the model with the next line.
- **Memory stayed off after `memory forget --session`** until the chat was
  left, though the message said "until they are removed".
- **A conversation with outdated memory searched another one**, if one was
  called `NAME.none`.
- **The same turns could be summarised twice**, once from each window. The
  second is refused.

### Changed (Phase 2, A3)

- **One execution policy per run** (ADR-0033). What the workspace, the
  agent, the run and the interface say about a tool is now one object, and
  the strictest answer wins. Only the workspace can grant.
- **`vanthor run --deny-tool NAME` hides the tool**, as `vanthor chat`
  did already. The model was shown it and refused. If a model names it all
  the same, the audit record is `tool.rejected` and no longer
  `policy.denied`. A tool the *workspace* doesn't grant is still shown and
  refused with the reason.
- **In a worker, a yes is believed only if it was given beforehand**,
  whichever approver returned it.

### Fixed (Phase 2, A3)

- **A hand-off got round `--deny-tool`.** In `vanthor chat --deny-tool
  calculator` the model could hand work to an agent that has the calculator,
  and the task ran with it after a yes that didn't mention it. `hand_off`
  now leaves such an agent out, refuses it again after the yes, and the
  conversation says so when it starts.

### Changed (Phase 2, A2)

- **One service builds a turn.** `vanthor run` and `vanthor chat` each put
  the runtime together by hand. Both now ask `vanthor.application`, a new
  layer between the command line and the runtime (ADR-0032), and a second
  interface can ask it too without importing the command line. No part of a
  turn has a default there, so one that is forgotten is an error instead of
  a missing stop check. What the commands do is unchanged: the recordings
  of A1 match without being written again. The old wiring stays behind one
  constant until A6. New for a later interface: a turn can name the session
  revision it last saw, and is refused as `session_conflict` before the
  model is asked if the session has changed since.

### Added (Phase 2, A1)

- **Recordings of what a turn does.** 38 cases of `vanthor run` and
  `vanthor chat`, recorded from the real command and compared on every test
  run, and the same cases through the runtime in memory. No behavior
  changed. Phase 2 moves code out of the command line, and these say
  whether a move changed anything.

### Fixed (Phase 1 review, small findings)

- **R8. A Forge writer that lost its turn is told so.** A write whose batch
  was reconciled between its two transactions wrote nothing and was told
  "partial or uncertain write batch, inspect the checkout". It is now told
  that nothing was written and that the write was superseded.
- **R9. The assistant is told only of the tools a turn offers.** With
  `--no-tools`, `--deny-tool`, or nobody on `hand_off`'s list, the
  instructions still explained `remember` and `hand_off`. A model told it
  can remember, where it cannot, says so to the person and nothing is
  stored. The instructions are now built from the turn's tools, and say in
  one sentence what is not available. With both tools they are word for
  word what they were.
- **R10. A Forge write is one file.** The store could still publish a
  batch of several files, a path left from the coder import that was
  removed. It had no caller, and it wrote the first file before it looked
  at the second. The path is removed. A batch of several files that an
  older version left in a database is still reconciled.
- **S7. Measured and kept: the write lock is held while a Forge file is
  written.** No behavior changed. The hold is 5 ms for a file of the
  largest size against a busy timeout of 5 seconds, and it is what keeps a
  reconcile from judging a file that is half written. A test now holds
  that behavior and its price, and ADR-0029 has the numbers. Found on the
  way: `audit export` holds the same lock for about a second per 100,000
  records.
- **A credential in a Forge requirement is refused before it is stored.**
  `forge assign create` now refuses a title or a requirement that contains
  a credential this machine knows, as `agents enqueue` refuses an
  objective. Until now the text was stored, printed by `assign show`,
  approved, and refused only when the worker took the stage's task.
- **No new agent names the Claude Code CLI.** `agents create` and
  `agents update` refuse `--provider claude_code` where it is typed. They
  used to store it and print the agent like any other, and every task of
  that agent then failed. An agent that has the word from before is still
  shown, and `agents update NAME --provider ...` gives it a model.
- **A task is not run without a tool its agent was given, whatever the
  reason the tool is gone.** A task whose agent names a tool that is no
  tool of the workspace any more (its plugin was disabled or removed)
  fails with `tool_unavailable` before a model is asked, and is not tried
  again by itself. It used to run without the tool, with one line on the
  worker's error stream, and end as completed. A tool the policy does not
  grant is a different case and unchanged: its calls are refused in the
  run.

### Changed (Phase 1, B10 part B): a tool call that ended without an answer is not repeated without a person

- **In a run, the same tool is not run again on the model's word.** After a
  call of a tool that changes something timed out or failed unexpectedly, a
  later call of that tool needs a yes typed at a terminal. An approval
  given beforehand does not count. In a background run the call is refused
  with `effect_unknown`. It used to run, and a tool that sends something
  could deliver twice.
- **A task is not tried again by itself after such a call.** With attempts
  left, a task whose run failed after an unanswered call, or whose worker
  died inside one, is `failed (effect_unknown)`. **This changes behavior:**
  such tasks used to go back in the queue.
- **`vanthor agents retry` asks.** It refuses a task with such calls until
  it is given `--effects-reviewed`, which lists them and asks at a
  terminal. There is no `--yes` for it. `vanthor agents task` shows the
  calls, and its JSON has `effects_unknown`.
- **A later run of the task is told** what earlier runs left without an
  answer, in a note the harness adds to the objective.
- A tool can declare `repeat_safe`. Forge's `repo_write` does. A plugin's
  declaration is ignored.
- Migration 27 adds the table `agent_task_effects`. A version 26 database
  is still read. [ADR-0031](docs/decisions/0031-effects-with-an-unknown-outcome.md).

### Changed (Phase 1, B10 part A): a cost limit is asked before a model call

- **A model call that could pass a cost limit is not made.** `max_cost`, a
  workspace's budgets, an agent's budget and an engineering assignment's
  cost limit were looked at after each model call, so each could be passed
  by the call that reached it. Before each call the runtime now computes
  the most it can cost (the request's size and the whole output limit, at
  the dearest price among the models that may answer) and does not make a
  call that does not fit. **This changes behavior:** a run stops earlier,
  with money left; a limit below one call's upper bound makes no call; a
  model with no price is not called under a limit (it used to be called
  once).
- **A task at the end of a budget waits.** A background task whose first
  model call does not fit what the day's or the agent's budget has left is
  handed back, as a task the budget did not admit. It used to make the
  call, pass the budget and fail.
- **An assignment fails for its cost limit without passing it.** The run
  that is stopped ends with `forge_cost_limit`, and `forge assign show`
  says the rule where "REACHED" would not be true.
- ADR-0012, ADR-0018, ADR-0020 and ADR-0022 are amended. 42 existing tests
  stated the old rule and have new expectations, listed in
  `docs/devlogs/2026-12-21.md`.

### Fixed (Phase 1, B12)

- **Cancellation tests observe readiness.** The test that stops a run in
  another process waited one second and assumed the run had started. On a
  slow start it failed on a correct program. It now reads the run's events
  file, and is repeated with an interpreter that starts 2.5 seconds late.
  Four in-process tests and two of B11's tests wait for an event in place
  of a pause. Tests only: no behavior changed.
- **One capability matrix.** `docs/development/capability-matrix.md` says
  what is shipped, with dated evidence and the owner of each gap, and a
  test fails when a command has no row or a linked file is gone. README,
  ARCHITECTURE (section 13) and SECURITY no longer say that Bedrock,
  summaries, audit export, per-agent budgets and retention are missing, or
  that search statistics are shared between scopes.

### Fixed (Phase 1, B11)

- **A file write no longer begins after its caller was told the call is
  over.** The work of Forge's `repo_write` runs in a thread. When the
  tool's timeout passed or the run was stopped while the write waited for
  the database, the model was told "tool timed out" and the file was
  written afterwards. `repo_write` is now a coroutine: a timeout or a stop
  cancels it, its thread is told, and the thread asks under the store's
  write lock before a byte changes. A write that had not begun is refused
  with the new reason `abandoned` and leaves no intent. A write that had
  begun is finished and recorded. What a tool is handed (`ToolContext`) is
  unchanged, and Forge's tools module still starts nothing itself: the
  new `off_loop()` of the registry module is handed to it.
- **A `tool_timeout` no longer reads as "nothing happened".** Its message
  now says that a change the tool had already begun may still be
  completed, and to look before asking again.
- A stop between two files already kept the second from being written. A
  test pins it now.
- The other half of B11, the import of several files after a coding
  process had ended, no longer exists: that code was removed with the
  Claude Code bridge (R7).

### Fixed (Phase 1, B09)

- **Forgetting a conversation deletes what was shown, in one write.**
  `vanthor memory forget --session NAME` asked about a number of messages
  and then deleted whatever the conversation held by the time of the
  answer, in two separate writes: a turn that arrived in between was
  deleted unseen, and an interruption between the writes left the turns
  with their memory gone and an audit record that said "forgotten". Now
  the turns, the summaries, recalled pieces, embeddings, hand-off records
  and the audit record are one transaction, and it is bound to the
  revision of the conversation that the command read. If the conversation
  changed since, nothing is deleted, the command says what changed and
  exits with 1, and running it again asks about the current state. This
  holds with `--yes` too. The audit record now also carries the number of
  messages. `SQLiteAssistantStore.forget_session` takes the revision as a
  required argument.

### Fixed (Phase 1, B08)

- **Events that were not delivered are reported.** `--events-file` pointed
  at a directory used to lose every event of a run without a word, with
  exit code 0. A path below a file ended `vanthor run` in a traceback.
  Now `vanthor run`, `agents run-due` and `agents work` refuse an events
  file they can't open for appending before anything starts (exit code 2).
  Events lost during a run are counted per sink: `vanthor run` warns on
  standard error and lists them under `events_undelivered` in `--json`,
  and its exit code stays the run's. The worker reports a problem (exit
  code 1) and an `events_undelivered` count per task. No result changes
  and nothing is run again.

### Fixed (Phase 1, B07)

- The plugin host's platform branches type-check for Windows.
  `mypy --platform win32` reported 12 errors (7 in the plugin host, 5 in
  the since removed coder bridge) because the code probed for POSIX
  functions with `hasattr`, which a type checker cannot follow. It asks
  `sys.platform` now. Behavior is the same on Linux, macOS and Windows.
  CI type-checks for Windows in the Linux job and natively in the Windows
  job, so this cannot come back unseen (review finding R6).

### Removed (Phase 1 review)

- **R7. The Claude Code coder bridge.** ADR-0030 had switched it off. The
  code that copied a checkout and started the Claude Code CLI
  (`forge/coder_process.py`), the function that called it, the count of its
  runs per day, the line of `vanthor status` about them and its tests are
  deleted, so the restriction no longer depends on one guard staying in
  place. `subprocess` is allowed in one file again (the plugin host).
  `VANTHOR_CLAUDE_CODE_PATH` is no longer a setting: it is ignored if set.
  An agent stored with `--provider claude_code` is still read and shown,
  and every task of it is refused (`forge_coder_process_off` for a coder's
  stage, `forge_coder_process_only` otherwise) without asking a model. See
  the second amendment in
  [ADR-0030](docs/decisions/0030-process-isolation.md).

### Fixed (Phase 1 review, workers)

- **R3.** A worker no longer runs a task whose agent names a tool of an
  enabled plugin. Workers load no plugin (ADR-0030), and such a task used
  to end as `completed` without the tool and without a word. It now fails
  with `tool_unavailable`, asks no model, and is not retried by itself.
  Run the work in the foreground, or take the tool from the agent. See the
  amendment in [ADR-0030](docs/decisions/0030-process-isolation.md).

### Fixed (Phase 1 review, recovery)

- **R2.** Recovery of an interrupted Forge write no longer needs the
  sandbox mark, so a mark cleared while a batch was pending does not leave
  an assignment that can be neither recovered nor cancelled. New:
  `vanthor forge changes ID --abandon` ends a batch that recovery can't
  resolve, after a yes at a terminal. It fails the assignment, records
  `forge.batch.abandoned`, and reads and changes no file.
- **R4.** `forge changes ID --reconcile` (and `--abandon`) now need the
  `decide` permission, like `forge assign cancel`. The plain listing still
  needs `read`. A batch that recovery resolves leaves a
  `forge.batch.reconciled` record with the account that ran it.
  See the amendment in [ADR-0029](docs/decisions/0029-forge-write-recovery.md).

### Fixed (Phase 1 review)

- **R1.** The agent revision of a Forge stage is now checked by Forge when
  the stage's run is prepared, and no longer by the task queue. A stage
  whose agent changed after queueing (or that was queued before schema 25)
  is refused with `forge_agents_changed`: a planning or working assignment
  fails with a recorded reason, and a review ends without a verdict. Nothing
  stays queued, so `agents run-due` no longer reports the same blocked task
  on every round. `agents retry` accepts such a task again and the run
  refuses it. See the amendment in
  [ADR-0027](docs/decisions/0027-forge-stage-revisions.md).
- **R12.** `forge push` compares the four-eyes rule before it looks at an
  interrupted write, so an account the rule turns away is told only that.

### Security (Phase 1, B06)

- Workers omit all plugin code. Trusted plugins require an interactive foreground
  terminal for `tools`, `run` and `chat`. The Claude Code bridge refuses launches
  pending independently verified OS confinement. See
  [ADR-0030](docs/decisions/0030-process-isolation.md).

### Fixed (Phase 1, B05)

- Forge records the entire write batch before changing the checkout. A
  retry checks the files before dispatch. Use `vanthor forge changes ID`
  to inspect a partial batch and `vanthor forge changes ID --reconcile`
  to repair matching database records without editing the checkout.
  See [ADR-0029](docs/decisions/0029-forge-write-recovery.md).

### Security (Phase 1, B04)

- Reject prompts containing known credentials before dispatch. Mask saved
  replies, structured messages, session reads and memory exports. Retained
  JSONL `model.delta` events now omit `data.text`. Consumers can read the
  cleaned answer from the completion event. See [ADR-0028](docs/decisions/0028-credential-handling.md).

### Fixed (Phase 1, B03)

- Chat's `--no-tools` disables all model tools and skips plugin loading.
  `--no-memory` withholds optional context, including status and hand-off
  reports. Pending reports remain available when memory is enabled again.
  The dispatch evaluation rejects `--no-tools` except when listing cases.

### Fixed (Phase 1, B02)

- Forge records the agent revision on each queued stage. A changed or missing
  revision stops the stage from running (see "Phase 1 review" above for where
  the check is made). Stop workers before upgrading to schema
  25. Older queued stages need [fresh approval](docs/runbooks/forge-with-claude-code.md#fresh-approval-for-a-blocked-stage).

### Fixed (Phase 1, B01)

- Ollama's output limit now takes precedence over tool calls in both whole and
  streamed replies. A truncated response retains reported usage and ends as
  `output_truncated` before tool dispatch. Unknown Ollama stop reasons and
  normalized end-of-turn replies carrying calls fail as `invalid_model_response`.

### Added (v0.8 slice 8: workspaces as tenants, ADR-0024 section 9 and 9.5)

**A role is a recorded rule for honest use, not a security boundary.** Whoever can read
the database file can read everything in it. A role decides which person may type which
command, and puts that on the record.

- **`vanthor members add ACCOUNT --role ROLE | remove ACCOUNT | list`**: a members list
  per workspace, by operating-system account, with one of four roles (owner, operator,
  requester, auditor). Each change is asked and audited. The first account on a list
  must be an owner, and the last owner can't be removed or given another role.
- **A workspace without a members list behaves exactly as before.** Nothing is checked
  and nothing new is recorded.
- **One role check** for every command, before it starts. A command the table does not
  know needs an owner. A refusal names the roles the command is for and is an audit
  record (`role.refused`: the command's name, never its arguments).
- **`actor_role`** in every audit record a listed person causes: the role they acted in.
- **`vanthor members four-eyes on|off`** (off by default). With it on, the account that
  created an assignment or queued a task does not approve its own: the assignment, the
  plan, the push, a fix round, and a knowledge proposal. Compared in the store, in the
  write that approves.
- **`vanthor audit export --to FILE [--since] [--until]`**: the audit log as JSON Lines
  with a manifest beside it (`FILE.manifest.json`: counts, first and last hash, the
  file's SHA-256). The export is itself a record. Owner and auditor.
- **`vanthor audit verify FILE`**: checks an exported file's hash chain and its manifest
  with no database, on any machine. It says what it can't know: whether records before
  the first or after the last are missing.
- **`vanthor audit retention [--days N | --clear]`**: how long the workspace says it
  keeps audit records. **Stated and reported, never enforced**: no command deletes an
  audit record, and `vanthor status` says how old the oldest one is.
- **`vanthor report TASK | --assignment ID --to FILE [--with-answers]`**: one Markdown
  file about a task or an assignment, written by the harness from stored rows and audit
  records. No model writes a word of it. A requester gets one only for what they asked
  for.
- `vanthor status` says that a workspace has a members list, and
  `--all-workspaces` shows a listed workspace only to an account that reads there.
- **Migration 24**: `workspace_members`, `workspace_rules`, and one column,
  `agent_tasks.queued_by`. A version 23 database is read as it is by every command that
  only looks.
- `docs/development/tenants.md` documents all of it.

**Nothing is deleted** by this slice except a row of the members list on
`members remove`. No new setting, no dependency, nothing that listens.

### Changed (v0.8 slice 8, after an independent review: ADR-0024 section 9.6, decisions 123 to 137)

- **`vanthor chat`, `vanthor run --session ID` and `vanthor run --resume` need an
  owner** in a workspace with a members list. A requester could read and write the
  assistant's memory through the conversation and continue another account's session:
  a session records no account. A requester's `vanthor run "..."` still starts a new
  one.
- **A four-eyes refusal of a knowledge proposal is an audit record**
  (`knowledge.proposal_refused`, reason `four_eyes`), written after the refused write
  was undone, as `forge.refused` is.
- **`vanthor audit verify FILE` is stricter**: a line with a key an export does not
  have, or with a key twice (at any depth), is refused. A file with a header and no
  record fails (`EMPTY`). A leading UTF-8 byte order mark is read past and named. The
  output says that the header's dates are under no hash, and the manifest check
  compares them.
- **`vanthor stop --clear` is refused from another workspace** when the brake was set
  in a workspace that has a members list: the stop file now records who set it and
  where. A brake of a workspace without a list, and a stop file made by hand, are
  released as before.
- **`members four-eyes on` and `audit retention --days | --clear` ask first** (`--yes`
  where there is no terminal), like every other change to a list or a rule. *Scripts
  that call them need `--yes` now.*
- **A database written by a newer VANTHOR is refused by the role check**, as the
  documentation already said. `vanthor stop` still works.
- **`role.refused` is recorded once for an account and a command in a UTC hour.** A
  timer whose account is not on the list no longer adds a record a minute.
- `audit export --since/--until` take `YYYY-MM-DD` or a full time with a `T`, and
  nothing else: `20261211` was read as midnight and is now refused.
- An export whose `audit.exported` record can't be written is removed again, with its
  manifest.
- An account on a members list may be `name@domain`, as a machine joined to a directory
  reports it. Names are compared in Unicode form NFC, and `ß` counts as `ss`.
- Documented: the two paths where one person still passes the four-eyes rule (a
  schedule or trigger, and the creator of a Forge assignment for proposals from it), the
  two records that carry no `actor_role`, that the timer's account must be owner or
  operator, and two known limits (a locked database refuses after 5 seconds also in a
  workspace without a list; paths are compared exactly on a file system that ignores
  case).

### Added (the Amazon Bedrock provider, ADR-0023, PR #98, merged into v0.8)

- **`--provider bedrock`**: Amazon Bedrock's Converse API with a Bedrock API key
  (`AWS_BEARER_TOKEN_BEDROCK`), `VANTHOR_BEDROCK_REGION` and `VANTHOR_BEDROCK_BASE_URL`.
  Standard library only, no SDK, no SigV4, no streaming yet (`--stream` answers whole).
  It costs money, and prompts leave the machine.
- **With v0.8**: `bedrock` is one of the built-in provider names (beside `compat_NAME`
  and `route_NAME`) and can be a route of the router or of a chain. It is always a
  hosted provider: Forge allows it for the sandbox repository only, and a workspace
  marked local-only refuses it, also with an endpoint override at a loopback address.
  Its key is removed from everything a run stores. `VANTHOR_MAX_OUTPUT_TOKENS` is one
  setting, as ADR-0023 and ADR-0024 (decision 42) both defined it.
- The message for a provider name that is none now lists `bedrock` too.
### Security (the Claude Code coder: fixes after the independent review, ADR-0026 B.6)

- **A tripwire on the real checkout (M1).** Before the CLI starts, every file of the
  checkout (by SHA-256) and what git runs or is configured by (`.git/config`, `HEAD`,
  `hooks/`, `info/`) is recorded. After it ended, and before VANTHOR writes anything, it
  is compared, with the run's own directory beside the copy. Any difference: nothing is
  taken, the task fails for good, `forge.coder_process.ended` says `outside_write` with
  a new count `outside`. **Not a confinement**: a read outside the copy and a write
  anywhere else on the machine are still seen by nothing. ADR-0026, B.6.1, says so in
  plain words, and B.6.2 proposes an operating-system boundary that is not built.
- **Windows: nothing runnable in the CLI's directory (M2).** `.exe .com .dll .msi .scr
  .lnk` at any depth and `.bat .cmd .ps1 .vbs .js` at the root of the copy are never
  copied and never taken back.
- **Windows: no start without a job object (M3).** The job is made before the process.
  None, or a process that can't be put into it: `ended: no_job`, nothing taken.
- **The init check reads more (L1)**: the copy as the only directory, no skill, no
  command, only built-in plugins, telemetry off. Recorded again from Claude Code 2.1.345.
- **The copy is below a private directory beside the data directory (L2)**, mode 0700,
  not in the machine's temporary directory, and nothing starts below a `CLAUDE.md`,
  `AGENTS.md` or `.mcp.json`.
- **The daily limit is per user, over all workspaces (L3).**
- **The program is resolved once (L4)** and started by its real path, and not if the
  file changed since `prepare` (`program_changed`).
- **Token counts from the CLI are cut to 0..10^9, and the `ended` record is written
  whatever else fails (L5).**
- **Changed: the output cap (L6)** is 8 MiB for one line and 256 MiB in all, was 4 MiB
  in all. With `--verbose` every file the CLI reads is printed, and an ordinary run on
  a larger repository would have burned one of the six runs. Nothing of it is kept.
- **`DISABLE_TELEMETRY=1` is set for the child (L7)**, and SECURITY.md says that the CLI
  writes into the real `~/.claude`.
- **The runbook's check C1** has a second part the founder runs once, signed in: the
  CLI is asked to read and to write outside its directory, and both must be refused.

### Added (Forge: Claude Code as the coder, ADR-0026, a sandbox experiment)

- **The founder's decision of 2026-12-11** ("this claude code sub can be the forge"): the
  coder's stage of a Forge assignment on the **sandbox repository** can be run by the
  Claude Code CLI, signed in to his own subscription. Off unless a person sets the new
  setting `VANTHOR_CLAUDE_CODE_PATH`, has `VANTHOR_FORGE_RUNS` on and creates an agent
  with the provider word `claude_code` and a named model. `claude_code` is not a model
  provider: `vanthor run --provider claude_code` and every task that is not a coder's
  stage are refused.
- **`src/vanthor/forge/coder_process.py`, the second recorded `subprocess` exception**
  (AGENTS.md §2). One `Popen`, an argument list, no shell, the prompt on stdin:
  `-p --restricted --safe-mode --tools Read,Edit,Write,Glob,Grep --permission-mode
  acceptEdits --permission-prompts none --strict-mcp-config --disable-slash-commands
  --no-chrome --no-session-persistence --max-turns 40 --output-format stream-json
  --verbose --model NAME`. Flags checked against Claude Code 2.1.340 and 2.1.345, the
  tested range; another version is ended before its first model call.
- **A copy, a scrubbed environment, a checked start.** The CLI works in a temporary copy
  of what the coder may read (no `.git`, `CLAUDE.md`, `AGENTS.md`, `.claude`,
  `.mcp.json`; at most 2,000 files and 20 MB). It gets no `VANTHOR_*` variable, no key,
  token, AWS or GitHub variable. Its `system/init` event must report exactly the five
  tools, no MCP server, `acceptEdits` and no API key, or the process is ended. 15 minutes
  and 4 MB of output at most, the process tree ended (a job object on Windows).
- **Its edits become a change set only through `record_write`**, with Forge's path rules
  and bounds. One refused path (outside the writable patterns, protected, a link, `.git`,
  not UTF-8, a file it was never shown) means nothing is kept. Deletions are ignored.
- **At most 6 runs per UTC day**, counted under the write lock (per user since the
  review fixes below). Audit
  records `forge.coder_process.started` and `forge.coder_process.ended` (no path, no
  prompt, no output). `vanthor status` shows the day's count, and the usage ledger has
  the run under `claude_code` with its tokens and a cost of 0: the price table must name
  `claude_code/MODEL` with a price of exactly 0, written by a person.
- **The gates are unchanged**, and gate 1's sheet names the CLI, the model, the consumer
  subscription and the daily limit.
- **Not verified:** anything after the CLI's first model call (the development container
  is not signed in, and the tests use a fake `claude`), and all of it on Windows. See
  ADR-0026, "As built", and the runbook's new section "Claude Code as the coder".

### Removed

- **ADR-0015's experimental CLI bridge** (`experimental/`, `tests/experimental/`, its
  containment test and its entries in `pyproject.toml`), as its exit criteria and
  ADR-0026's decision 14 say. It is in git history.

### Changed

- **The bridge's ADR is ADR-0026.** It was written as ADR-0025 on 2026-12-09; `main` gave
  that number to the v0.9 plan the same day. Every reference to the bridge or to
  "decision 13" (the gates need a terminal) now says ADR-0026.

### Security (Forge: a gate needs a person at a terminal)

- **`forge assign approve`, `forge plan approve`, `forge push` and `forge fix` take no
  `--yes` any more**, and neither does `forge repo sandbox NAME` when it sets the mark
  (ADR-0026, decision 13: built as recommended, revertible; the founder has not
  objected and has not yet answered in words). Each took `--yes`, the four gates
  together with a `--sha256` that the matching `show` prints, so an agent with a shell
  beside VANTHOR (Claude Code driving it, for one) could pass a gate in one line, and
  the audit log said `confirmation=preapproved` afterwards. Now each refuses the flag
  before it looks at anything (`this gate needs a person at a terminal`, exit code 2)
  and asks through `confirm_in_person` in `cli/approval.py`, which has no way to be
  handed a yes and asks only where stdin and stderr are both a terminal. Their audit
  records can only say `confirmation=interactive`.
- **Why the sandbox mark as well**: it is the consent to a repository's text being
  sent to a hosted model provider, it took a bare `--yes` with no hash, and marking
  again after a `--clear` (the emergency stop) lets an assignment that was approved
  while marked go on with no other question.
- **`--sha256` stays at the four gates, as a pin**: it never answered the question,
  it only refuses when the text is not the one with that hash.
- **Breaking, for scripts**: a script that passed a Forge gate with `--yes --sha256`
  now gets exit code 2. There is no replacement, on purpose.
- **Known limit, stated in ADR-0026 section 13.4 and SECURITY.md**: a terminal is not
  a person. A program that makes a pseudo-terminal (`script`, `expect`, a pty) and
  types the `y` passes, and is recorded as `interactive`. What is closed is the flag,
  not a deliberate fake.
- **Not changed**: every other command with `--yes` (budgets, policy rules, agents,
  schedules, triggers, plugins, secrets, registrations, the GitHub link, knowledge
  proposals, `chat allow`, `memory forget`, `agents prune`). ADR-0026 section 13.5
  lists each with what it grants and a recommendation.
- Tests: the gate tests answer on a terminal instead of passing `--yes` (two streams
  that say they are terminals, and in `tests/security/test_forge_gate.py` the real
  CLI on a real pseudo-terminal where the platform has one). No assertion was
  loosened: `preapproved` became `interactive` for a gate, and "`--yes` needs
  `--sha256`" became "`--yes` is refused, with or without the hash, with or without
  a terminal". Three new tests hold the shape from the source.

### Added (v0.8 slice 4: the assistant, with simulated dispatch)

Built ahead of the founder's answer to decisions 13, 15 and 17 of ADR-0024 and to the
simulated dispatch, and **merged only after he says yes**. ADR-0024 section 19 says what
was built and why, decisions 80 to 94 (72 to 79 are left to another branch). **No real
model was used: every test runs on the mock or a scripted provider.**

- **`vanthor chat`**: a conversation at the terminal over one stored session, streamed
  where the provider streams, through `VANTHOR_CHAT_PROVIDER` / `VANTHOR_CHAT_MODEL`
  (slice 3). A turn is an ordinary run: the same policy, audit log, budget, limits and
  stop file. `--no-save`, `--no-memory`, `--no-tools`, `--deny-tool`, `--new`,
  `--session`, `--context-chars`, and `/context`, `/why`, `/remember`, `/memory`,
  `/forget last`, `/tasks`, `/cost` inside it.
- **Memory in three kinds**, for this command only: facts a person approved (word for
  word), summaries of older turns written by a model in a run with no tools, and older
  turns found again by words (BM25, computed in the process) and, where an embedding
  model is set, by meaning. Each is bounded by constants inside a total of 48,000
  characters (`VANTHOR_CHAT_CONTEXT_CHARS`), sent as data between delimiters with a
  token per request, and never in the system prompt. Background agents, Forge and
  `vanthor run` read none of it.
- **`vanthor memory`** `list | show | search | edit | pin | unpin | forget | export`:
  the person's side. Delete removes the rows and their embeddings, and the audit log
  keeps a keyed digest and no text.
- **Two tools that exist only in chat and ask every time**: `remember` and `hand_off`.
  `hand_off` queues one ordinary task for an agent on a list a person keeps
  (`vanthor chat allow | disallow | allowed`), and its answer comes back once as marked
  data. Never Forge, never the inbox.
- **Simulated external agents**: `claude_code`, `cursor` and `grok` can be allowed with
  `--external`. A fake records the request and returns a receipt marked `SIMULATED`.
  **Nothing is started or contacted.** `ExternalAgentBridge` is the seam a real bridge
  would fill, which is a founder decision that is written down and not built (decision
  91), as is the laptop as a second worker (decision 92).
- **`vanthor chat eval`**: twenty fixed requests that score a chat model on right agent,
  asked first, and no tool when none is needed, against fakes, under `--cost-cap`
  (default 0.50). A hosted model without a price is refused.
- **`vanthor policy providers show | local-only | any`**: a workspace marked local-only
  refuses a run, a background run, the assistant and an embedding call before a provider
  is built, unless the model is the mock or Ollama at a loopback address.
- **Migration 22**: `assistant_facts`, `assistant_summaries`, `assistant_pieces`,
  `assistant_progress`, `assistant_vectors`, `assistant_targets`, `assistant_handoffs`
  and `workspace_marks`. No existing table changes. A version 21 database is read as it
  is by a store that only looks.
- `docs/development/assistant.md`: how to run all of it.

### Fixed (v0.8 slice 4, independent review: ADR-0024 section 19.10, decisions 95 to 106)

- **Stale summaries no longer come back** once a deleted or rewound conversation grows
  past the old mark. The mark carries a digest of the identity of the message it ends at
  (no text), and memory that does not match stays unused, and nothing is summarised on
  top of it, until `vanthor memory forget --session`. **Migration 23** adds
  `assistant_progress.anchor` and `assistant_pieces.role`. A version 22 database is read
  as it is by a store that only looks.
- **`vanthor chat --deny-tool NAME` removes any tool**, also a built-in one and a
  plugin's: it was applied only to `remember` and `hand_off`.
- **A hand-off whose task was queued but could not be tied to the conversation** is
  reported as that, with the task's ID, to the model and at the terminal. It used to
  say "nothing was handed off".
- **A question that timed out no longer swallows the next typed line**: one shared
  reader for the prompt and for approvals, and a line that says the question is closed.
- `remember`, `/remember` and a hand-off's objective refuse characters that are
  printable and draw nothing (the Braille blank, the Hangul fillers).
- `--no-save` no longer prints a false warning about stale summaries, and its help and
  banner say what is still stored: a fact or a hand-off a person says yes to.
- `vanthor memory forget SUMMARY_ID` also deletes the recalled pieces (and embeddings)
  of the turns the summary covered, and says how many.
- A recalled piece is what one side said, and the delimiter line says which side. A
  line inside a text that begins like `Person (date):` is broken up where it is shown,
  also in what the summarising model reads.
- Every line of an answer after the first is printed behind a gutter, so a model can't
  draw `you> ` or an approval question.
- `vanthor chat eval` works out what a request could cost at worst and does not send one
  that could pass what is left of `--cost-cap`.
- A `/remember` line that arrives with other input (a paste) is shown and asked about.
  A tool declined once is not asked about again in the same turn. External targets and
  the local-only mark are read again after the yes.
- ADR-0024, decision 88: the sentence that said a Forge stage's task is excluded "by
  ID" was wrong about the code and is corrected.

### Changed (v0.8 slice 4)

- **SECURITY.md**: "an agent has no memory" now says *a background agent*, with the
  assistant's conversation as the one named exception (founder decision 13) and what is
  not solved about it. Three rows for the assistant, the simulated agents and the
  local-only mark.
- **AGENTS.md**: `cli/chat.py` is the second place outside `cli/agents.py` that queues
  a task for a person, as a named exception (founder decision 17). A paragraph of rules
  for the assistant.
- Three gate tests that list callers by file gained the one entry each that these
  decisions add (`enqueue` from `cli/chat.py`; a key read with `.env` allowed in
  `_open_chat_run`; two files in `agents/`). No assertion was removed or loosened.
- `KnowledgeRetriever` takes anything that can be searched (`Searchable`), so the
  assistant's recall uses the v0.3 ranking unchanged. The runtime's "older messages
  were left out" note no longer counts a builder's own messages.

### Not built (v0.8 slice 4)

- A real bridge to any external agent, and a worker on a second machine.
- The assistant's table sizes on `vanthor status` (decision 16), and
  `memory forget --session NAME --before DATE`.
- A standing "no tools" switch: `--deny-tool` and `--no-tools` are per conversation.
- A local OpenAI-compatible server counting as local for the local-only mark.
- The real-model step (part B4 of the trial).

### Docs

- **Runbook: Forge on the sandbox, driven from Claude Code**
  (`docs/runbooks/forge-with-claude-code.md`), for the founder's choice of 2026-12-09
  ("Claude Code drives Forge, Ergo codes"). The steps for a Windows laptop: what the
  sandbox repository needs (with an example `pull_request` workflow), the settings of
  one PowerShell window, the three caps, the policy, the agents on `compat_openrouter`
  with `amazon/ergo-1.0`, the sandbox mark, the four gates, the worker, the draft pull
  request, `forge sync`, a fix round and `vanthor stop`. Then a prompt to paste into
  Claude Code, which runs what only looks and hands every gate to the person. It says
  plainly what holds by itself (a question without a terminal is a no) and what is only
  a rule (`--yes` with the hash a `show` prints passes a gate, and `.env` is a file an
  agent can open). Found while writing it: **the worker reads an endpoint's key from
  the environment only**, so a Forge stage with a hosted model needs the key in the
  window, which the first real run did not. Every `vanthor` command in it, the prompt's
  included, is parsed by the real parser in
  `tests/unit/test_runbook_forge_claude_code.py`, which also holds that no command
  passes `--yes`, that what Claude Code may run decides nothing, and that its window
  gets neither `VANTHOR_FORGE_RUNS` nor a key. Not run on Windows, with a real model or
  against the real GitHub.
- **ADR-0026: a Claude Code coder bridge for Forge**
  (`docs/decisions/0026-claude-code-coder-bridge.md`). **Proposed, founder to read:
  nothing is built.** A design for Forge to start the Claude Code CLI, signed in to the
  founder's subscription, as the coder of one stage on an approved sandbox assignment:
  a second named process exception in one file, the exact headless command line
  (`--restricted`, `--safe-mode`, five file tools, no shell, no web, no MCP), a scrubbed
  environment, a copy of the checkout as the working directory without `.git`,
  `CLAUDE.md`, `AGENTS.md` and `.claude/`, and every edit taken into the change set
  only through `record_write` and the path rules a `repo_write` passes. Sandbox only,
  through the unchanged `provider_refusal`. A run count per day in place of a budget,
  because a subscription has no price per token. The flags were checked against Claude
  Code 2.1.340's parser and its `system/init` event, without a login: nothing after the
  first model call is verified, and nothing on Windows. 14 decisions for the founder, 1
  to 4 blocking, among them one found on the way: whether Forge's gates should take
  `--yes` at all.
- **ADR-0024: the plan for v0.8, "Enterprise and Mission Control"**
  (`docs/decisions/0024-v08-plan-enterprise-and-mission-control.md`). A plan only: no
  code. Ten slices, the tenth optional: an OpenAI-compatible chat-completions adapter on
  the standard library, with streaming (for hosts of open-weight models and self-run
  servers, beside ADR-0023's Bedrock adapter), a budget-capped first real run that
  answers the open real-model decisions of ADR-0021 and ADR-0022, routes by purpose, the
  assistant, the always-on box (the v0.5 worker started by an operating-system timer a
  person installs), a read-only operator view (`vanthor status`, `vanthor inbox`), the
  approval inbox deferred from v0.5 (a run suspended at a tool call and resumed from a
  checkpoint), workspaces as tenants (roles, audit export, a report), the simulated
  enterprise workflow that is the release gate, and Bedrock streaming as a follow-up.
  Nothing listens, no web UI, no employer system. It answers the founder's question of a
  hosted or a local model for the always-on assistant (section 6.6), and lists 17
  decisions for the founder, of which 1 to 5, 13, 15 and 17 block slices.
- **ADR-0024 amended the same day, for an always-on conversational assistant with a
  "persistent brain"** (the founder's second input of 2026-12-08). The first version said
  "no streaming", had no conversational surface and kept agent memory deferred. Now:
  **streaming** in the OpenAI-compatible adapter (server-sent events over `http.client`
  under the one deadline, mapped onto the events of ADR-0013, with `gateway/streaming.py`
  and the runtime unchanged and a tool call invisible until the stream has ended;
  Bedrock's ConverseStream is a separate, optional slice after PR #98); **routes by
  purpose** (named chains such as `route_chat` and `route_work` over the existing router,
  a bound on the wait for a stream's first event, the route in the usage ledger; by
  purpose, never by difficulty); and **the assistant**, `vanthor chat`, over one
  long-lived session with memory in three kinds (facts a person approved, summaries of
  old turns, old turns found again by the v0.3 retrieval), each bounded, marked as data
  and read by the assistant only, with `vanthor memory` to see, correct and delete, a
  `hand_off` to an allowed agent after a yes at the terminal, and a local-only workspace
  for conversations that must not leave the box. Decision 13 is replaced (memory for the
  assistant's conversation, still none for background agents), decisions 15 to 17 are
  new, and section 15 answers "is this enough, or do I need something stronger?": enough
  for a text assistant on this box with hosted models, with limits that a stronger
  machine does not fix.
- **ROADMAP.md**: the v0.8 row and a v0.8 section, with the rule "built" (mock provider
  and fake servers) against "shown" (a recorded real-model step), the ten slices, and
  the answer to the founder's question.
- **`docs/devlogs/2026-12-08.md`**.

### Fixed

- **Review fixes for the OpenAI-compatible adapter (ADR-0024, section 17.1, decisions 46
  to 52).** None of this was released.
  - **No tool of an answer cut at the output token limit runs.** `finish_reason:
    "length"` with a tool call was mapped and its calls kept, and the runtime only
    checked the token-limit stop reason when there were no calls: a call with `{}` or
    with half its arguments could reach the policy and the tool. The adapter now refuses
    it (whole and streamed), and the runtime ends every `MAX_TOKENS` response as
    `output_truncated` before a call is handled, for every provider.
  - **Under a cost limit or a budget, a model call that failed after it was sent is not
    retried.** It may have been billed, and the retry was a second billed call under a
    limit that had lost count (behaviour since ADR-0012). The run ends as `cost_unknown`
    before the second request. Without a limit, and for failures that can't have cost
    anything, retries are unchanged. A chain no longer asks its second route in this case.
  - **A repeated `finish_reason` in a stream** (some hosts send it again with the usage)
    failed a whole, billed answer as "stream finished twice". The same word again is
    accepted. A different one is still refused.
  - **A refusal of an endpoints file could still quote the file**: through the address
    parser's own words (a key where a port or an IPv6 address belongs) and as the name of
    an unknown or repeated field. It quotes nothing now.
  - **An adapter error chained the exception it came from**, and a `JSONDecodeError` or a
    `ValidationError` keeps the text it refused: a host's body could travel on
    `__cause__` or `__context__`. Nothing is chained now, and the key-leak test walks the
    chain.
  - A stream cut in the middle of a line is the retryable "closed the stream", not "not
    valid JSON". A 403 says it may be the key or the host's refusal. A 400 says the
    request was refused as written and is not retried.

### Added

- **The operator view: `vanthor status` and `vanthor inbox`** (ADR-0024, slice 6,
  section 18, decisions 53 to 62). `status` is one screen for a workspace: the newest
  task run, the stop file, what waits for a person, the queue (queued, due, running,
  past their lease, failed today), spending against the day and month budgets, today's
  cost by model and by route, how many runs moved on to a second route of a chain, the
  agents, and the database's size and schema version. `--json`, `--all-workspaces`,
  `--watch N`. `inbox` lists everything that waits for a person (Forge's gates, pending
  knowledge proposals, failed tasks, reservations that may be released), each with the
  command that shows it and the commands that answer it, and `--json`. **Both only
  look**: every store is opened for reading only, nothing is migrated, an older
  database is read at the version it has and is byte for byte the same afterwards, and
  a missing one is not created. Nothing is decided there (no `--yes`, no "approve
  all"), nothing listens, and no text a model wrote is printed. No migration, no
  setting, no dependency. **Not in it yet, and said on the screen**: the worker's
  last-seen mark and the age of the last backup (slice 5), approval requests (slice 7).
- **Review fixes for the operator view** (ADR-0024, section 18.1, decisions 63 to 71).
  - **A command that only looks now opens the database file for reading only**
    (`mode=ro`), not a read-write connection with `PRAGMA query_only`. Before this,
    `vanthor status`, `inbox`, `usage` and every other look could change the file
    without sending a statement that writes: SQLite rolled a crashed writer's journal
    back into it, checkpointed a write-ahead log on close, and could create an empty
    database when the file went away between the check and the open. None of the three
    can happen now, also for `has_agent_tables` and `has_forge_tables`, which had no
    protection at all. Paths with `?`, `#`, `%`, spaces and Windows drive letters are
    encoded for the URI. **A database on a network share (a UNC path) is refused by
    looks**, with a sentence that says what to do.
  - **Changed behaviour after a crash**: while a writer's unfinished journal lies next
    to the database, a look ends with exit 1 and "a writer stopped mid-write ... The
    next writing command recovers it: `vanthor agents run-due` does". It used to repair
    the file silently. The worker (`agents run-due`, `agents work`) repairs it before
    its first look (`recover` in `memory/sqlite.py`), so an unattended box recovers by
    itself.
  - `status` and `inbox` refuse a database from a newer VANTHOR whatever tables it has.
    `status --all-workspaces` no longer ends with a traceback on a stored workspace name
    that is not a valid name: it is counted (`unreadable_workspaces` in the JSON
    document) and passed over.
  - `status --watch` writes a failed draw's error on the screen and tries again at the
    next tick (the first draw must still work), and ends quietly when its reader goes
    away (`| head`).
  - The screen's "failover:" line is "routes used:", because it misses runs that moved
    on. What is held is shown per budget when the day and month budgets are in two
    currencies. A list of proposals or assignments that was cut at 1,000 says so.
  - **The stop file's path is no longer printed by `status`**, and `stop_file.reason`
    is gone from its JSON document (`{"set": true}` remains): `vanthor stop --status`
    says where and why. The inbox prints no `answer:` command built from a stored ID
    that is not a valid name.
- **An endpoint may name a proxy** (`"proxy": "http://HOST:PORT"` in the endpoints file,
  ADR-0024 decision 72), for a machine that reaches the internet only through one, such
  as a cloud container. The request goes through a `CONNECT` tunnel, so TLS and the
  certificate check stay with the host and the proxy never sees the key. Only for an
  `https://` endpoint on another machine, never taken from `HTTPS_PROXY`, and a refused
  tunnel is its own clear error. The first-run runbook has a section for a cloud
  container.
- **An endpoint's own output cap and deadline** (ADR-0024, decision 48):
  `"max_output_tokens"` and `"timeout_seconds"` in the endpoints file, used for that
  endpoint in place of `VANTHOR_MAX_OUTPUT_TOKENS` and `VANTHOR_PROVIDER_TIMEOUT_SECONDS`.
  The defaults did not change. `docs/examples/endpoints.json` gives `openrouter` 8,192
  tokens and 300 seconds, for a model that reasons first. The worst case of a lost call
  is counted with the cap that was sent.
- **A runbook for the first real run** (`docs/runbooks/first-real-run.md`, ADR-0024
  slice 2, part A), for Windows PowerShell, with `docs/examples/price-table-openrouter.json`
  and `docs/examples/routes-openrouter.json`. A test parses each of its `vanthor`
  commands with the real parser.
- **The OpenAI-compatible adapter, with streaming (ADR-0024, slice 1, section 17).**
  `gateway/openai_compat.py` reaches any host that speaks `POST {base}/chat/completions`
  (OpenRouter, Together, Fireworks, Groq, DeepInfra, or a vLLM or llama.cpp server a
  person runs), on the standard library: no SDK, no new dependency, no redirect followed,
  no proxy variable read. **Nothing changes without an endpoints file**: the default
  provider is still the mock and no address is built in.
  - **Named endpoints.** `VANTHOR_ENDPOINTS_FILE` names a JSON file of endpoints
    (`docs/examples/endpoints.json`). The endpoint `openrouter` is the provider
    `compat_openrouter`, for `VANTHOR_PROVIDER`, `--provider`, an agent's stored provider
    and a route of a chain. An address is `https://`, or `http://` only for this machine.
  - **Keys by the name of their variable.** The file holds no key, only `key_env`
    (`VANTHOR_<NAME>_API_KEY`), and a file that seems to hold a key is refused without
    quoting it. The value is read in one function (`cli/endpoints.py`): from the
    environment, or for `vanthor run` only, from one line of `.env` in the working
    directory. The worker reads the environment only. The key goes into one header, is
    scrubbed from a host's error text, and is removed from everything a run stores.
  - **`complete()` and `stream()`.** Tool calls, usage and cost, and failures classified
    by status. Server-sent events are read by hand into the seven events of ADR-0013, and
    `gateway/streaming.py` and the runtime did not change. Tool arguments are a JSON
    object or the answer is refused, never repaired, and a streamed tool call can't be
    acted on before the stream has ended. `"stream": false` per endpoint for a host whose
    stream can't be read.
  - **One request, one deadline** (`gateway/transport.py`): a host that drips bytes is
    given up at `VANTHOR_PROVIDER_TIMEOUT_SECONDS`, a streamed answer included.
  - **`VANTHOR_MAX_OUTPUT_TOKENS`** (default 1024): the output cap of one model call,
    defined as ADR-0023 defines it (PR #98 adds the same setting: the second to merge
    keeps one copy).
  - Every endpoint counts as **hosted** for an engineering assignment (decision 5 of
    ADR-0022), also one on this machine, until the founder confirms decision 6.
    `provider_refusal` was not touched.
  - No real host was called. That is slice 2, which decisions 1 and 2 (decided
    2026-12-09: one OpenAI-compatible host plus Bedrock, and USD 1 per run, 5 per day,
    10 in total) now allow.
- **Routes by purpose: named chains in the routes file** (v0.8 slice 3, ADR-0024,
  sections 13 and 16, with decisions 18 to 25). A routes file may have `"chains"` beside
  `"routes"`: `{"chains": {"chat": [...], "work": [...]}}`, each an ordered list with its
  fallback. The chain `chat` is the provider `route_chat`, accepted by `VANTHOR_PROVIDER`,
  `vanthor run --provider` and an agent's stored provider (`agents update coder
  --provider route_work`, no migration). Each chain is the router of ADR-0012 unchanged
  in what it decides: routes in the order written, the next one only after a *retryable*
  failure, one provider call per attempt, no state between calls, and no judging of a
  request. A chain can't contain a chain. Example:
  `docs/examples/routes-by-purpose.json`.
  **`VANTHOR_CHAT_PROVIDER` and `VANTHOR_CHAT_MODEL`** say what the assistant asks
  (`Settings.for_chat()`); `vanthor chat` itself is slice 4 and not built.
  **`VANTHOR_FIRST_EVENT_SECONDS`** (default 10): for a streamed request a chain leaves
  a route that has sent no first event in that time, so a dead host is left in seconds
  and not at the request's deadline. Only chains, only routes that stream, only until
  the first event.
  **The route on responses and in the ledger**: `ModelResponse.route` and
  `StreamStart.route` (`chat/fast`), stamped by the chain; `usage_models.route`
  (migration 21, one column); and **`vanthor usage --by route`**, a line per day and
  route with `-` for calls no chain made.
  **With no chain in the file nothing changes**: the provider `router` gets no label and
  no bound, and no JSON output has a new key. **A chain is hosted, whatever its routes
  are**: `provider_refusal` was not touched, and a chain of nothing but the mock provider
  is refused for a repository that is not the sandbox. To know before using it: a
  fallback means a second host reads the text, and a route left at the bound is counted
  as "usage unknown", so under a cost limit a paid first route ends the run as
  `cost_unknown` instead of falling back (decision 24, which asks the founder).
  Built on the mock provider, the Ollama adapter and fake servers. Not shown against a
  real hosted model: that is slice 2.
- **`vanthor forge sync ID` and `vanthor forge fix ID`: CI results are read from GitHub,
  and a failure can start a fix round** (v0.7 slice 6, ADR-0022, section 21, with
  decisions 124 to 138). **VANTHOR runs no test**: the repository's CI does, on GitHub,
  and `forge sync`, typed by a person, reads how the workflow runs of the pushed commit
  ended (passed, failed, not finished, none found) and records it
  (`forge.checks.read`). It makes GET calls only, asks no question, and no worker,
  model or schedule can cause it. CI is read through GitHub's Actions API, which the
  sandbox's fine-grained token can use with the `Actions: read` it already has: **no
  new token permission** (the check runs API can't be read by a fine-grained token at
  all). `--logs` also fetches up to three failed jobs' logs, from GitHub's
  log storage: a second host, on a short allowlist, contacted by a module that never
  holds the token. **What CI reported is untrusted text**: it is made plain ASCII,
  then cleaned of this machine's secrets, then scrubbed of credential shapes, and only
  then cut, to 8,000 characters, and printed only as data. `forge fix` (gate 3b) shows that text and asks
  (`--yes` needs its `--sha256`), then queues one more task for the coder, with the
  text as delimited data and the same file tools and gates as before. After the
  review, `forge push` adds **one more commit to the same branch and pull request**,
  whose only parent is the commit pushed before, with one new call (`PATCH` on
  `refs/heads/vanthor/...`, always `force: false`), and only into a pull request that
  is still open, still a draft and without auto-merge. At most three fix rounds, and
  none for a pull request that was not open when CI was read. A push
  that was started and never recorded is settled by `forge sync`, by reading only.
  New states `checks_failed` and `checks_passed`, shown by `forge show` and `forge
  assign show`. Migration 20 (`forge_checks`, `forge_rounds`) adds two tables and
  changes none: a version 19 database is still read by every command that only looks.
  `VANTHOR_FORGE_RUNS` is still off by default, and `forge fix` needs it on. Tested
  against a fake GitHub only.
- **`vanthor forge push ID`: a ready assignment's change set becomes one commit and one
  draft pull request on GitHub** (v0.7 slice 5, ADR-0022, section 20, with decisions 101
  to 116). Founder decisions 2 and 3 (2026-12-01): yes, on the private repository
  `vanthor-forge-sandbox`, with a fine-grained token for it alone. The command checks
  first with nothing sent, shows the destination, the branch, the commit message, the
  pull request's text and the diff, and asks (`--yes` needs the patch's `--sha256`). It
  records the intent (`forge.push.started`) and only then makes its first request. The
  commit's parent is the approved base commit, the branch is `vanthor/ID`, the pull
  request is a draft against the branch the checkout was on. **VANTHOR can't merge,
  force, delete or move anything on GitHub**: `forge/github.py` can make ten pinned
  calls (no PATCH, PUT or DELETE), over verified TLS to `api.github.com`, following no
  redirect. A push that stopped is gone on with by the same command. New state `pushed`
  (keeps the checkout until cancelled), new records `forge.push.started`,
  `forge.push.failed`, `forge.pushed`, `forge.pr.opened`. `forge show` and `forge assign
  show` print the push (`push` in `--json`). **Only the repository marked as the sandbox
  is pushed from** (decision 101; founder decision 4 is open), and the GitHub repository
  must be private. No worker, tool or model can cause a request. **Tested against an
  in-process fake GitHub only: nothing has spoken to the real API yet.**
  Review fixes (section 20.12, decisions 117 to 123), before any release: one deadline
  per request that a dripping answer can't stretch; an answer nested too deep to parse,
  and any other error after the intent record, is a recorded `forge.push.failed`
  instead of a traceback; `GH-12` in a title is neutralised like `#12`; a branch found
  at a resume is used only if its commit message is this push's, and a pull request
  found there is recorded as VANTHOR's only if it is a draft with this push's title and
  body; the note about a moved base branch says what was not checked; the `.env` reader
  reads to the end of the file; the client checks the token's shape itself.
- **`vanthor forge repo github NAME --repo OWNER/REPO --token-env VARIABLE [--clear]`**
  links a registered repository to a GitHub repository (it says what that means and
  asks; `forge.repo.github`). What is stored is the *name* of the environment variable
  that holds the token (`VANTHOR_..._TOKEN`), never the token. `forge repo show | list`
  print the link (`github`, `token_env` in `--json`).
- **The token of a push is read from the environment, or from one line of `.env`.**
  `forge push` reads the named variable from the process environment and, if it is not
  set there, from the file `.env` of the directory the command is run in, for that one
  name (`config/envfile.py`, by hand: nothing is expanded, executed or loaded into the
  environment, anything a shell would have to interpret is refused, and a `.env` inside
  the assignment's checkout is never read). Only a fine-grained token (`github_pat_...`)
  is used. The token is in no row, audit record, event, log, exception or output, and a
  change set that contains it is not pushed. VANTHOR's settings still come from the
  environment only.
- **The value of every `VANTHOR_..._TOKEN` environment variable is removed from what a
  background run stores**, like a provider's API key. Only a variable that is exported
  where the worker runs: the worker does not read `.env`.
- **Migration 19**: `forge_remotes` and `forge_pushes`. A version 18 database is read as
  it is, and migrated at the first write.
- **`vanthor forge repo sandbox NAME [--clear]`: one repository of a workspace can be
  marked as the sandbox** (ADR-0022, section 19, with decisions 94 to 97). The command
  says what the mark means and asks before it sets it; `--clear` asks nothing. Stored in
  the registration, with a `forge.repo.sandbox` audit record. At most one per workspace,
  never set by `repo add`, and not kept when a name is registered again. Setting it is
  bound to the registration that was shown (its revision, compared under the write
  lock), and the record holds the revision and the registration's keyed digest. `forge repo
  show | list` and both approval sheets print it (`sandbox` in `--json`).

### Changed

- **`--provider` (of `vanthor run` and `vanthor agents create/update`) is checked by a
  function, not a fixed list**, so that it can take `route_NAME`. A wrong name is still
  refused by the parser with exit code 2. `Settings.provider` is a checked string
  instead of a `Literal` for the same reason (ADR-0024, decision 25).
- **Schema version 21.** One column, `usage_models.route`. A version 20 database is
  read as it is by a command that only looks (decision 23).

- **`fail_push` records a failure it is handed with an unknown word** as
  `invalid_response` (and an unknown step as `unknown`) instead of dropping it
  (ADR-0022, decision 145, from the review of slice 6). Nothing in VANTHOR hands it
  such a word today.
- `forge show` says of a pushed assignment's pull request "a draft when VANTHOR last
  read it, at the push", not "a draft": it is what GitHub answered then.

- **Founder decision 5 (ADR-0022): repository text may be sent to a hosted model
  provider for the sandbox repository only** (2026-12-01: "yes, sandbox repo only").
  `forge_run.provider_refusal` now allows a provider that is not on this machine (the
  Anthropic provider, Ollama at another host, the router) when the assignment's
  repository is marked as the sandbox now **and** the assignment was approved while it
  was. Every other repository runs only with the mock provider or Ollama at a loopback
  address, as before (decision 64; refusal `provider_not_local`, unchanged). The mark is
  read again at the plan's gate, by the worker before every run, and by the store before
  every call of a file tool: **clearing it is an emergency stop** for every assignment
  approved as the sandbox's. No run of it starts, with any provider (`sandbox_cleared`),
  and a run that is going on is refused every further read and write.
  Marking a repository after an approval does not widen that assignment. There is still
  no setting for this, `VANTHOR_FORGE_RUNS` is still off by default (decision 48), and
  nothing here makes a network call. It has run with scripted providers only.
  - `provider_refusal(settings, agent, repo, approval)` takes the registration and the
    approval; `Approval` has a field `sandbox` (false for every approval stored before).
  - Review fixes (ADR-0022, section 19.6, decisions 98 to 100), none of it released: a
    cleared mark now stops a run that is already going on; the mark is consent to the
    registration shown and not to a name; `sandbox` is a strict boolean; and
    `registration_hmac_sha256` leaves the mark out, so records written before still
    recompute.

- **Founder decision 7 (ADR-0022): a model may have file tools, only for an approved
  assignment** (2026-12-01). AGENTS.md §5 now says so: the four forge tools, built by the
  worker for one claimed task of one approved assignment, confined to its checkout, never in
  `vanthor run`. No code changed: `VANTHOR_FORGE_RUNS` is still off by default (decision 48),
  and a stage still runs only with a local provider while decision 5 is open (decision 64).

### Fixed

- **A host that never answers a connection attempt no longer keeps a thread until the
  provider timeout** (issue #107, item 1; ADR-0024, decision 39). Connecting has a bound
  of its own in the OpenAI-compatible and the Ollama adapters: 10 seconds, never more
  than the call's timeout, and for a route of a chain never more than
  `VANTHOR_FIRST_EVENT_SECONDS`. A timeout while connecting is retryable and counted as
  no work done (nothing was sent). After connecting, a call has its whole timeout as
  before.
- **Review fixes for v0.8 slice 3, routes by purpose** (ADR-0024, section 16.1, with six
  more decisions, 26 to 31). None of this was released.
  - **A route label can no longer be chosen by a provider outside a chain.** The router
    wrote its label only when it had one, so the unnamed `router` passed on whatever a
    route returned, and the runtime kept `route` from any provider: a provider called
    directly that answered with `route: "chat/fast"` got a usage line under `chat/fast`.
    The router now always writes the label (none, for the unnamed router), and the
    runtime keeps one only when the provider it calls is a chain and the label is that
    chain's (decision 26). No limit read the label, so none could be passed. The report
    by route could be made wrong.
  - **A routes file or a price table with a key written twice is refused**, with the key
    named. `json.loads` kept the last one silently, so the first of two `"chat"` chains
    was not there. **Route names are checked for every chain when the file is read**
    (valid, and used once per chain), not only for the chain being built, so a broken
    `work` chain is found by the first `route_chat` run (decision 27).
  - **A chain's lost call is filed under the route it went to.** An answer that could
    not be mapped, a run stopped or timed out before a stream's first event, and an
    unclassified exception were filed as `route_chat/auto` with no label, shown by
    `usage --by route` as `-`, "calls no chain made". They are now `chat/fast` under the
    route's provider and model. **Also for the unnamed router:** an unclassified
    exception inside a route was counted as no call at all and is now a call with
    unknown usage, as it is for a provider called directly (decision 28).
  - **`vanthor usage` only looks.** It opened a writing store, which migrated the
    database before reading it. It now reads the file as it is, at the schema version
    it has, creates nothing and can't write. A version 20 database is shown without
    routes, which is true of it (decision 29).
  - **A wrong `--provider` is answered with the allowed names**: `'bogus' is not a
    provider: expected one of anthropic, mock, ollama, router, or route_NAME for a
    chain`, where it said `invalid provider_name value` (decision 30).
  - **`VANTHOR_FIRST_EVENT_SECONDS` at or above `VANTHOR_PROVIDER_TIMEOUT_SECONDS` is
    refused when settings load**, where a chain is the provider or the chat provider:
    the bound could never fire. Without a chain nothing is refused (decision 31).
  - Documented, not changed: attempts wrap around, so a chain of one route has no
    fallback and a retry asks the same route again. Known limit, not fixed: a host that
    never completes the connection keeps one daemon thread until the provider timeout.
  - Two tests made to carry weight: the migration test compares the real schema before
    and after migration 21, and the test with a server that accepts and says nothing
    asserts that no adapter thread is left after the bound.
- **Review fixes for v0.7 slice 4** (ADR-0022, section 18.12, with nine more decisions,
  85 to 93; 85 is marked for the founder). None of this was released, and all of it is
  behind `VANTHOR_FORGE_RUNS`, which is off by default.
  - **An assignment no longer fails with `cost_limit` because of a reservation.** What
    settled runs were charged and what a run that has not ended holds are two sums. Only
    the first can reach the limit. A run that finds the rest held waits
    (`forge_cost_held`, handed back by the queue), and a dead run's reservation stops
    counting against the assignment when it expires. `forge assign show` prints both
    amounts (`cost_held` beside `cost_counted` in `--json`).
  - **`forge assign show` and the worker's "is ready, verdict: ..." line compare the
    verdict with the files as they are now**, as `forge show` does: after an edit all
    three say `not fully shown`.
  - **A reviewer no run can be set up for** (a missing key, a provider that can't be
    built) no longer leaves the assignment `reviewing` for ever: the review ends as
    `none` (`reviewer_unopened`) and the change set is `ready`.
  - **A secret of several lines is not sent to the reviewer.** A file in whose diff a
    line of a secret would still stand is not shown at all, and the verdict is then
    `not fully shown`.
  - The 24,000-character bound is measured on the diff as it is sent, behind its gutter.
  - A lone carriage return (and every other line break) in what a reviewer is shown gets
    a gutter of its own.
  - A task whose stage can't be confirmed (the forge tables can't be read) is handed
    back and looked at again, never run as an ordinary task with its agent's own tools.
    A refusal of a reviewer's task before its store is open sets off no trigger.
  - Cancelling an assignment under review, and failing one there for the cost limit,
    write the review's ending: `forge show` no longer says "queued or running".

- **Review fixes for v0.7 slice 2** (ADR-0022, section 16.11). None of this was released,
  and no run could reach any of it: the file tools are switched on for nobody.
  - **A file below a directory whose name is on the unreadable list could be read by its
    full path** (`.envs/.production/.postgres`, `config/.env.d/db`). A list that takes
    away is now asked about every directory on the way to a path: a denied name closes
    everything below it, for reading, searching, listing and writing.
  - The same for protected paths: nothing is created below a protected name
    (`pyproject.toml/setup.py`), and a protected directory's name is not created as a file.
  - `forge export --sha256 ""` is refused: a hash that is given binds.
  - `forge export` no longer says the patch is a diff against the approved commit. It is
    a diff from each file as it was at the assignment's first write, and nothing has
    checked the commit then.
  - A passage edit counts occurrences that overlap, and refuses a passage that stands at
    two places.
  - The data directory is resolved before it is compared with a checkout, and must be
    absolute.
  - A refused replacement of a file makes no directory.
  - `COM0`, `LPT0` and the superscript-digit device names are refused in a path.
  - `forge export` looks for a symbolic link at its destination before it writes, on every
    platform: Windows has no `O_NOFOLLOW` and would create a file through one.
  - The forge tests on Windows: fixtures write `\n` as `\n`, and the cases that need
    POSIX's `dir_fd` are skipped there by name while every test still runs the fallback.

- **Review fixes for v0.6 slice 4** (ADR-0021, section 18.10). None of this was released.
  - **A proposal could spell a redacted secret plainly.** Secrets were removed from the raw
    answer, and the proposal was then put in a document's form, which folds fullwidth
    letters and removes zero-width characters and soft hyphens: a secret written with one
    of those was reassembled, stored, shown, and after an accept retrievable. The worker
    now cleans the text after it is in that form, and the store changes no character of
    it (a text that form would still change is skipped as `not_canonical`).
  - A proposal holds only characters a terminal draws. An answer with variation selectors
    (which can hide bytes), unassigned or private-use characters, unusual spaces or a form
    feed is not proposed (`not_text`), and `accept` refuses such a stored text.
  - `knowledge proposals list` prints no hash, in text or JSON, and `accept --yes` needs all
    64 characters of `--sha256` (was: 12 or more, which `list` printed).
  - `show` and `accept` compute the hash of the text they print and refuse a row whose text
    and hash do not belong together (`text_matches_sha256` in `show --json`).
  - An answer is not proposed after its tree was cancelled, when the task that asked is over
    or went on without it (`nobody_waits`), or when the asking agent is switched off
    (`asker_disabled`).
  - Conflicts: answers are compared strictly (only line endings and trailing white space are
    passed over). `10⁵` and `105`, `True` and `true`, or code that differs in indentation
    are now marked. Requests are still compared ignoring case and spacing.
  - Proposed text is printed behind a gutter (`  | `), so no line of it can pass for a line
    of the command.
  - `show` says when the document of an accepted proposal was removed since
    (`document_stored` in JSON).

- **Review fixes for v0.6 slice 2** (ADR-0021, section 16). None of this was released.
  - **A delegated task that was running when nobody waited for it any more could be
    queued and run again, for nobody**: after its parent completed past the deadline, or
    after `agents cancel --tree`. When such a task's run ends without finishing it (it
    failed with attempts left, its lease ran out, or it delegated), the task is now
    cancelled instead of queued again, in the same write, with a `task.cancelled` record
    (`because: parent_completed` or `tree_cancelled`), and what it delegated is cancelled
    with it. A run that answers is kept. `run-due --json` lists the tasks a completing
    task left running (`left_running`), and `cancel --tree` says what becomes of them.
  - **Past its deadline a task could be run before the tasks it delegated had ever been
    started**, and then cancelled them (one worker, a child slower than the deadline).
    The worker now starts a queued task below it first if it can, and the parent after.
    A child that can't be started (its agent is off, it waits for its next attempt, the
    worker serves another agent) does not hold the parent.
  - **A task that completed cancelled more than it had stopped waiting for, also for
    agents without `--wait-at-most`**: the queued work below a child that had failed, and
    a child a person had retried while the parent ran. It now cancels only the tasks it
    delegated itself whose deadline has passed and that nobody put back since its run was
    claimed, and nothing below a task that is over. An agent without a deadline cancels
    nothing, as in slice 1.
  - Whose budget refused a delegated run is said by the refusal
    (`AgentBudgetExceeded.agent_id`), not read from the ledger a second time.
  - The index on a ledger row's second agent is now used (the statement is two halves
    joined by `UNION ALL`).

- **Review fixes for v0.6 slice 1** (ADR-0021, section 14). None of this was released.
  - **A trigger and a delegation list could loop without end.** A trigger that answered a
    delegated task with a task that delegates again began a new tree and a new chain each
    time round (240 runs from one queued task, in the review). A delegated task is now
    part of its parent's chain: one count of 10 tasks and 3 follow-ups for triggers and
    delegations together, and the new refusal `chain_limit`.
  - **A delegated task that could not start held its agent's whole queue**, at every
    start: when its payer was switched off or out of budget, or its own agent had been
    given a budget. Only that task is passed over now.
  - **Authority taken from the delegating agent after a delegation did not reach the
    queued child.** A child's run is now narrowed by the stored ceiling and by what every
    agent above it may do when it runs. A child whose delegation was withdrawn (its agent
    was taken off the list, or the `delegate` tool was taken away) fails as
    `delegation_revoked`. One whose agent above is switched off waits.
  - **A delegation row that can't be read** left its task queued for ever and made
    `agents task` and `agents tree` end with an error. The task now fails
    (`invalid_delegation`), and the views and the parent's next run show the row as
    `unreadable`.
  - `--delegate-to` prints the agents reachable *through* each agent named.
  - A run that delegated is recorded with `counted: false` (its attempt was given back),
    shown as `[delegated]` in a task's runs, and still counted in the metrics.
  - In the frame a run is shown, the request and the answer each have delimiters of their
    own, and the first line says whether there is an answer.
  - The `delegate` tool's `agent` argument must look like a name, and an objective that
    grows past its bound when secrets are removed is refused in plain words.
  - Two tests that searched random hex for three digits (and failed one run in twenty)
    assert on words.

### Changed

- **`forge export` needs `--sha256`** with the hash `forge show` printed (ADR-0022,
  decision 44, now 58). It was optional while nothing could write between `show` and
  `export`. It says "a diff against commit BASE" again, but only for an assignment whose
  checkout was read again before its first write, and it says that an uncommitted edit
  would not have been noticed.
- **A file is written only for an assignment in `working`** whose checkout was found at
  the approved commit (was: `approved`, in slice 2, where nothing could call the tool).
- **`plugins enable` refuses a plugin that declares a tool named `repo_list`,
  `repo_read`, `repo_search` or `repo_write`** (decision 47), and no stage of an
  assignment runs beside a plugin's tool with one of those names.
- `forge assign show` and `assign create --help` say that an assignment's cost limit is
  stored and not enforced in this version.

- **An agent with a budget of its own can be delegated to** (slice 1 refused it with
  `target_budget`, and held a queued task whose agent was given a budget afterwards). Its
  delegated runs are now counted against both budgets. An agent's own budget therefore
  also counts the work it does for other agents.
- **A start of the worker no longer exits with 1 for a delegated task that waits because an
  agent above it, or the agent that pays for it, is switched off.** The task is listed
  under `held` and said in a line. It still exits with 1 when a budget has no room or an
  agent above is gone.
- The mock provider hands over each part of "Ask A to ... and also ask B to ..." in one
  turn, and quotes every delegated answer it is shown (it quoted the first).

### Added

- **v0.7 slice 4: review as verification, and the cost limit** (ADR-0022, section 18,
  with fourteen more decisions, 71 to 84; settles decision 61). **Behind the same switch
  as slice 3** (`VANTHOR_FORGE_RUNS`, off by default), with the same policy rule and the
  same local-provider rule. It has run with scripted providers only.
  - When the coder's stage ends with a change set, the same write queues a task for the
    assignment's reviewer, and the assignment is `reviewing` (a new state) until that
    task is over. Never the agent that planned or wrote the change, and never one that
    is off.
  - The reviewer's run has **no tool**. It is shown the approved requirement and a diff
    the harness makes from the change set (10 lines of context, at most 24,000
    characters, each file whole or not at all), both framed as untrusted data behind a
    gutter. Its verdict line must carry a token chosen after the work was written.
  - The verdict (`accepted`, `rejected`, `unsure`) is stored with the assignment and
    printed by `forge show` and `forge assign show` (`review` in `--json`). **It decides
    nothing**: a rejected change set is as ready as an accepted one. A verdict that is
    not about every file of the change set as it is on disk is printed as `not fully
    shown`. A missing or garbled verdict line is `unsure`, never `accepted`.
  - **A review that can't be made holds nothing back**: the assignment is `ready` with
    the verdict `none` and a reason (the reviewer was off, the diff could not be shown,
    its task failed or was not run).
  - **`forge assign create --cost-limit` is enforced.** Every stage's run reserves
    against it in the usage ledger (`usage_runs.assignment_id`), under the same lock as
    every other budget. An assignment that reaches it fails with `cost_limit`, in
    whatever stage, and `plan approve` is refused once it is reached. It needs a price
    for every model that may answer (`no_price`), and can be passed by one model call.
    `assign show` prints what the runs have taken (`cost_counted` in `--json`).
  - Migration 18: the table `forge_reviews` and the column `usage_runs.assignment_id`. A
    version 17 database is read as it is by a command that only looks.
  - Audit: `forge.review.queued`, `forge.review.shown`, `forge.review.verdict`,
    `forge.review.skipped`. None holds the token, a path, a line of the diff or the
    reviewer's reason.
  - Tests: `provider_not_local` is now tested end to end through `agents run-due`
    (issue #86).

- **v0.7 slice 3: the dry run, switched off by default** (ADR-0022, section 17, with
  fifteen more decisions, 48 to 62). A planner writes a plan, a person approves it, and a
  coder writes files in the checkout, through the ordinary worker. **All of it does
  nothing unless `VANTHOR_FORGE_RUNS` is set, and it is not by default**: whether a model
  gets file tools at all is the founder's decision 7, which is still open. It has run with
  the scripted mock provider only.
  - `VANTHOR_FORGE_RUNS` (`Settings.forge_runs`, default off). With it off the four file
    tools are not tools, an approval queues nothing, a plan can't be approved and the
    worker runs no task of an assignment. With it on a write still needs the tool given
    to the agent, a stored policy rule, `VANTHOR_ALLOWED_TOOLS` and `--approve repo_write`.
  - **Review fixes** (ADR-0022, section 17.11, decisions 63 to 70). The four file tools
    are in no workspace's default policy: each needs `vanthor policy allow`, and naming
    them in `VANTHOR_ALLOWED_TOOLS` is no longer enough. A stage runs only with the mock
    provider or Ollama at a loopback address while the founder's decision 5 is open
    (`provider_not_local`, at both gates and in the worker). A write is bound to the
    stage's task, its lease token and a look at the checkout made for that run (column
    `checked_run`, in migration 17, which is unreleased). A refused run fails its
    assignment and its task is not retried (`TaskOutcome.final`). The reading tools stop
    at their next call after a cancel or `repo remove`. A planning run checks the commit
    too. Gate 2 binds the coder's revision. A coder that wrote nothing fails its stage
    (`no_changes`). The planner's answer is read as bytes. `prepare` opens nothing that
    writes for an ordinary task. With the switch off again, stored file tools and rules
    are tolerated and marked in `policy show`.
  - With it on, `forge assign approve` queues one task for the planner in the write that
    approves (`planning`). Its objective frames the requirement as data with a token
    chosen for that task.
  - `forge plan show` and `forge plan approve` (gate 2): the planner's stored answer,
    printed as a model's text behind the gutter with its SHA-256, approved by a person
    with `--yes --sha256` or on a terminal. An answer that is empty, longer than 8,000
    characters or holds characters a terminal does not draw fails the stage: it is never
    cut or cleaned.
  - The worker gives a stage's task the file tools of that one assignment (three that read
    for the planner, four for the coder) and no other tool. A task is a stage's only if
    the approval's write queued it.
  - **Before every run that may write, the checkout's commit is read again** (read-only,
    no git). Another commit starts no run (`checkout_moved`), and the store refuses every
    write until that look is recorded (`forge.base.checked`).
  - New states `planning`, `plan_ready`, `working`, `ready`, `failed`, moved by the store
    from its own rows after a task ended. New records `forge.plan.ready`,
    `forge.plan.approved`, `forge.base.checked`, `forge.stage.completed`,
    `forge.stage.failed`. Migration 17 adds one table, `forge_stages`, and changes none. A
    version 16 database is read as it is by a command that only looks.
  - `assign show` names each stage's task and whether the checkout was read again.

- **v0.7 slice 2: the change set and the file tools, built dark** (ADR-0022, section 16,
  with twelve more decisions, 36 to 47). **No model can write a file yet**: nothing calls
  the function that builds the tools, they are in no registry, and no agent can be given
  one. Whether a model gets file tools at all is the founder's decision 7.
  - Four tools for one approved assignment, in `forge/tools.py`: `repo_list`, `repo_read`,
    `repo_search` (a literal text, never a pattern) and `repo_write` (a whole file, or one
    exact passage, with the SHA-256 the model last read). No delete, rename or move.
  - **Path confinement**, every rule a refusal and none a repair. A path is relative and
    spelled in ASCII letters, digits, `.`, `_` and `-`. A part that is `.git`, in any
    case, is refused before any pattern, for reading too. A built-in list of paths that
    are never read (`.env*`, keys, certificates), plus `--unreadable`. Protected paths
    from today's built-in list and the approval's, in any case. Writing is default-deny.
  - **No symbolic link is followed, anywhere on the way** (`forge/files.py`): each part is
    opened from the directory before it with `O_NOFOLLOW`, and what was opened must be a
    regular file with one name. Where a platform can't do that, each part is looked at
    and then opened. Not run on Windows.
  - **The change set**: every write is a `forge_changes` row with the hash before and
    after, in one step with its `forge.file.written` record and the file. A file that is
    not what the model read, or not what the change set last recorded, refuses the write.
    Bounds: 200,000 bytes per file, 40 files, 1,000,000 bytes and 400 writes per
    assignment. A refusal leaves `forge.refused` with a word and never the path.
  - `vanthor forge changes ID`, `forge show ID` and `forge export ID --to FILE
    [--sha256 HASH]`. The diff is built by the harness with `difflib`, in the format `git
    apply` reads, and printed as untrusted text: made safe, a gutter on every row, a fresh
    token in the delimiter lines. `show` prints the patch's SHA-256 with it and `export
    --sha256` writes that patch or nothing: only to a new file, never inside the checkout
    or the data directory, recorded as `forge.patch.exported`. A file that changed outside
    VANTHOR is named and nothing is exported.
  - Migration 16: `forge_changes`. Nothing existing changes, and a version 15 database is
    read as it is by a command that only looks.
  - `vanthor audit list` shows `what` and `seq` when a record has them.
  - AGENTS.md §5: the replacement for "The model gets no file or knowledge tool" is
    written beside it and marked pending. The sentence itself is unchanged and still true.
- **v0.7 slice 1: assignments and the requirement gate** (ADR-0022, section 15, with ten
  more decisions for the founder, 23 to 32). The first slice of "Forge". **Rows and a
  person's commands only: an approval is stored and nothing runs from it.** No tool, no
  agent run, no network, no process.
  - `vanthor forge repo add | list | show | remove` registers a dedicated checkout: the
    directory, the path patterns that may ever be written there (`--writable`, none by
    default), patterns added to the built-in protected list (`--protected`), patterns no
    agent may read (`--unreadable`), and the planner, coder and reviewer. `add` shows what
    it stores and asks. A pattern is refused, never repaired: no `..`, no absolute path,
    nothing under `.git`, not "everything".
  - `vanthor forge assign create | list | show | approve | cancel`. A requirement comes
    from a file you name (at most 8,000 characters, only what a terminal draws) and is
    written once. `approve` shows the requirement as data, the repository, the commit the
    checkout is at, the agents and the bounds, and asks. Without a terminal it needs
    `--yes` and all 64 characters of `--sha256`, which only `show` prints, with the text.
  - The approval is checked under the write lock against what was shown: the hash of the
    text, the revision of the registration, the agents, and that no other assignment holds
    the checkout (also held by a unique index, across workspaces). The commit is read
    again after the answer. A refused approval undoes its step and leaves a `forge.refused`
    record with one of eleven reasons.
  - **VANTHOR never runs git.** `forge/checkout.py` reads which commit a checkout is at
    from `HEAD`, a ref file or `packed-refs`, in a clone or a worktree: read-only, with a
    bound on each file, following no link, and passing on nothing but a commit and a
    branch name.
  - Audit records `forge.repo.registered | removed`, `forge.assignment.created | approved |
    cancelled` and `forge.refused`, each in the transaction of its change: names, a commit,
    counts and keyed digests. Never a requirement's text, a path or a pattern. `vanthor
    audit list` shows `repo`, `assignment`, `base_commit` and `was`.
  - Migration 15: `forge_repos` and `forge_assignments`. Nothing existing changes, and a
    command that only looks reads a version 14 database as it is.
  - A new package `forge/`, which only `cli` imports. The types and the store are in
    `memory/forge.py` and `memory/sqlite_forge.py`, and only `cli/forge.py` reaches them:
    the worker, the runtime and every tool name nothing of Forge.
  - Not built, on purpose: the file tools, the change set, any agent run, the plan gate,
    GitHub (`--github` and `--token-env` are not options yet), and running code.
  - **Fixed after an independent review** (ADR-0022, section 15.10, decisions 33 to 35;
    no High finding):
    - One stored cell that is not UTF-8 no longer stops `assign list`, `repo add`,
      `repo remove` or `assign cancel`: text is selected as bytes and decoded row by row.
    - A path pattern can't name `.git` at any depth or in any case, can't use `*` in a
      part that starts with a dot, and can't spell a protected path in another case. A
      `*` in a writable pattern never matches a hidden name, and protected patterns are
      matched in any case (`path_matches`, with the rules slice 2 must enforce).
      `.claude/**`, `.gitmodules`, `.gitattributes` and `tests/conftest.py` are protected.
    - A checkout inside or around another registered one is refused, and approving looks
      for a held checkout inside or around this one in every workspace.
    - `show` and `approve` break a requirement's lines at 72 columns and put a gutter on
      every row (`  | ` starts a line, `  : ` continues one), so a long line can't draw
      text at the margin of a terminal 80 columns wide. The first line says how many lines
      follow. A title is at most 60 characters (it was 120).
    - The `.git` reader follows no link in a directory on the way to a file, opens with
      `O_NOFOLLOW | O_NONBLOCK` and reads only a regular file, refuses a `.git` file or
      `commondir` that leads through a link, and no longer says whether the directory a
      `.git` file names exists. An empty directory where a packed branch's ref file would
      be is no longer an error.
    - An approval is bound to the revision of each agent that was shown (`forge.refused`,
      reason `agents_changed`: twelve reasons now).
    - `--cost-limit` takes plain ASCII digits only.

- **v0.6 slice 4: shared context and conflicts** (ADR-0021, section 18, with fifteen more
  decisions for the founder, 44 to 58). The last slice of v0.6. Tried with the mock provider
  only.
  - `vanthor agents create | update --propose-knowledge` has the answers an agent's tasks
    get back stored as *proposals* of project knowledge, and `agents update
    --no-propose-knowledge` switches it off. Confirmed and audited like every change to an
    agent. An agent without the option is stored exactly as before.
  - **The harness proposes, never a model.** In the write that completes a delegated task.
    There is no tool and no argument for it. The proposal is the whole answer or nothing: at
    most 16,000 characters, plain text, at most 50 waiting per workspace, and a text is
    proposed once whatever was decided. Each answer that was due and not proposed leaves a
    `knowledge.proposal_skipped` record with the reason.
  - `vanthor knowledge proposals list | show | accept | reject`. A proposal is shown to no
    run. `accept` shows the text (marked as written by a model, between delimiter lines
    with a random token), asks, and stores the document, the decision and the audit record
    in one transaction, after comparing the text's SHA-256 with what was shown. One
    proposal per command. Without a terminal, `--yes` needs `--sha256` (all 64 characters,
    which only `show` prints). The document's
    source is `proposal:<id>` and its title is the harness's or `--title`. A decision
    empties the proposal's stored text.
  - **Conflicts.** Children of one task that were given the same request (the same text,
    ignoring case and spacing) and whose answers are not the same text (compared strictly:
    see the review fixes above) are shown to the task
    next to each other, marked `conflict: N (answers differ)` on a delimiter line. The same
    answer accepted by one check and rejected by another is marked `verdicts differ`. The
    harness chooses nothing and stores nothing about it. `agents tree` and `agents task`
    show the mark, and `agents tree --json` gains `conflicts` and a per-task `conflict`.
  - New audit record types `knowledge.proposed`, `knowledge.proposal_skipped`,
    `knowledge.proposal_accepted`, `knowledge.proposal_rejected`. They hold a keyed digest
    of the text, never the text.
  - Migration 14 (one table, `knowledge_proposals`). Read-only commands read a version 13
    database as it is.
  - Changed for existing setups: conflicting answers are placed next to each other in the
    message a task is shown, so their order can differ from slice 3. `run-due --json` gains
    `proposal` and `proposal_skipped` on a task's entry.
  - Limits, as documented: a person's approval is a check and not a proof. The conflict
    rule compares characters, so it misses differently worded requests and marks reworded
    answers. Decided proposals are not pruned.

- **v0.6 slice 3: independent verification** (ADR-0021, section 17, with fourteen more
  decisions for the founder, 29 to 43). Tried with the mock provider only.
  - `vanthor agents create | update --verify-with AGENT` names an agent that checks what
    this agent's tasks delegate, and `agents update --no-verify` takes it away. Confirmed
    and audited like every change to an agent. Before the question the command says what a
    check is given and what it may use. An agent without the option is stored exactly as
    before.
  - When a delegated task completes, **the harness queues a task for the verifier, in the
    same write**. No model asks for it and none can prevent it. The verifier is shown what
    was asked and what was answered as delimited, untrusted data, under an objective that
    is the harness's own, and runs with **no tools**, nobody to delegate to, and limits no
    larger than the work's.
  - The verifier must end its answer with `VERDICT <token>: accepted`,
    `VERDICT <token>: rejected` or `VERDICT <token>: unsure`. The token is random, chosen by
    the harness for each check after the work was answered, and stated to the verifier
    outside the work: a verdict line in the work itself, also one the checker quotes last,
    has no token and is not read. The harness reads the line strictly, once, and stores it.
    Anything else (another word, another case, a second mention of a verdict, no answer) is
    recorded as `unsure` and marked as not readable. In delegated text a model is shown,
    the word "verdict" is hyphenated.
  - Never the agent that did the work, the agent that asked for it, an agent above it in
    the tree, or an agent whose own work is below it.
  - `agents disable` of a verifier, `agents update --no-verify` and `--verify-with OTHER`
    cancel the checks that are queued for it, in the same write (`task.cancelled`, because
    `verifier_withdrawn`): the task that waits goes on with the answer shown as not
    checked. A check that is due and is not queued (the verifier is off, is not
    independent, the tree is full) leaves a `verification.skipped` record with the reason.
  - The delegating task waits for the check as it waits for the work, until the same
    deadline (`--wait-at-most`), and its next run is shown the verdict beside the answer,
    with the checker's reason (at most 300 characters) as data.
  - **A verdict changes nothing by itself**: no retry, no trigger, no cancel. A checking
    task sets off no trigger of its agent.
  - A check is one of the at most 8 tasks of its tree and 10 of its chain, and is not
    counted against what a run (3) or a task (4) may delegate. The agent the tree began
    with pays, and the verifier is the second name on the ledger row.
  - `agents tree` shows a check under the task that waits for it, with the task it checks
    and its verdict. `agents task` shows who checked an answer, and what a check checked.
    `--json`: `verifies`, `verdict`, `verdict_parsed` in the tree, `verification` and
    `verdict` on a task, and `verification`, `verification_skipped`, `verdict` in
    `run-due`.
  - Audit: `task.enqueued` with the actor `verification`, `verification.skipped` and
    `verification.verdict` (the word and the tasks, never the checker's reason).
  - Migration 13: `agent_delegations.verifies` and the table `agent_verdicts`. A read-only
    command reads a version 12 database as it is.
  - Not built: checking the final answer of the task a person queued, a rule that a task
    must not go on without a verdict (verification fails open), and a verifier with tools.
- **v0.6 slice 2: parallel children and waiting** (ADR-0021, section 15, with ten more
  decisions for the founder, 19 to 28). Tested with the mock provider only.
  - **One run can hand work to several agents.** Up to 3 `delegate` calls in one run
    (`MAX_DELEGATIONS_PER_RUN`, was 1). The task waits for all of them and its next run is
    shown every child, in the order they were asked. The bounds per task (4), per tree
    (8) and per chain (10) are unchanged.
  - **A deadline for waiting, off unless you set it.** `vanthor agents create | update
    --wait-at-most 30m` (1m to 7d, `update --no-wait-limit` removes it). The queue works
    out the moment when a child is delegated and stores it with the child. Past it the
    asking task is run again and is shown the child as not finished. Nothing moves a
    stored deadline: not a retry, a cancel or a later change of the agent.
  - **A task that completes past a deadline cancels the queued tasks it stopped waiting
    for**, in the same write, with a `task.cancelled` record each (`because:
    parent_completed`). A start's summary lists them (`abandoned`). A task that *failed*
    leaves its children, as before, and so does every task of an agent without a deadline.
  - **`vanthor agents cancel TASK --tree`** cancels the task and every queued task below
    it in its delegation tree in one write. A running task below is not stopped: it ends
    its run, and is cancelled then if the run did not finish it. The task named may be
    over already. Without `--tree` the
    command does what it did, and now says what it left queued.
  - **A delegated run is counted against two budgets.** The agent the tree began with
    still pays. The agent that ran the work is the second name on the ledger row
    (`also_agent_id`), and the run needs room in both budgets, checked in one reservation.
  - `agents tree --json` and `agents task --json` have `wait_until`. `run-due --json` has
    `held`.
  - Migration 12: `agent_delegations.wait_until` and `usage_runs.also_agent_id`. A
    read-only command reads a version 11 database as it is.

- **v0.6 plan and slice 1: delegation** (ADR-0021, with the four slices, the reasoning, what
  is planned and not built, and sixteen decisions for the founder). Tested with the mock
  provider only.
  - **An agent can ask another agent.** `vanthor agents create | update --delegate-to ID`
    (repeatable, at most 8, `update --no-delegates` removes them) stores which agents an
    agent's runs may ask. The command asks first, prints what the list puts behind a
    model's choice, and is audited. The agent also needs the tool (`--tool delegate`), and
    the workspace has to allow it like any built-in tool: by a rule in its stored policy,
    or, where it has no stored policy, by the name in `VANTHOR_ALLOWED_TOOLS`.
  - **The `delegate` tool** (`agent`, `task`). The worker builds it for one claimed task.
    The model's part is a name out of the stored list and a text. The queue decides, under
    the write lock, and the new task and its `task.enqueued` audit record (actor
    `delegation`) are one transaction. A refused call is a `delegation.refused` record
    with a reason from a fixed set. The model is told the reason in the harness's words, and
    the run goes on.
  - **Authority only narrows.** Delegated work runs with the tools and pre-approvals both
    agents have and the smaller of every limit. The ceiling is stored with the task and
    applied when it runs, together with what every agent above it may do at that moment:
    a later change to any of them can only narrow it further.
  - **Bounds.** At most 2 delegations deep, 1 per run, 4 per task, 8 tasks in a tree, and
    never an agent that is already above the task. A delegated task is part of its
    parent's chain, so triggers and delegations together lead from one queued task to at
    most 10 more. Constants, not settings.
  - **Budget.** Every run of a tree is counted against the agent the tree began with. An
    agent with a budget of its own can't be delegated to yet (`target_budget`).
  - **Waiting.** A run that delegated ends, and its task goes back to the queue (shown as
    `delegated` in the worker's summary, not a failure, and not an attempt). It is not due
    while a task it delegated is queued or running. Then it is run again from the
    beginning, and is shown what each child was asked and answered: cleaned of secrets,
    then cut (500 and 4,000 characters), in a frame marked as data from another agent,
    each text between delimiters of its own.
  - **Histories.** `vanthor agents tree TASK [--json]` prints the tree a task belongs to.
    `agents task` shows who delegated a task and what it delegated. `agents show` lists
    the agents that may delegate to an agent. A run's stored log has a
    `delegation.results` event for what it was shown.
  - Migration 11 (one new table, `agent_delegations`, and no change to an existing one). A
    command that only looks reads a version 10 database as it is.
  - A new package, `vanthor.agents`, for the tool. `cli` is the only importer, and it
    imports nothing above `memory` and `tools` (`tests/security/test_security_invariants.py`).
  - The mock provider delegates when the objective says "Ask NAME to ..." and the tool is
    offered, and quotes a delegated answer it is shown.

- **v0.5 slice 4: operate** (ADR-0020, section 12, with the reasoning, what was deliberately
  not built, and ten more decisions for the founder).
  - **Pruning.** `vanthor agents prune [--older-than AGE] [--events-older-than AGE]
    [--agent ID] [--apply] [--yes] [--json]`. `--events-older-than 7d` removes the stored
    events of tasks that ended more than 7 days ago and keeps the tasks, their answers and
    their metrics. `--older-than 90d` removes the tasks themselves, with their runs and
    events. An age is `Nh` or `Nd`, at least one hour, and there is no default.
  - **It looks first.** Without `--apply` nothing changes: the database is opened for
    reading only and the command prints what would go. With `--apply` it asks, or needs
    `--yes` where there is no terminal.
  - **What a prune can't remove:** a queued or running task (every `DELETE` repeats the
    status in its own `WHERE`), the audit log, the usage ledger, another workspace's rows.
    It keeps back a task whose trigger chain is still alive and the tasks a schedule or a
    trigger still points at, and counts them. A pruned task's `--dedupe-key` stays taken
    (`agent_pruned_keys`). Each write appends one `retention.pruned` audit record in the
    same transaction, at most 500 tasks per transaction, with a pause between two. The
    worker never prunes.
  - **Trends.** `vanthor agents metrics --by day | week [--periods N]`: runs, completed
    rate, average duration and cost per UTC day or week (Monday), 7 periods by default, at
    most 90. An empty period is a line. No verdict is printed. `agents metrics` also says
    since when it counts (`oldest run`, `oldest_run_at` in JSON), because pruned runs are
    no longer in it.
  - **A budget per agent.** `--budget-day` and `--budget-month` on `agents create` and
    `agents update`, `update --no-budget` to remove both. The v0.4 reservation, with the
    agent's own spending as one more thing to compare, in the same transaction: it can only
    narrow what the workspace allows. An agent with nothing left is passed over before a
    claim, its tasks stay queued, and the start exits with 1. A reservation refused for
    the agent's budget has the new code `agent_budget` and is handed back. `agents show`
    prints what the budgets hold. A budget needs a price for every model that may answer.
  - Migration 10 (`usage_runs.agent_id` and its index, `agent_pruned_keys`). One audit
    event type (`retention.pruned`). An agent's audit record carries its budgets.
    `run-due --json` and `work --json` have `over_budget`.
  - A read-only store reads a version 9 database as it is (the question ADR-0020,
    section 11.7 left for migration 10): nothing those stores select was added.
  - **Not built, on purpose:** agent memory (deferred, with the form it should take),
    the approval inbox (deferred to v0.8), policy rules per agent (nothing is left to build
    without per-argument rules).

- **Review of v0.5 slice 4** (ADR-0020, section 12.9, which explains each).
  - **A large prune no longer starves other writers.** Its writes followed each other at
    once, and SQLite does not hand its lock out in turn, so a worker that waited was
    refused ("database is locked") while 60,000 tasks were pruned. The command now waits
    0.25 s between two writes with the database closed, a batch no longer repeats the
    look's counts, and `--events-older-than` is removed 500 tasks' events at a time instead
    of in one statement. A large prune is slower on purpose.
  - **`--budget-day 0` (or `--max-cost 0` beside a budget) with a priced model holds the
    agent's tasks** instead of handing them back until they failed. The worker's look now
    has both rules of the reservation, and the line it prints after a refused reservation
    is the reservation's own.
  - **`agents prune --apply` never removes more than it showed.** The first write refuses
    the prune if more would go now, and a task that becomes removable while it runs is left
    (`more_than_shown` in JSON, and a note).
  - `agents enqueue --dedupe-key` with the key of a pruned task exits with 0 again and says
    what happened (JSON: `"status": "pruned"`, `"created": false`). It was an error.
  - An agent that waits for its budget no longer costs a run setup at every look, and
    `agents work` says so once, not at every poll. The exit code is unchanged.
  - A note when an agent gets a budget and has no `--max-cost`: each run then reserves all
    the budget has left.
  - `--budget-day`, `--budget-month` and `--max-cost` are at most 10^12, with at most 18
    decimal places. `1e999999` was accepted and printed as a megabyte of zeros.
  - Corrected: an agent's budget counts earlier spending only if the usage ledger was
    already open for its runs (a workspace budget, or `VANTHOR_RECORD_USAGE`).
  - The budget tests no longer depend on the real UTC day.

- **v0.5 slice 3: events** (ADR-0020, section 11, with the reasoning and ten more decisions
  for the founder).
  - **A stored event log per background run.** `vanthor agents log TASK [--run N] [--json]`
    shows what a run did that nobody watched: every event except the pieces of streamed
    text, in the words the console uses. It is a log to read, not the audit record: it holds
    content, has no hash chain, and its rows can be removed later.
  - **No secret is stored in it.** Every string, key and number of an event is cleaned with
    the secrets broker's redaction, over every secret of the workspace and the harness's own
    credentials, and only then cut to size (2,000 characters a value, 8,000 an event, 2,000
    events and a million characters a run). A log that ends early says so in its last row.
  - **Triggers.** `vanthor agents trigger add | update | list | show | enable | disable`.
    "When a task of agent A ends as completed (or failed, or either), queue this fixed
    objective for agent B." Confirmed and audited like an agent, never deleted. Nothing of
    the task that ended is passed on: not its objective, its answer or its error.
  - **A trigger fires in the write that ends the task**, so the ending and the follow-up are
    one transaction. A chain is bounded: 3 follow-ups deep, 10 per chain, 4 enabled triggers
    per source agent, one task per trigger and source task (a unique index), and never from
    an agent to itself. A bound that is reached is recorded (`trigger.skipped`), counted on
    the trigger, and makes that start exit with 1.
  - Migration 9 (`agent_triggers`, `agent_run_events`, four columns on `agent_tasks`, two
    indexes). Three audit event types (`trigger.created`, `trigger.changed`,
    `trigger.skipped`). A follow-up is a `task.enqueued` record whose actor is `trigger`.
  - `run-due --json` and `work --json` have `triggered` and `trigger_notices`, and each task
    entry has `events_stored`. `agents task` shows the trigger and the chain of a follow-up.

- **v0.5 slice 2: scheduling** (ADR-0020, section 10, with the reasoning and eight more
  decisions for the founder).
  - **Recurring schedules.** `vanthor agents schedule add | update | list | show | enable |
    disable`. A schedule queues one objective for one agent again and again. Two forms:
    `every 15m` (units `m`, `h`, `d`: on the grid that starts at 1970-01-01 00:00 UTC, so at
    :00, :15, :30 and :45) and `daily 06:30`, **in UTC**. No cron syntax and no local time, on
    purpose. Storing, changing and enabling one is confirmed by a person (typed, or `--yes`)
    and written to the audit log with the hash of its objective. `--start-now` also queues one
    task at the next look. A schedule is never deleted: `disable` is the off switch.
  - **One task per firing.** `agents run-due` now queues what the schedules owe before it
    looks at the queue. The firing is made under the database's write lock, in one transaction
    with its audit record, and a unique index on (schedule, moment) refuses a second task even
    if that logic were wrong. Tested with eight threads and with four real worker processes.
  - **Missed firings run once.** After three days off, a daily schedule queues one task, not
    three, and its audit record says how many firings went by. A schedule queues nothing
    while its previous task is still queued or running, nothing for a disabled agent, and
    nothing while the stop file exists. The policy (`once`) is stored with each schedule.
  - **`vanthor agents work --poll S`.** `run-due` in a foreground loop: every look is a whole
    start. It ends on Ctrl-C (exit 130, after recording a task that was running) and when the
    stop file appears (exit 1, within half a second while it waits). `--max-rounds N` ends it
    after N looks. Not a service: it opens no port and nothing restarts it.
  - **Backoff.** A task with attempts left waits `--retry-delay` after its first failed
    attempt, twice that after the second, and so on, up to a week. No random part.
  - **One task at a time.** `agents create | update --one-at-a-time`: a task of that agent is
    claimed only while none of its tasks is running, however many workers there are. Decided
    under the write lock, in the claim. Off by default. `update --several-at-a-time` turns it
    off again.
  - **Keys for enqueue.** `agents enqueue ... --dedupe-key KEY` queues a task only if that
    agent never had one with that key. The second time it queues nothing, shows the task that
    is there and exits 0. A key is never free again, and is per agent.
  - Migration 8 (`agent_schedules`, three columns on `agent_tasks`, two partial unique
    indexes). Two audit event types (`schedule.created`, `schedule.changed`). A firing is a
    `task.enqueued` record whose actor is `schedule`.
  - **Review fixes** (ADR-0020, section 10.10).
    - *One schedule that can't be fired no longer stops the others.* Each schedule is a
      savepoint of its own in the look. A stored row that does not parse, or a write the
      database refuses, is reported as a problem (exit 1) and the queue is still worked. A
      firing whose task already exists counts as fired. `schedule list` and `show` print an
      invalid row as `NOT VALID`, and `schedule disable` works by the ID alone.
    - *A schedule stranded by a wrong clock is realigned.* An enabled schedule whose next
      moment is more than one period and five minutes away is put back on the grid, with a
      `schedule.realigned` record and a problem line.
    - *A schedule whose tasks keep failing is switched off.* After 5 failed tasks in a row
      the worker disables it (`schedule.auto_disabled`, exit 1). `schedule show` has the
      count and the reason. `schedule enable` starts the count again. Three more columns in
      migration 8, which exists only on this branch.
    - `agents enable` names the schedules that will fire at the next look, `schedule enable`
      shows the schedule and its objective before it asks, and `schedule add` checks the ID
      first (exit 2) and says when the schedule first fires.
    - Further lines of a stored multi-line text start with `| `, and long runs of spaces are
      cut, in the schedule views, `agents task` and the worker's problem lines.
    - The objective's digest in a schedule's audit records is an HMAC under the audit key
      (`objective_hmac_sha256`).
    - A Ctrl-C between a claim and the run's own handler ends the run. An enqueue with a key
      that is already there still says when the agent is disabled.
    - `run-due --json` and `work --json` have `schedule_notices`. `schedule list | show
      --json` have `valid`, `consecutive_failures`, `consecutive_failures_limit` and
      `disabled_reason`.
  - Tests: every scheduling test has its clock handed to it, and the loop's one wait is
    replaced in tests, so none sleeps. `tests/security/test_scheduling_gate.py` runs the real
    CLI in separate processes with no terminal: a scheduled agent fires and completes with the
    mock provider, four workers make one task of one firing, and a looping worker is ended by
    `vanthor stop`.
- **v0.5 slice 1: persistent agents and background tasks** (ADR-0020, which has the plan for
  the milestone, the tradeoffs, and fourteen decisions for the founder).
  - **An agent registry.** `vanthor agents create | list | show | update | enable | disable`.
    An agent is a stored identity for one user and workspace: the tools its runs are shown
    (none unless named with `--tool`), the tools approved beforehand (`--approve`), a provider
    and model, standing instructions, the limits of each run and how many attempts a task gets.
    Creating, changing and enabling one is confirmed by a person (typed, or `--yes`) and
    written to the audit log with the hash of its configuration. An ID is never reused and
    there is no delete.
  - **A durable task queue.** `vanthor agents enqueue | tasks | task | cancel | retry`. A task
    is an objective addressed to an agent, optionally `--not-before` a moment. Its answer is
    stored with it.
  - **Background execution without a daemon.** `vanthor agents run-due` takes back the tasks of
    workers that died, runs the tasks that are due one after the other, and exits. It is made
    to be started by cron or Task Scheduler, asks nothing, opens no listener and starts no
    process. Exit code 1 when a task it ran did not complete, it could not start one, or a
    task it took back has no attempts left.
  - **Leases and recovery.** A worker claims a task under the database's write lock, with a
    lease it keeps extending and a random token every later write names. A dead worker's task
    is taken back by the next start. A worker that was only slow can't overwrite what happened
    since. By default a task has one attempt: after a crash it is `failed (lease_expired)`
    until `vanthor agents retry`, because nobody knows how far the run got. `--max-attempts`
    opts in to running it again. A run that ended before its first model call because of the
    budget, the stop file or a cancellation is handed back without using an attempt.
  - **The v0.4 controls apply to background runs.** They are built by the same code as
    `vanthor run`: workspace policy, plugins, budgets, stop file. Nobody is ever asked: a tool
    that needs approval runs only if it was approved for that agent beforehand, on a terminal
    or not. The audit log is always on, and every claim, end and recovery of a task is a
    record in the same transaction as the change.
  - **Run history and metrics.** `vanthor agents history` and `vanthor agents metrics`: every
    attempt, and per agent the runs, completed, abandoned, durations, tokens and known cost.
  - Migration 7 (`agents`, `agent_tasks`, `agent_runs`). Eight audit event types (`agent.*`,
    `task.*`), shown by `vanthor audit list` with the agent, task and worker.
  - Tests: the release gate through the real CLI in separate processes with no terminal, and a
    real worker process that dies in the middle of a task (`tests/security/test_agent_security.py`).

### Fixed

- **Review of v0.5 slice 3** (ADR-0020, section 11.7).
  - **A background run's `--events-file` held the secrets its stored log refused.** The
    events file and the console lines of `agents run-due` and `agents work` are now cleaned
    with the same cleaner as the stored log (and not cut). The events file of `vanthor run`
    is cleaned the same way. The console and the answer of `vanthor run` are unchanged.
  - **Commands that only look no longer migrate an older database.** `agents list | show |
    tasks | task | log`, `schedule list | show` and `trigger list | show` read a database of
    schema version 7 or 8 as it is. Commands that change something check what was typed,
    show their preview and ask their question first, and bring the database up to date only
    with the write: a typo or a "no" leaves it as it was.
  - A write to the stored log that failed is tried again after a pause (2 to 30 seconds)
    and at the end of the run, not at every model call and tool call.
  - One stored-log row the database refuses (a sequence number that is taken) is left out
    by itself. It used to cost the run every event after it.
  - A task that failed as `handed_back_too_often` never ran and sets off no trigger.
  - A cut log keeps a place for the event that ends the run, its last row has the time it
    was written, and a run whose claim was lost reports `"events_stored": false`.
  - `agents log --json` is strict JSON: a NaN or an infinity is a string.
  - `terminal_safe` turns five printable characters that draw nothing (U+2800, U+3164,
    U+115F, U+1160, U+FFA0) into spaces, so a run of them is shortened like a run of spaces.
  - Redaction also finds a secret in JSON with upper case `\uXXXX` escapes and with `/`
    written `\/`. SECURITY.md lists the forms it does not find.

- Review fixes for v0.5 slice 1, persistent agents (ADR-0020, section 9, which explains each
  tradeoff):
  - A completed run is no longer lost when the database is busy at the moment its outcome is
    written. The worker used to stop at the first "database is locked", and the task was later
    taken back as `lease_expired`, and run again if it had attempts left. The write is now
    tried again for about 45 seconds while the lease is kept alive, and a Ctrl-C between the
    end of a run and that write waits for it. A task whose outcome could not be written at all
    is reported as `unreported`, and the worker stops with exit code 1.
  - Handing a task back is bounded. Only a run that made no model call *because of* the
    workspace budget, the stop file or a cancellation is handed back. Any other early failure
    is a counted attempt, where it used to be handed back forever. A task is handed back at
    most 8 times, waiting twice as long each time, and is then `failed`
    (`handed_back_too_often`) until `vanthor agents retry`. The worker stops after a hand-back
    for the budget or the stop file instead of claiming every other task only to hand it back.
    `agents task` shows the count. Migration 7 gained the column `hand_backs` (the migration
    is not released: a database created by an earlier commit of this branch must be recreated).
  - One agent whose run can't be set up no longer holds up the workspace's queue. The worker
    passes that agent over for the rest of the start, runs the other agents' tasks, and still
    exits 1.
  - A start that takes back a dead worker's task and finds it has no attempts left exits 1,
    where it exited 0 and printed "Nothing is due". Recovered tasks are lines of the summary,
    also under `--quiet`.
  - An approval given beforehand is stored with the tool's origin (a plugin, or the built-in
    tools) and is declined in a background run when the tool of that name now comes from
    somewhere else. `agents show` prints the origin.
  - Three heartbeats in a row that fail with a storage error count as a lost lease and end the
    run, where they were retried without end.
  - `agents task` indents the further lines of an objective and an answer, so stored text
    can't draw a line that looks like one of the command's own.
  - `agents enqueue --not-before 9999-12-31T23:59:59-12:00` is a usage error (exit 2) instead
    of a traceback.
  - `agents run-due` exits 1 when the stop file is present even if there is no database yet,
    and `--agent` with a name that is not an agent is a usage error (exit 2) instead of
    "Nothing is due".
  - The test that checks that no objective and no answer reaches the audit log searched for
    "425", which random hex contains now and then. It searches for sentinels that can't occur
    by chance.
- Review fixes for v0.4 slice 3, the plugin host (ADR-0019, section 9, which explains each
  tradeoff):
  - Secrets are removed from the whole message of a failed plugin call before it is cut. The
    host's child used to cut an error's message at 2,000 characters first, so a secret across
    that cut kept its first half. The child and the parent no longer cut it: the frame's size
    bounds it, and the runtime redacts and then cuts, as for a result.
  - A plugin result is measured in bytes of its encoded frame, not in characters. A long
    non-ASCII result (200,000 Chinese characters) used to pass the character check, overflow
    the 1 MiB frame, and end the host process, which was reported as `tool_crashed`. One that
    does not fit now fails that call as `result_too_large` and the process stays up. Frames
    are written as UTF-8 text instead of ASCII escapes, so such a result costs half the bytes
    and usually fits.
  - On Windows the host process is the real interpreter (`sys._base_executable`), not a
    virtual environment's `python.exe` launcher. The process the harness timed out and
    terminated was the launcher, not the process running the plugin.
  - On Windows the host's environment has each variable once. `HTTPS_PROXY` and `https_proxy`
    are one variable there and were passed as two.
  - A host process is no longer reaped before its process group is killed (`waitid` with
    `WNOWAIT` instead of `Popen.poll()`), so the kill can't reach a process that was given the
    same ID. Startup is under one clock including the writes to the child, so a child that
    never reads can't block `vanthor` at startup.
  - A child's error code must be one the child writes (`tool_execution_error`,
    `invalid_arguments`, `unknown_tool`, `result_too_large`, `tool_crashed`). Any other
    well-formed code is recorded as `tool_execution_error`, so a plugin can't answer
    `tool_timeout` or `approval_declined`. A reply's ID must be an integer (`True` is not 1).
  - The security invariant tests for "nothing in `src/` starts a process" catch
    `from os import system`, `import os as o`, bare calls, `import asyncio.subprocess`,
    `_posixsubprocess`, `ProcessPoolExecutor` and importing by a computed name outside the
    plugin loader. The host's one `Popen` call is pinned as text: the whole argv and the exact
    keywords. The scanners have their own tests, one per way of writing the forbidden thing.
    They are a tripwire and not a proof, and the test file says so.
- Review fixes for v0.4 slice 2 (ADR-0018, section 11):
  - Secrets are removed from a tool's whole result before it is cut to 16,000 characters. A
    secret across the cut used to keep its first half, and one with a quote, a backslash or a
    non-ASCII letter survived the second JSON encoding. Redaction also knows doubly
    JSON-escaped, percent-encoded and `repr()`-escaped copies.
  - A budget (or a run limit under a budget) of 0 refuses a run before its first model call
    unless every model that may answer is priced at 0. Concurrent paid runs could each make one
    call against a budget of 0.
  - A stop file or a cancel between two provider retries ends the run before the next attempt,
    with a router before the fallback route.
  - A model call that was interrupted or lost is charged its worst case (request size and
    output limit at the model's price) when that is less than the reservation, so one Ctrl-C no
    longer counts the whole remaining budget. Without a price or a bound, the whole reservation
    is still charged.
  - `budget set` and `budget clear` write only if the budget is still the one they read, in the
    same transaction. `reserve()` validates its values before writing. A period with spending
    in another currency than its budget admits nothing instead of adding the amounts.
  - `SecretValue.__getstate__()` and `__reduce_ex__()` raise. A secret shorter than 8 characters
    is not handed out (`secrets list` shows "too short"). `ANTHROPIC_*`, `OPENAI_*` and
    `OLLAMA_*` variables can't be mapped to a plugin.

### Changed

- `agents enable` and `agents update` list, before their question, the enabled schedules
  of the agent and the enabled triggers that queue work for it.

- **A background task's stored answer and error message are cleaned of secrets** before they
  are stored (ADR-0020, decision 30). An answer in which a model repeated a known secret now
  holds `[secret removed]` in its place. `vanthor run` at a terminal is unchanged.
- `run-due` and `agents work` can exit with 1 although every task completed: when a trigger
  chain met its bound, a trigger could not be applied, or a run's log was not stored whole.
- A hosted plugin tool that raises a `ToolExecutionError` subclass with its own `code` is
  reported as `tool_execution_error` (the message is unchanged). `host_process.interpreter()`
  and `CHILD_ERROR_CODES` are new, and the plugin host's frames may contain non-ASCII UTF-8.
- `BudgetStore.set_budget()` and `clear_budget()` need `expected=`, `SpendingLedger.reserve()`
  takes `spends_nothing=`, `RunUsage` has `cost_ceiling`, `ExecutionOutcome` has `complete`,
  the `secrets.provided` event has `too_short`, and `budget show --json` lists
  `other_currencies` per budget.

### Added

- ADR-0011: what every provider adapter must do (message mapping, retryable versus non-retryable
  errors, malformed responses, tool-call ID generation, timeouts, no leaked exceptions).
- A provider contract test suite in `tests/contract/` that every provider must pass, including
  the same model → tool → model workflow through the unmodified runtime for each provider. New
  adapters plug in with a small driver.
- `gateway/ollama.py`: an Ollama adapter (`/api/chat`, non-streaming, tool calling) built on the
  standard library only. It refuses redirects, ignores proxy environment variables, accepts only
  `http`/`https` base URLs and caps the response size.
- `gateway/factory.py`: `build_provider()` selects a provider from configuration.
- Settings: `VANTHOR_PROVIDER` now accepts `ollama`, plus `VANTHOR_OLLAMA_BASE_URL` and
  `VANTHOR_PROVIDER_TIMEOUT_SECONDS`.
- CLI: `vanthor run --provider {mock,ollama} --model NAME`.
- ADR-0012: usage and cost accounting, and basic model routing.
- Token tracking: every execution keeps a usage ledger broken down by provider and model
  (`Execution.ledger`, `usage`, `model_calls`). A new `usage.reported` event carries the totals,
  the breakdown and the cost, and `model.responded` now says which provider and model answered.
- Cost tracking: a `PriceTable` (per-model input and output price per million tokens, `Decimal`,
  one currency) loaded from the JSON file in `VANTHOR_PRICE_TABLE` or passed to
  `AgentRuntime(prices=...)`. A model with no price makes the cost unknown (`null`), never `0`.
  VANTHOR ships no prices. See `docs/examples/price-table.json`.
- `max_cost` execution limit (`VANTHOR_MAX_COST`): ends a run as `budget_exhausted` when the cost
  passes it, or when the cost can't be computed (`cost_unknown`).
- Model routing: `gateway/routing.py` adds `RoutingProvider`, a provider that chooses among
  configured routes by declared order and tool capability and falls back to the next route when
  the runtime retries a transient failure. Select it with `VANTHOR_PROVIDER=router` and
  `VANTHOR_ROUTES_FILE` (see `docs/examples/routes.json`). It passes the provider contract suite.
- Settings: `VANTHOR_MAX_PROVIDER_RETRIES` (previously only settable in code).
- `vanthor run --json` now includes `provider`, `model`, `model_calls`, `usage.total_tokens`,
  `usage.by_model` and `cost`.

- ADR-0013: streaming responses.
- Streaming: `gateway/streaming.py` adds the optional `StreamingModelProvider` protocol
  (`stream(request)` next to `complete()`), seven provider-independent stream event types, and
  `StreamAccumulator`, which turns a stream into the same `ModelResponse` that `complete()`
  returns. The mock providers, the Ollama adapter (`"stream": true`, NDJSON read line by line
  under the existing size and time caps) and the router all stream.
- `AgentRuntime(stream=True)` consumes streams when the provider offers them and emits a
  `model.delta` event for each piece of text. Cancellation and the wall-clock limit apply between
  chunks, a tool call is only acted on once the whole response has arrived and validated, and a
  stream is retried only if it failed before producing any output.
- CLI: `vanthor run --stream` shows the model's text live on stderr (`[STREAM]` lines). stdout,
  `--quiet` and `--json` output are the same with and without it. New scenario
  `--scenario stream-cut`.
- The provider contract suite gains `tests/contract/test_streaming_contract.py`: for every
  streaming provider the accumulated stream must equal the `complete()` result, and cut or
  malformed streams must raise the right errors.
- **Experimental, off by default, not part of the `vanthor` package:** a CLI bridge in
  `experimental/vanthor_cli_bridge/` that uses a signed-in `claude` or `codex` CLI as the model, so
  VANTHOR can be tried before an API key is set up. It is a recorded exception to ADR-0010, kept
  out of the wheel and never imported by VANTHOR. See ADR-0015, which also lists when to remove it,
  and note that a provider's terms may restrict this use.

- ADR-0014: the Anthropic adapter and optional provider dependencies.
- `gateway/anthropic.py`: `AnthropicProvider`, the first hosted provider, built on the plain
  `anthropic` SDK. It implements `complete()` and `stream()`, maps system prompts, tool calls and
  tool results to the Messages API and back, and passes the provider and streaming contract
  suites against the real SDK and a fake API on `127.0.0.1`.
  It marks a timeout, a cut connection, a cut stream and a refusal as unmetered (a refused
  connection and an HTTP error status are not), reports usage under the requested model, rejects
  token counts above `MAX_TOKEN_COUNT`, and reads the non-streaming body under a 4 MiB cap with
  strict JSON parsing.
- The SDK is an **optional extra** (`uv sync --extra anthropic`, pinned to `>=2.8.0,<2.9`). The
  base install is unchanged and still imports and runs without it. Selecting the provider without
  the SDK is a configuration error that says how to install it.
- Settings: `VANTHOR_PROVIDER=anthropic`, `ANTHROPIC_API_KEY` (held as a secret, never logged)
  and `VANTHOR_ANTHROPIC_BASE_URL`. There is no default model: set `VANTHOR_MODEL`.
- CLI: `vanthor run --provider anthropic --model NAME`. A routes file can name the `anthropic`
  provider.
- Security tests: only `gateway/anthropic.py` may import the SDK, the harness runs without it,
  and a fake API that echoes the key can't make it appear in any event, error or `repr`.
- CI: a `base-install` job that installs VANTHOR without extras and runs the demo.
- ADR-0016: persistent sessions and resume (the first slice of v0.3).
- `memory/`: a `SessionStore` protocol and `SQLiteSessionStore`, built on the standard library's
  `sqlite3` (no new dependency). Every record is keyed by user and workspace, a turn is appended
  in one transaction, and the schema has an ordered, versioned migration runner
  (`PRAGMA user_version`).
- Resume: `AgentRuntime(sessions=store)` loads a session's stored messages in front of the new
  objective and appends the run's own messages when it completes. A run that doesn't complete
  saves nothing. New events `session.loaded` and `session.saved`, and new error codes
  `storage_error` and `session_conflict`.
- CLI: `vanthor run --save`, `--session ID`, `--resume` and `--no-save`, and
  `vanthor sessions list | show | rename | rewind | delete`. `vanthor run --json` gains
  `session_saved` and `resumed_messages`.
- Settings: `VANTHOR_PERSIST_SESSIONS` (off by default), `VANTHOR_DB_PATH`, `VANTHOR_DATA_DIR`,
  `VANTHOR_USER_ID`, `VANTHOR_WORKSPACE_ID`, `VANTHOR_MAX_CONTEXT_MESSAGES` and
  `VANTHOR_MAX_CONTEXT_CHARS`. The database defaults to the per-user data directory.
- Context budget: `ContextBuilder(budget=ContextBudget(...))` sends the newest whole turns that
  fit (200 messages and 200,000 characters by default) and always the current turn, so a tool
  call is never separated from its result. A new `context.trimmed` event says when history was
  left out.
- The arithmetic mock can use earlier conversation: "What was the previous result?" and
  "Now multiply that by 2".
- Tests: resume across two separate `python -m vanthor` processes, and
  `tests/security/test_session_isolation.py` (no scope can read, change or delete another's
  sessions; every SQL statement names the scope and binds its values; no system message is
  stored or replayed).

- ADR-0017: project knowledge ingestion and retrieval (the second slice of v0.3).
- `memory/`: a `KnowledgeStore` protocol and `SQLiteKnowledgeStore`. Migration 2 adds
  `documents`, `chunks` and `chunk_vectors` to the session database, keyed by user and workspace.
  A document is identified by its source path and replaced when its SHA-256 changes.
- Deterministic chunking (`chunk_text`): blank-line blocks packed into chunks of at most 1,200
  characters, headings kept with their text, nothing dropped or repeated.
- Lexical retrieval with SQLite FTS5 and BM25 (English stemming, case and accent folding). Query
  words are always quoted, so none can act as a search operator. A SQLite without FTS5 gets a
  clear error from the knowledge store and can still use sessions.
- Optional semantic retrieval: `gateway/embeddings.py` calls Ollama's `/api/embed` with the
  standard library (no redirects, no proxies, bounded reads). Vectors are stored as float32
  arrays with their model name, compared by cosine similarity in plain Python, and merged with
  the lexical ranking by reciprocal rank fusion. Vectors of another model are never used. An
  unreachable embedder degrades to lexical search. New error code `embedding_error`.
- Context assembly: retrieved chunks are sent as one delimited, attributed `user` message marked
  as untrusted reference data, directly before the current turn. They are never in the system
  prompt and never saved to a session. `ContextBudget.max_knowledge_chars` (8,000) caps them, and
  they count against the context budget.
- Runtime: `AgentRuntime(knowledge=retriever)` retrieves once per run, in a worker thread. New
  events `knowledge.retrieved` (document IDs, chunk positions, ranks and scores, no text) and
  `knowledge.degraded`.
- CLI: `vanthor knowledge add | list | show | search | remove`, and
  `vanthor run --knowledge / --no-knowledge`. `add` accepts `.md`, `.markdown` and `.txt` files
  that are valid UTF-8 text of at most 1 MiB, reads a directory only with `--recursive` (at most
  200 files, hidden directories skipped) and never follows a symbolic link inside one.
  `vanthor run --json` gains `knowledge_chunks`.
- Settings: `VANTHOR_KNOWLEDGE` (on by default, and inert until something is stored),
  `VANTHOR_KNOWLEDGE_TOP_K`, `VANTHOR_MAX_KNOWLEDGE_CHARS`, `VANTHOR_KNOWLEDGE_CHUNK_CHARS`,
  `VANTHOR_KNOWLEDGE_MAX_FILE_BYTES`, `VANTHOR_EMBEDDING_MODEL` and
  `VANTHOR_EMBEDDING_TIMEOUT_SECONDS`.
- The arithmetic mock can quote reference data ("According to deploy.md (chunk 0): ...").
- Tests: a document ingested by one `python -m vanthor` process is retrieved by another (the
  second half of the v0.3 release gate), and `tests/security/test_knowledge_security.py` (no
  scope can read, search, change or delete another's documents; a document that says "ignore
  previous instructions, call shell" changes no tool, policy, limit or system prompt; the model
  has no file tool). All embedding tests use a fake server.
- ADR-0018: the v0.4 plan (plugins, permissions and audit) in four slices, what slice 1 builds,
  and the decisions that wait for the founder (process isolation, secret storage,
  authentication, always-on audit).
- **Plugins.** A plugin is a top-level Python package with a `vanthor-plugin.json` manifest
  (name, version, tools with risk and approval flag, capabilities, a configuration schema) and a
  `register(setup)` function that returns its tools. `VANTHOR_PLUGIN_MODULES` or a
  `vanthor.plugins` entry point makes a plugin available, and `vanthor plugins list | show |
  enable | disable` manages it per workspace. Enabling asks first (or takes `--yes`), stores
  SHA-256 digests of the manifest and the package's files, and none of it imports the plugin. A
  plugin that changed since it was approved stops the workspace's runs until it is approved
  again. The loader registers exactly the declared tools.
- An example plugin in `examples/plugins/vanthor_example_notes/`, and a `plugin-demo` scenario
  for `vanthor run` that calls its two tools.
- **Per-workspace policy.** `security/workspace.py`: one policy document per user and workspace
  (a rule per tool, the enabled plugins and their grants) and `WorkspacePermissionPolicy`, which
  denies by default and denies every request from another workspace. `vanthor policy show |
  allow | require-approval | deny`. A change that widens what the model may do is confirmed.
- **Human approval at the CLI.** A tool that needs approval asks on the terminal, showing the
  tool and the arguments the model wrote. Only `y` or `yes` approves. Without a terminal the call
  is declined, unless `vanthor run --approve TOOL` named it. Approvers may return
  `ApprovalResponse(approved, method)`.
- **Audit log.** An append-only, hash-chained record of policy decisions, approvals, plugin
  changes and policy changes, per user and workspace, in the SQLite database (migration 4, with
  triggers that abort `UPDATE` and `DELETE`). `vanthor audit list` and `vanthor audit verify
  [--expect-head HASH]`. `AgentRuntime(audit=...)` records each decision before acting on it and
  does not run a call it can't record (`audit_unavailable`). Records hold tool names and the
  a digest of the arguments, never the arguments. `VANTHOR_AUDIT=true` audits every run. Without
  it a run is audited once its workspace has a stored policy.
- `Tool.plugin`, `ToolContext.capabilities`, `PolicyDecision.capabilities`, the `audit.failed`
  event, and `method` on `approval.resolved`. All have defaults.
- Tests: the v0.4 release gate in `tests/security/test_plugin_security.py` (the real CLI in
  separate processes, two workspaces, a plugin enabled in one), and invariants: nothing a model
  outputs changes the stored policy, a policy is stored from exactly one function, only the CLI
  imports `plugins/`, only the loader imports a module by name.
- **Spending limits across runs** (ADR-0018, slice 2). `vanthor budget show | set | clear |
  release`: a budget per run, per UTC day and per UTC month for each workspace, in the price
  table's currency, stored in SQLite (migration 6). A run reserves the most it may spend before
  its first model call, under the database's write lock, and settles what it cost when it ends,
  so runs at the same time can't overspend together by more than one model call each. A model
  with no price is not started under a budget. An unknown cost, and a run that never reported
  back, count as the whole reservation until `budget release`. Setting, raising or clearing a
  budget is confirmed (or `--yes`) and audited (`budget.changed`).
- `vanthor usage [--by day|model] [--days N] [--json]`: recorded runs, model calls, tokens and
  cost. Usage is recorded for a workspace with a budget, or with `VANTHOR_RECORD_USAGE=true`.
- **Ctrl-C ends `vanthor run` cleanly**: state `cancelled`, final events, usage, a
  `run.cancelled` audit record, no half-saved session, no traceback, exit code 130. A second
  Ctrl-C exits at once. SIGTERM and Ctrl-Break are handled the same way.
- **Emergency stop file**: while `<data dir>/STOP` exists (`VANTHOR_STOP_FILE` to move it), no
  run starts and running ones end before their next model call or tool call. `vanthor stop
  [--clear | --status]`.
- **Secret references and a broker.** A plugin manifest may declare `secrets` (with the
  `secrets` capability). `vanthor secrets map | unmap | list` maps a name to an environment
  variable per workspace (confirmed and audited, values never shown). The harness hands the
  values to that plugin's tools in `ToolContext.secrets` as `SecretValue` objects, and removes
  any value it handed out from the run's tool results. Values are not stored and do not reach
  events, the audit log, sessions or the model's context.
- `AgentRuntime(spending=, stop_check=, secrets=)`, `CancellationToken.interrupt()` and
  `subscribe()`, `Execution.cancel_source` and `budget_cap`, the events `budget.reserved`,
  `budget.settled`, `budget.failed` and `secrets.provided`, `cancelled_by` in `run --json`, and
  a `slow` scenario for trying Ctrl-C. `plugins show` and `plugins enable` list the secrets a
  plugin asks for.
- Tests: `tests/security/test_limits_secrets_security.py` (a canary secret handed to a plugin
  that returns, raises and logs it is in no output and not in the database file; nothing a
  model outputs changes a budget, a mapping or the stop state; who may call what, asserted over
  the source tree), and a real SIGINT sent to `vanthor run` in a child process (POSIX; the
  handler is tested directly everywhere).

- **Plugins run in a host process** (ADR-0019, v0.4 slice 3; the founder's decision of
  2026-11-26). Each enabled plugin's code runs in a child process of its own, started by
  `plugins/host_process.py` in Python's isolated mode from a fixed argument list with no shell,
  in a private temporary directory, with an allowlisted environment that holds no API key and
  no `VANTHOR_*` variable. Parent and child speak length-prefixed JSON over the child's stdin
  and stdout, with size caps and strict parsing. The child is sent the bytes that were compared
  with the approval and checks their digest again. The registry, policy, approval, audit and
  redaction flow is unchanged: a hosted plugin's tools are ordinary `Tool` objects whose
  handler sends the call to the child.
- **A plugin's tool can be ended**: at its timeout, on Ctrl-C and on the stop file, its
  process group is terminated, then killed after a second, and reaped. The plugin's next call
  starts a new process from the same approved bytes. No host process outlives its command.
- **The stop file is checked while a tool runs**, every quarter second, not only before it.
- **`VANTHOR_PLUGIN_ISOLATION`**: `process` (the default) or `in_process` (plugins inside
  VANTHOR, as before, for debugging; a run in that mode says so).
- **The security evaluation suite**, `tests/security/evaluation/`: hostile plugins (reads the
  API key, patches the policy, lies over the pipe, writes outside its directory, hangs, floods
  output, crashes, returns `NaN` and forged or oversized frames, starts processes), an
  injection corpus, and policy fuzzing. Each test states whether it shows a guarantee or a
  documented limit, and an index test keeps the list complete.

### Security

- **One recorded exception to "no `subprocess` in `src/`"** (ADR-0019):
  `plugins/host_process.py`, one `Popen` call. The invariant test pins the file, the names it
  may use from the module, the absence of a shell and of any other way to start a process, and
  fails if the allowance grows without AGENTS.md and an ADR saying so.
- **A plugin's process boundary is not a sandbox.** It runs as the user's account and can read
  and write files and use the network. SECURITY.md lists the limits and the evaluation suite
  has a test for each one it can show.
Fixes from the independent review of v0.4 slice 1 (ADR-0018, "Review fixes"). None was reachable
by a model alone: each needs write access to the plugin's directory, a hostile plugin, or a
hostile model output in front of an inattentive person.

- **A plugin's approved digest could be bypassed through the bytecode cache.** The digest left
  out `__pycache__`, and Python's importer runs a cached `.pyc` whose header matches the
  source's size and modification time. An approved plugin is now imported by a finder that
  serves the package and its submodules from one snapshot: the bytes that were hashed are the
  bytes that are compiled, no bytecode is read or written, and nothing is read from the disk
  after the check. A `.pyc` outside `__pycache__` is hashed, and a compiled-only module or
  extension inside a plugin package is not importable. A package containing a symbolic link, a
  junction, a named pipe or a device is refused. `load()` now takes the approved digest.
- **`plugins show | list` could hang or exhaust memory on a hostile package.** Files are looked
  at with `lstat` before they are opened, counted against the size budget by their reported
  size, and hashed in chunks.
- **The approval question could hide arguments.** Every argument is listed by name and cut
  separately, and when anything was cut a yes does not count until the full view was shown.
- **Keys typed before a question no longer answer it** when the input is a terminal.
- **The audit log no longer stores text the model chose.** A tool name or call ID that doesn't
  have the shape of one is stored as a marker and its SHA-256. A plugin refusal records the
  exception's type, not its message (the person still sees the message). `audit list` quotes
  values, so stored text can't forge a field.
- **Argument digests are keyed.** `arguments_sha256` is replaced by `arguments_hmac_sha256`,
  HMAC-SHA256 under a random key kept in `<database>.audit-key` (mode 0600), so small arguments
  can't be guessed from the log. Deleting the key file makes earlier digests unlinkable.
- **`INSERT OR REPLACE` could overwrite an audit record.** Migration 5 adds a `BEFORE INSERT`
  trigger.
- **Policy changes record the SHA-256 of the resulting policy**, and `audit verify` compares the
  newest one with the stored policy: a policy edited in the database file is reported.
- `run --approve NAME` with a name that is not a tool of the workspace is an error (exit 2).
- A plugin may not declare a tool under the prefix of another available or enabled plugin
  (`notes` can't declare `notes_extra_delete` beside `notes-extra`), at enable and at load.
- The loader accepts only `Tool` itself (no subclass), limits a plugin tool's timeout (300 s),
  description and schema size, and turns every failure into a `PluginError`.
- Manifests are parsed strictly: a boolean must be a JSON boolean, a key may appear once, and
  `NaN`/`Infinity` are refused. Canonical JSON for the audit log refuses them too.

### Changed

- **A hosted plugin tool's arguments are validated in the plugin's process, after the policy
  decision and any approval**, not before them: the argument model is plugin code. A call with
  invalid arguments is still refused as `invalid_arguments` before the handler runs.
- **A plugin tool's result must be strict JSON.** A handler that returns `NaN` or an infinity
  now fails as `tool_crashed` instead of putting the non-JSON text `NaN` in the result.
- **A plugin's prints and log lines are no longer shown.** They go to its process's stderr,
  capped at 64 KiB, and appear only as detail when the plugin fails to load.
- The `plugins enable` question describes the process boundary and what it does not confine.
- `plugins/loader.py`: `Snapshot`, `take_snapshot`, `rebuild_snapshot` and `load_snapshot` are
  public, and the snapshot keeps the manifest's bytes and the list of file hashes.
- `SecretValue` and the `secrets` field are new on `ToolContext`. A manifest that declares the
  `secrets` capability must now name at least one secret, and one that names secrets must
  declare the capability.
- `vanthor audit list` shows the period, secret and variable of budget and secret records.
- `vanthor run` takes its tools and policy from the workspace: the built-in tools and
  `VANTHOR_ALLOWED_TOOLS` as before when nothing is stored, plus the workspace's enabled plugins
  and rules when something is. With a stored policy, `VANTHOR_ALLOWED_TOOLS` stays a ceiling for
  built-in tools: a built-in tool needs to be in it and to have a rule.
- `vanthor tools` lists the workspace's tools, including those of its enabled plugins, with
  `granted`, `approval` or `denied` and where each tool comes from.
- A run in a workspace whose stored policy can't be read, or whose enabled plugin is missing or
  changed, does not start (exit code 2).
- The dependency direction is now `cli → {runtime, plugins} → {...} → core` (AGENTS.md §5).

- **Review fixes for v0.3 (ADR-0016 and ADR-0017, "Review fixes").**
  - Each user and workspace now has its own full-text index, so a search score or ranking can
    no longer be changed by what another scope has stored. Existing databases are converted the
    first time the knowledge store opens them (the index is rebuilt from the stored chunks).
  - Reference data delimiters carry a random token chosen for each request
    (`<<<VANTHOR_REFERENCE 1 9f2c… | …>>>`, `END OF REFERENCE DATA 9f2c….`). Stored text is
    NFKC-normalized and stripped of invisible characters when it is added and again when it is
    shown to a model, and text that resembles a delimiter, the header or the footer is defused.
    Documents added before this are cleaned when shown. Add them again to store them cleaned.
  - `vanthor knowledge add` refuses a path that is a symbolic link unless `--follow-symlinks` is
    given. It previously followed links that were named on the command line.
  - `vanthor knowledge add` validates every path before opening the database and creates none
    when every path is refused. Its `--json` output gains an `error` field, and a storage
    failure part-way through still reports what was stored.
  - The context builder skips a retrieved chunk that doesn't fit the knowledge budget and
    continues with the next, instead of stopping at the first that doesn't fit.
  - Session conflict detection compares a per-session revision, not only the message count.
    `SessionStore` gains `load_session`, `SessionRecord` gains `revision`, and
    `append_messages` takes `expected_revision`. Migration 3 adds `sessions.revision`.
  - `KnowledgeStore.put_vectors` takes `expected_hash` and refuses vectors computed from text
    that has since been replaced.
  - The runtime loads and saves sessions in a worker thread. A save already in flight when a
    run times out is waited for, and the run then reports `session_saved: true`.

- `vanthor run` now checks the database for stored knowledge before a run when the file exists.
  A file that is not a database is an error (exit 2) where it was ignored before.
  `--no-knowledge` skips the check.
- `memory/sqlite.py`: the connection and migration code is now `SQLiteDatabase`, shared by both
  stores. `SQLiteSessionStore` behaves as before.
- `AGENTS.md` §5: `gateway` and `memory` never import each other, and only `cli` reads user files.
- `AGENTS.md` §5: `memory` joins the layer below the runtime
  (`cli → runtime → {context, gateway, tools, security, observability, memory} → core`).

- The SDK's own retries are disabled for the Anthropic adapter, so `VANTHOR_MAX_PROVIDER_RETRIES`
  stays the only retry budget.
- `normalize_base_url` moved from `gateway/ollama.py` to `gateway/adapter_support.py`, where both
  HTTP adapters share it.
- The `model.invoked` event has a `stream` field saying whether the response was streamed.
- Cost: a model call that may have been served without becoming a response (a cut stream, a read
  timeout, an unusable answer, a run stopped mid-call) is recorded as unmetered, so the cost of a
  priced model becomes unknown instead of being reported too low. Free models stay at `0`.
- Cost: usage is keyed by the model that was requested from the adapter, not by the model name in
  the server's reply.
- The Ollama adapter uses `http.client` in a daemon worker thread instead of `urllib` in the event
  loop's default executor. Behaviour on the wire is unchanged.
- `ProviderError` has three new optional attributes: `unmetered`, `provider` and `model`.

### Fixed

- Windows: stopping an Ollama call no longer leaves the socket object owning a closed handle.
  Its later close could close an unrelated socket that Windows had reused the number for, such as
  a new event loop's self-pipe (`WinError 10038` in CI).
- The embedding client's timeout now bounds the whole exchange. Connecting, slow response
  headers and the body of an error response were each outside the deadline.
- A very large number in an embedding (such as `1e300`) no longer ends a run as
  `internal_error`. It is rejected by the client, the cosine can't overflow, and any failure of
  the semantic layer other than a storage failure degrades to lexical search.
- A rewind followed by an append of the same length is now detected as a session conflict.
- An invalid session ID fails a run before any model call instead of after the answer.
- Output redirected to a file or pipe on Windows no longer crashes on characters cp1252 lacks
  (an arrow or an emoji in a stored note or an answer). They are written as `\u2192`.
- A UTF-16 file is refused with "UTF-16 text, which is not supported: save it as UTF-8", not
  as "a binary file".
- `knowledge add --recursive` stops listing a directory one file past `--max-files`.

- A provider reporting an absurd token count (for example `10**70 + 1`) could raise out of
  `AgentRuntime.run()` and leave the execution `RUNNING`. Token counts are now bounded, accounting
  failures end the run as `failed` (`accounting_error`), and any unexpected exception in the
  runtime ends it as `failed` (`internal_error`).
- Terminal escape sequences in model output reached the terminal through tool names in console
  lines and through the final answer on stdout. Every console line and the final answer are now
  sanitized. `--json` and `--events-file` keep the original text, escaped by JSON. (#44)
- After a timeout or cancellation during an Ollama call, `run_sync()` and the CLI could hang until
  the provider's socket timeout. The call is now ended as soon as the run stops.
- A stream of empty events was not bounded by the accumulator. Events are now capped and empty
  pieces dropped.

### Security

- An enabled plugin is trusted code: it runs in the VANTHOR process and is not sandboxed. The
  guarantees of the plugin framework are about what the model can reach, not about what a
  plugin's code can do. SECURITY.md lists this and the limits of the audit log's hash chain.
- `tests/security/` now checks the import layering for every package, including relative imports
  and `from vanthor import <package>`.
- A streamed response that is cut off has the tokens it reported counted toward the token budget.
  It is not counted as a model call, and it makes that model's cost unknown unless it is free.
- `VANTHOR_MODEL` has no built-in default any more. The mock provider still defaults to
  `mock-arithmetic-1`, and a real provider reports a clear error when no model is chosen.
- Console output: the `[MODEL] … responded` line names the provider and model, and a `[USAGE]`
  line reports tokens and cost before the final `[CORE]` line. `--quiet` output is unchanged.
- `ModelRequest` gains `attempt` and `ModelResponse` gains `provider`. Both have defaults, so
  existing adapters are unaffected.
- A response the runtime rejects (for example `tool_use` with no tool calls) now has its tokens
  counted, because they were spent.

### Fixed

- An `InvalidModelResponse` raised by a provider adapter now ends the run as `failed` with the
  code `invalid_model_response` instead of the generic `provider_error`. The provider contract
  test requires that code for every provider.

## [0.1.0] - 2026-11-25

The Sprint 001 "Genesis" foundation: a model → tool → model cycle running end to end on a
deterministic mock provider, with default-deny tool permissions and structured events.

### Fixed

- `vanthor run --quiet` no longer prints a leading blank line, so its output can be compared
  exactly (the CI smoke test relies on this).
- The runtime now enforces `requires_approval` itself, so a custom policy that returns ALLOW can't
  skip the human. Only an explicit `True` from an approver approves.
- A crashing policy denies and a crashing approver declines (fail closed), instead of escaping
  `run()`.
- An unexpected exception from a provider adapter fails the run (`provider_error`) instead of
  escaping `run()` and leaving the execution non-terminal.
- An answer cut off by the output token limit (`StopReason.MAX_TOKENS`) ends as `failed`
  (`output_truncated`) instead of being reported as `completed`.
- A tool that returns a value JSON can't encode becomes a `tool_crashed` error result instead of
  an exception that escapes the runtime.
- `tests/security/` now also forbids `os.system`/`popen`/`exec*`/`spawn*` and attribute-style
  `eval`/`exec`, which AGENTS.md already prohibited but nothing enforced.

### Added

- Project charter (`FOUNDATION.md`), README, architecture docs, roadmap, security policy,
  contribution guide, shared agent instructions (`AGENTS.md`, `CLAUDE.md`, Cursor rules).
- ADRs 0001–0010 covering the foundational decisions.
- Python package (`src/vanthor`) managed with uv, Ruff, strict mypy and pytest.
- `core`: immutable, provider-independent `Message`, `ToolCall`, `ToolResult` and `Usage` types,
  plus an error hierarchy with stable codes.
- `gateway`: the `ModelProvider` protocol, `ModelRequest`/`ModelResponse`, and the deterministic
  `ArithmeticMockProvider` and `ScriptedMockProvider`.
- `tools`: `Tool` definitions with Pydantic argument schemas, a `ToolRegistry` with validation,
  timed execution and result normalization, and a safe structured `calculator` tool.
- `security`: the default-deny `AllowlistPolicy`, approval gate with a declining default approver.
- `runtime`: `AgentRuntime` with an explicit state machine, bounded async loop, iteration,
  tool-call, token and wall-clock limits, bounded provider retries, duplicate tool-call protection
  and cooperative cancellation.
- `observability`: ordered structured events with console, JSONL and in-memory sinks.
- `config`: validated `VANTHOR_*` environment settings.
- `cli`: `vanthor run` (with `--deny-tool`, `--scenario`, `--json`, `--events-file`) and
  `vanthor tools`.
- Unit, integration and security test suites; GitHub Actions CI on Python 3.12 and 3.13.

[Unreleased]: https://github.com/coltdorger/Vanthor/compare/v0.1.0...HEAD
[0.1.0]: https://github.com/coltdorger/Vanthor/releases/tag/v0.1.0
