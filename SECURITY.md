# Security policy

Security is a foundational requirement of VANTHOR, not a later phase (FOUNDATION.md §15).

## Reporting a vulnerability

This is a private repository. Report suspected vulnerabilities **privately** to the repository
owner, either through GitHub's *Report a vulnerability* (Security → Advisories) or by direct
message. Don't open a public issue. Include reproduction steps and the affected commit.

## Security model

| Principle | How it is enforced today |
|---|---|
| **Least privilege / default deny** | Tools run only if a `PermissionPolicy` grants them. `AllowlistPolicy()` grants nothing. The runtime requires an explicit policy |
| **Exposure ≠ permission** | A tool must be registered, exposed to the execution, *and* granted. Unexposed tools are invisible to the model |
| **Human approval** | `REQUIRE_APPROVAL` decisions go to an `Approver`. The CLI's asks on the terminal, shows the tool and the arguments the model wrote (sanitized), and takes only `y` or `yes`. Without a terminal every request is declined, unless the operator named the tool with `run --approve`. Destructive tools must require approval, and a tool that declares `requires_approval` asks whatever the policy says. Every argument is listed by name and a long value is cut on its own, so one argument can't push another off the screen. If anything was cut, a yes does not count until the arguments were shown in full. Keys typed before the question appeared are discarded |
| **Per-workspace policy** | Each user and workspace has its own policy document: a rule per tool (`allow`, `approval`, or none, which denies) and the plugins enabled there. The evaluator denies any request that names another workspace. Only `vanthor policy` and `vanthor plugins` change a policy, a widening change is confirmed by a person, and every change is written to the audit log in the same transaction (ADR-0018) |
| **Plugins** | A plugin's tools exist only in a workspace where a person enabled it, after being shown its manifest. The grant pins the manifest and the package's files by SHA-256, and a plugin that changed is not loaded until it is approved again. The loader registers exactly the declared tools, with the declared risk and approval flag. A plugin's `register` gets its name and configuration, never the registry, the policy or the runtime. **What is hashed is what runs:** an approved plugin is compiled from the bytes that were hashed, never from a bytecode cache, and a package with a link, a named pipe or a device in it is refused. A tool name under another known plugin's prefix is refused. **An enabled plugin is trusted code:** see the limitations below |
| **Plugin host process** | Only interactive foreground `run`, `chat` and `tools` can load enabled plugins. Workers omit both execution modes. The default mode uses a separate child for each plugin (ADR-0019, ADR-0030). The child is started from an argument list with no shell, in Python's isolated mode, in a private temporary directory, with an environment built from a short allowlist: no API key, no `VANTHOR_*` variable, and proxy settings only for a plugin granted `network`. It is sent the bytes that were compared with the approval and checks their digest itself. Everything it sends back is size-limited and strictly parsed, and a tool's name, risk and approval flag come from the approved manifest, not from the child. On timeout, interrupt or stop the host is ended. Descendants may survive, especially on Windows. The registry, policy, approval, audit log and redaction are unchanged: the host is only where the handler runs. **It is a process boundary, not a sandbox:** see the limitations below |
| **Audit log** | Policy decisions, approvals, plugin changes and policy changes are appended to a per-workspace, hash-chained log in the database (`vanthor audit list`, `vanthor audit verify`). It holds tool names and a keyed digest (HMAC-SHA256) of the arguments, never arguments or results, and no free text the model chose: a tool name or call ID that doesn't look like one is stored as its hash. `audit verify` also checks that the stored policy is the one the log last recorded. With a log configured, a tool call whose decision can't be recorded is not run |
| **No self-escalation** | Policies, limits and exposed tools are fixed when the execution starts. Nothing the model or a tool emits can change them |
| **Untrusted content** | Model output is validated, and tool arguments are schema-checked. Tool results are returned as data, and the system prompt says so |
| **Spending limits** | A workspace can have a budget per run, per UTC day and per UTC month (`vanthor budget`). A run reserves its share before it calls a model, under the database's write lock, and is held to it, so runs at the same time can't spend the same remainder. **A cost limit is asked before each model call** (Phase 1, B10, 2026-12-21; ADR-0012, amendment of that date): the most the call can cost is computed from the request's size and output limit at the dearest price among the models that may answer, and a call that could pass the limit is not made. A model without a price is not called under a limit or a budget, and an unknown cost counts as the whole reservation: unknown is never zero. Setting, raising or clearing a budget is confirmed by a person and audited |
| **Stopping** | Ctrl-C ends a run as `cancelled` with its events, usage and an audit record, and no half-saved session. A second Ctrl-C ends the process. While a file named `STOP` is in the data directory (`vanthor stop`), no run starts and running ones end before their next model or tool call, and a tool that is running is cancelled within a moment. A plugin's tool is then really ended: its process is killed. A stop check that can't be made counts as a stop |
| **A tool call that ended without an answer is not repeated without a person** | ADR-0031 (Phase 1, B10 part B). A tool that is not `read_only` can end in a way that says nothing: past its timeout, with an unplanned error, or cut off by a stop or a dead process. What it changed is then not known. **In the run:** a later call of the same tool needs a yes typed at a terminal, whatever the policy says about the tool; the runtime itself requires the approval's method to be `interactive`, so an approval stored beforehand (`--approve`) does not cover it, and in a worker the call is refused (`effect_unknown`). **In the queue:** a worker writes each such call to `agent_task_effects` before the handler starts (no record, no call: `effect_unrecorded`), under its claim on the task. A run that would be tried again and left such a call behind makes its task `failed (effect_unknown)` instead, and so does a worker that died inside one. **By a person:** `vanthor agents task` shows the calls, `vanthor agents retry` refuses, and `vanthor agents retry ID --effects-reviewed` asks at a terminal with no `--yes`; the audit record says who looked. A later run of the task is told of the calls in the harness's own words. Exempt: a tool that declares `repeat_safe` (only Forge's `repo_write`; a plugin's declaration is ignored). **Limits:** VANTHOR does not find out whether the change happened, the block is per tool name (a different tool that does the same thing is not held), a foreground `run` or `chat` has the in-run rule only, and a person can say yes without looking. Tested in `tests/integration/test_effect_unknown.py`, `tests/unit/test_task_effects.py` and `tests/integration/test_cli_effects.py` |
| **Background agents** | An agent exists only after a person confirmed it (`vanthor agents create`, audited with its tools and the hash of its configuration), gets only the tools it was given, and runs under limits stored with it. `vanthor agents run-due` builds each run with the same code as `vanthor run`, so the workspace policy, the budget and the stop file apply unchanged. Two things differ, both towards caution: **nobody is ever asked** (a tool that needs approval runs only if it was approved for that agent beforehand, and is declined otherwise, also on a terminal), and **the audit log is always on**. A task is claimed under the database's write lock with a lease and a random token that every later write must name, so two workers can't hold one task and a worker that lost its claim can't overwrite what happened since. Claims, ends and recoveries are audit records written in the same transaction. Only the commands a person types can create an agent, queue a task or approve a tool: nothing below the CLI can reach the registry or the queue (ADR-0020). **A schedule** (`vanthor agents schedule add`) is confirmed and audited the same way, with a digest of its objective keyed with the audit key, and so is changing or enabling one. A schedule whose tasks fail five times in a row is switched off by the worker, and only a person switches it on again. Each firing becomes exactly one task, made under the write lock with its audit record and backed by a unique index, and that task then meets every control above. Nothing is queued while the stop file exists. `vanthor agents work` is a foreground loop, not a service: no listener, no child process, no input read. **A trigger** (`vanthor agents trigger add`) is confirmed and audited the same way. It queues a fixed objective for another agent in the transaction that ends a task, and passes nothing of that task on, so model output can't choose the next agent, its tools or its request. A chain of triggers is at most 3 follow-ups deep and 10 tasks, and a bound that is reached is an audit record. **Each background run's events are stored** for `vanthor agents log`: every string of an event is cleaned with the secrets broker's redaction (every secret of the workspace, and the harness's own credentials) before it is cut to size and stored, and so is the task's stored answer. Only the worker that holds a task's lease can write its log |
| **Delegation between agents** | A run can queue work for another agent only through the `delegate` tool, which exists only in a background run and speaks for the one task its worker holds (ADR-0021). **The model chooses a name out of a list a person stored** for that agent (`agents create \| update --delegate-to`, confirmed and audited), and writes the request. Everything else is decided by the queue in one transaction with the audit record: the tool must also be given to the agent, and allowed for the workspace like any built-in tool (a rule in its stored policy, or `VANTHOR_ALLOWED_TOOLS` where it has none). **Authority only narrows:** delegated work gets the tools and pre-approvals both agents have and the smaller of every limit, stored with the task and applied when it runs, and it is paid for by the agent the tree began with. When it runs it is narrowed once more by what every agent above it may do *then*, so authority taken from an agent is taken from the work queued on its behalf, and work whose delegation was withdrawn is failed, not run. **Work is bounded:** 2 deep, 3 per run, 4 per task, 8 tasks per tree, and never an agent already above the task. Every count is of stored rows, which no retry, cancel, prune or trigger changes: nothing in `src/` updates or deletes a delegation's row. **Waiting is bounded where a person says so:** an agent can be stored with a time its tasks wait for what they delegated (`--wait-at-most`). The moment is worked out by the queue, written with the child and never moved, and past it the asking task's run is shown the child's status and no answer. **A delegated run is held to both agents' budgets:** the agent the tree began with pays, and the agent that runs the work is counted too, in the same reservation. A delegated task belongs to its parent's trigger chain, so triggers and delegations together lead from one queued task to at most 10 more, 3 follow-ups deep: a trigger can't turn one tree into the next without end. A refusal is an audit record (`delegation.refused`) with a reason from a fixed set: the model is told it in the harness's words, never in another agent's or a stored text's. **An answer from another agent is untrusted:** it is cleaned of secrets, cut, and shown in a frame marked as data, each text between delimiters that carry a token chosen for that request, to a run whose tools, policy and limits were fixed before it read it. Nothing below the CLI can open the delegation store, and only the worker builds the tool |
| **Independent verification** | A person can name a verifier for a delegating agent (`agents create \| update --verify-with`, confirmed and audited, ADR-0021 section 17). **The harness, not a model, queues the check**, in the write that completes a delegated task: the `delegate` tool has no argument for it, and nothing a model writes can cause, prevent or redirect one. **The verifier has no part in the work:** the queue refuses the agent that did it, the agent that asked for it, every agent above in the tree, and every agent whose own work is below the work (the answer is built on it). **It can only read:** a check runs under the limits of the work it checks, narrowed by every agent above as stored then, with no tool, no approval and nobody to delegate to, taken out both in the ceiling stored with it and by the worker. **"Accepted" has one source:** every check has a random token of its own, chosen by the harness after the work was answered, stored with the check and stated to the verifier outside every delimiter. The verifier's answer must end with exactly `VERDICT <token>: accepted`, `VERDICT <token>: rejected` or `VERDICT <token>: unsure`, and nothing before that line may mention a verdict or the token. A line without the token is the work's own, also when the checker quotes it last. The word "verdict" is hyphenated in every delegated text a model is shown. The token is in no record and no view. Anything else is stored as `unsure` and marked as not readable. The verdict is read once, stored once (`agent_verdicts`: one insert, no update) and recorded (`verification.verdict`, the word and the tasks, never the reason). **A verdict causes nothing:** no retry, no trigger, no cancel, and nothing the queue decides reads it. The asking task's next run is shown the word on a delimiter line with the request's token, and the checker's reason (300 characters, cleaned, cut) as data. A check counts in its tree's 8 tasks and its chain's 10, and against the budget of the agent the tree began with. A check that was due and not queued is a `verification.skipped` record, also when the step that would have queued it failed. Switching a verifier off, or changing who checks, cancels the checks queued for it in the same write, so a queued check nobody will run holds no task |
| **Proposed knowledge and conflicts** | A model's text reaches project knowledge only as a proposal a person accepts (ADR-0021, section 18). **The harness, not a model, proposes**: in the write that completes a delegated task, when the agent that asked is stored with `--propose-knowledge` (confirmed and audited). There is no tool and no argument for it, and the proposal is the whole answer or nothing (at most 16,000 characters, only characters a terminal draws, 50 waiting, once per text). Secrets are removed from the text after it is put in a document's form, and the store changes no character of it. A proposal is in a table no retrieval reads. `vanthor knowledge proposals accept ID` shows the text between token-carrying delimiter lines, marked as written by a model, asks, and stores document, decision and audit record in one transaction, after comparing the text's SHA-256 with what was shown. One proposal per command, no automatic accept, and `--yes` only with all 64 characters of `--sha256`, which only `show` prints, with the text and computed from it. Each line of the text is printed behind a gutter. The title is the harness's or the person's. Audit records hold a keyed digest, never the text. Answers of one task's children to the same request text that differ (compared strictly) are shown together and marked on a delimiter line. **The harness does not choose**, holds nothing back and stores nothing about it. `tests/security/test_context_gate.py` |
| **Engineering assignments: only a person approves** | A person registers a dedicated checkout and the paths that may ever be written there, stores a requirement, and approves it (`vanthor forge`, ADR-0022, section 15). **No tool and no model can register, create, approve, cancel or change any of it**: only `cli/forge.py` reaches the store's methods that do, and the runtime and every tool name nothing of Forge. A requirement is written once and no statement changes it. An approval is checked under the write lock against what the person was shown: the SHA-256 of the printed text, the revision of the registration, the revision of each agent whose tools were printed, and that no other assignment holds the checkout or one inside or around it, in any workspace. **A gate needs a person at a terminal** (ADR-0026, decision 13, built 2026-12-09): `forge assign approve`, `forge plan approve`, `forge push`, `forge fix` and `forge repo sandbox NAME` (setting the mark) ask only where the input and the error stream are both a terminal, and refuse `--yes` before anything is looked up or shown. Until then each took `--yes` (the four gates with the `--sha256` the matching `show` prints), which a coding agent with a shell beside VANTHOR could type as well as a person. Their audit records now say `confirmation=interactive` and never `preapproved`. `--sha256`, which only `assign show` prints, together with the text, is still taken as a pin that can only refuse. A refused approval undoes its step and leaves a `forge.refused` record. The requirement may have been pasted from anywhere, so it is held to what a terminal draws and printed as data: behind a gutter, between delimiters with a fresh token. The command breaks long lines itself at 72 columns and puts a gutter on every row, so on a terminal 80 columns wide no part of a pasted text is drawn at the margin, where the command's own lines start. A path pattern can't name `.git` at any depth or in any case, a wildcard in a writable pattern never matches a hidden name, and protected paths are matched in any case. One stored cell that is not text is one row shown as not valid, not a failed command. Audit records hold names, a commit, counts and keyed digests: no text, no path. **VANTHOR never runs git**: which commit a checkout is at is read from plain files, read-only, with no link followed anywhere on the way to a file, without waiting on a FIFO, and nothing read is passed on except a commit and a branch name. A `.git` file that leads nowhere readable gets one sentence, which does not say what exists on the machine. **By default nothing acts on an approval**: no task, no agent run, no write. Only where `VANTHOR_FORGE_RUNS` is set (off by default, next rows) does an approval queue a task. `cli/forge_run.py` is the one other module that opens the store, for the worker, and it can approve nothing. `tests/security/test_forge_gate.py` |
| **Engineering assignments: file tools confined to one checkout, and off by default** | Four tools exist for a model to list, read, search and write files of an approved assignment's checkout (ADR-0022, section 16). **One module builds them, and only where `VANTHOR_FORGE_RUNS` is set, which it is not by default** (next row): elsewhere they are in no registry, no agent can be given one and no policy rule can name one. Whether a model gets them at all is the founder's decision (decision 7), and it is still open. What they are held to: a path is refused, never repaired, if it is not relative and spelled in ASCII letters, digits, `.`, `_` and `-` (which refuses traversal, absolute paths, NUL, and every Unicode lookalike), if a part is `.git` in any case, if it is on the list that is never read (`.env*`, keys, certificates, what a person added), and for a write if it is protected (today's built-in list and the approval's, in any case) or under no pattern a person listed as writable. **No symbolic link is followed anywhere on the way**: each part is opened from the directory before it with `O_NOFOLLOW`, and what was opened must be a regular file with one name (no hard link). There is no tool that deletes, renames, moves, changes a mode or takes a command. Every write is checked again by the store under its write lock, and is recorded as an intent before the file is touched (ADR-0029): the row and the audit record are committed only after the file was written and read back, and a write that was interrupted in between blocks further writes, export, push and the release of the checkout until `vanthor forge changes ID --reconcile` has recorded or dropped it, or a person at a terminal has ended it with `--abandon` (neither ever edits a file, both need the role that may cancel, and both leave a record). What a write is held to: the hash of the file before must be the hash the model read and the hash the change set last recorded, within 200,000 bytes per file, 40 files, 1,000,000 bytes and 400 writes per assignment. A refusal leaves a `forge.refused` record with a word and never the path. A person sees the result as a diff built by the harness (`vanthor forge show`), printed as untrusted text, with the SHA-256 of the patch, and `forge export --sha256` writes that patch and no other, to a new file outside the checkout |
| **Engineering assignments: a run only behind a switch, a plan a person approves, and a look at the checkout** | ADR-0022, section 17. **`VANTHOR_FORGE_RUNS` is off unless somebody sets it.** With it off, the four tool names are not tools, an approval queues nothing, a plan can't be approved, and the worker does not run an assignment's task (`forge_runs_off`, no model call). With it on, a write still needs the tool among the agent's stored tools, **a policy rule a person stored** (the four tools are in no workspace's default policy, so naming them in `VANTHOR_ALLOWED_TOOLS` allows none of them), `VANTHOR_ALLOWED_TOOLS`, `repo_write` approved for the coder beforehand, a writable pattern, an approved requirement and an approved plan; each of the first four has a test in which it alone is missing. **A stage runs only with a model on this machine** (the mock provider, or Ollama at a loopback address), **unless its repository is the one a person marked as the sandbox** (founder decision 5, 2026-12-01: "yes, sandbox repo only"; `vanthor forge repo sandbox NAME`, which asks first (a person at a terminal, `--yes` refused) and writes `forge.repo.sandbox`). Any other provider is refused at both gates and by the worker (`provider_not_local`) unless the repository is marked now and the assignment was approved while it was. **Clearing the mark (`--clear`) is an emergency stop for every assignment approved as the sandbox's**: no run of it is started, with any provider (`sandbox_cleared`), and a run that is going on is refused every further read and write of the checkout, because the store asks before each call of a file tool. Setting the mark is bound to the registration that was shown (its revision, compared under the write lock), and the record holds that revision and the registration's keyed digest. There is no setting for it, a registration never sets the mark, and a workspace has at most one sandbox. **A task is an assignment's only because the write that approved queued it**: no objective, agent or argument makes one, and a task a person queues for the same agent has no file tool. The planner's run has the three tools that read, the coder's the four, and **neither has any other tool** (no `delegate`, no plugin's). No stage runs beside a plugin's tool that bears one of the four names, and `plugins enable` refuses such a plugin. **The plan is model-written text and a second gate**: stored unchanged or not at all (an empty, over-long or not-drawable answer fails the stage: nothing is cut or cleaned after the secrets were), printed as data like a requirement, and approved only by a person, bound to its whole SHA-256, checked under the write lock with the registration, the coder and the commit. **Before every run of a stage, planning or working, the checkout's commit is read again**, read-only, and one that is not the approved commit starts no run and fails the assignment in the same transaction (`checkout_moved`). **A write belongs to one run**: the store refuses it unless the writing task is the stage's, the caller holds that task's current lease token (which no model sees and nothing stores), and the look at the checkout was made for that very run, and only in the state `working`. The tools that read ask the store before each call, so a cancel or a removed repository stops a running stage at its next call. A run that was refused is final: the assignment fails, and the task is not tried again whatever attempts it has. An assignment whose coder wrote nothing is `failed`, not `ready`. An assignment moves inside a stage only by the store reading its own rows: no caller and no model text names a state. Each of these writes has its audit record in the same transaction, and a refusal is recorded after its step was undone. `forge export` needs the hash of the patch that was shown. `tests/security/test_forge_run_gate.py`, `tests/integration/test_cli_forge_run.py` |
| **Engineering assignments: GitHub is written to only by a command a person types** | ADR-0022, section 20. `vanthor forge push ID` sends a ready assignment's change set to **one linked, private GitHub repository** as one commit on `vanthor/ID` and one **draft** pull request. It shows everything that will be sent, asks a person at a terminal (`--yes` is refused; `--sha256` pins the patch that was looked at), writes an intent record (`forge.push.started`), and only then makes its first request to `api.github.com`. **No worker, tool or model can cause a request**: one module speaks to GitHub (`forge/github.py`), one command imports it, and it can make the calls of one pinned list, with no merge, force, delete or PUT among them, over verified TLS, following no redirect and using no proxy (slice 5 has ten calls; slice 6 added three reads of GitHub Actions and one PATCH, the row below). Only the repository a person marked as the sandbox is pushed from. **The token** is a fine-grained one for that repository (a classic token is refused), named by a person as an environment variable (`forge repo github --token-env VANTHOR_..._TOKEN`). VANTHOR stores the name. The value is read by `forge push` only, from the process environment or, failing that, from the one line of `.env` in the directory the command is run in (read by hand: nothing is expanded, executed or loaded, and never from inside a checkout). It is in no row, audit record, event, log, exception or output, GitHub's error text is cut and cleaned of it, and if the variable is exported where the worker runs, its value is removed from anything a background run stores (a token that is only in `.env` is not known to the worker at all: it does not read that file, and no file tool can). Everything GitHub answers is treated as untrusted: shapes are checked, IDs are recomputed, and the pull request's address is built from stored names. No model's text is in the commit message or the pull request; the requirement is there as data in a code block, and the title can't mention anyone. `tests/security/test_forge_push_gate.py` holds the shape |
| **Engineering assignments: tests run on GitHub's CI, and VANTHOR only reads the result** | ADR-0022, section 21 (founder decision 1: no test is run on this machine). `vanthor forge sync ID`, typed by a person, **reads** how the workflow runs of the pushed commit ended, with GET calls only (the Actions API, which the fine-grained token's `Actions: read` covers; no new permission), and records passed, failed, not finished or none found. It starts, re-runs and cancels nothing, and no worker, model or schedule can cause it. **What CI reported is untrusted text**: names chosen by a workflow file and, with `--logs`, the end of a failed job's log, which is output of code a model wrote. It is made plain ASCII, then cleaned of this machine's secrets, then scrubbed of what has the shape of a credential, and only then cut (names and logs whole until then: a cut before the clean can leave a piece of a secret), to 8,000 characters, stored in one column, and printed only as data behind a gutter; no name from GitHub is printed as a line of VANTHOR's own. The audit log has its length and a keyed digest, not the text. **`--logs` contacts a second host** (GitHub's log storage, on a short allowlist), from a module that is never handed the token, follows no redirect and caps what it reads. **A fix round** (`vanthor forge fix ID`, at most three) is started by a person who was shown that text and gave its hash; the coder gets it between delimiters as data, with the same four file tools, writable patterns, protected paths (`.github/**`), policy rule and approval as before, and nothing more. **Its push** (`forge push` again, shown and asked as the first) adds one commit whose only parent is the commit VANTHOR pushed before, by the one PATCH on the list, sent with `force: false` to a branch under `vanthor/` only: a branch someone else pushed to, or a pull request that was merged, closed, marked ready for review or given auto-merge, gets nothing, and no fix round is started for one that was not open when CI was read |
| **Bounded execution** | Iteration, tool-call, token and wall-clock limits, per-tool timeouts and bounded retries |
| **No dangerous primitives** | No `eval`/`exec`/`pickle` in `src/`, and no `subprocess` except in one named file: the one that starts a plugin's host process (ADR-0019: one call, no shell, a fixed command). `tests/security/` enforces it, and pins the exception so that it can't grow unnoticed. (A second file, which ran the Claude Code CLI as Forge's coder, existed from 2026-12-11 to 2026-12-15: ADR-0026, removed under ADR-0030, the row below.) No shell tool exists, and no filesystem tool is available to any run: the model can't read a file, only be shown chunks a person stored. (Four file tools for an approved engineering assignment are built and switched on for nobody: the row above) |
| **Contained failures** | Tool crashes return a generic error to the model, so internal details aren't leaked |
| **Observability** | Every step (validated, allowed, denied, approval) is also a structured event, and can be written to JSONL. That stream is for watching a run. The audit log above is the durable record |
| **Stored conversations** | Saved only when asked. Every record is keyed by user and workspace and no query crosses them. Stored rows are validated on load, system messages are never stored or replayed, and only conversation content is written (ADR-0016) |
| **Stored knowledge** | Only a person's command stores documents: `vanthor knowledge add`, from files a person names, and `vanthor knowledge proposals accept`, for one proposed answer (next row). Files: text and Markdown, UTF-8, size-capped, no symbolic links followed (inside a directory never, a named link only with `--follow-symlinks`), stored NFKC-normalized without invisible characters. Each user and workspace has its own full-text index, so search scores say nothing about anyone else's documents. Keyed by user and workspace like sessions. Retrieved chunks reach the model as a delimited, attributed reference message, never the system prompt, and nothing else reads them: tools, policy and limits are fixed before retrieval. Events carry document IDs and scores, not text. Embeddings are float arrays, never pickle (ADR-0017) |
| **Secrets** | Only from environment variables. `.env` is git-ignored, and `.env.example` holds placeholders only. A plugin is handed a secret by name: its manifest declares the name (and the `secrets` capability), a person maps the name to an environment variable for one workspace (`vanthor secrets map`, confirmed and audited), and the harness passes the value to that plugin's tools at call time as a `SecretValue` that masks itself when printed. Values are not stored and are not written to events, the audit log, sessions or the model's context. Values a run handed out are removed from its tool results. `VANTHOR_*` and a model provider's variables (`ANTHROPIC_*`, `OPENAI_*`, `OLLAMA_*`) can't be mapped |
| **OpenAI-compatible endpoints: a named address, a key by the name of its variable** | ADR-0024, section 4. An endpoint exists only in a file a person wrote (`VANTHOR_ENDPOINTS_FILE`): **there is no default address**, and the default provider is still the mock. **The file holds no key**, only the name of a variable shaped `VANTHOR_<NAME>_API_KEY`, and a file that seems to hold a key is refused without quoting it. The value is read in one function at the moment a provider is built: from the environment, or, only for a command a person typed, from one line of `.env` in the working directory (read by hand, nothing loaded). The background worker reads the environment only. The key is put in the `Authorization` header and nowhere else, is removed from a host's error text before that text is quoted, and from everything a run stores. An address must be `https://` unless it is written as this machine, and then the adapter checks that the connection really ended on this machine before it sends. The adapter is written on `http.client`: no redirect is followed, no proxy variable is read, one request has one deadline. Tool arguments a model wrote are a JSON object or the answer is refused, and a streamed tool call can't be acted on before the stream has ended. **What this does not do**: it does not make the key safe on disk (a keyring is still open, ADR-0018), it can't see whether a server on this machine forwards to a hosted model, and it does not check a host's data terms: every endpoint counts as hosted for an engineering assignment, so only the sandbox repository's text is sent to one |
| **The assistant: a conversation that remembers, and two tools that ask** | ADR-0024, sections 14 and 19 (founder decisions 13 and 17). `vanthor chat` is a run like any other (policy, audit log, budget, limits and stop file unchanged), with memory in three kinds: **facts** a person approved, stored word for word (500 characters, 2,000 per workspace); **summaries** of older turns, written by a model in a run of its own that has no tools and no session, cleaned of known secrets and cut to 2,000 characters; and **older turns found again** for the line just typed. **All of it is sent as data**: in a user message, never the system prompt, each text between delimiter lines that carry a token chosen for that request, with anything in a text that looks like a frame made harmless, inside fixed caps (a total of 48,000 characters by default; the caps are constants). **Only `vanthor chat` and `vanthor memory` read the tables**: the worker, Forge and `vanthor run` name none of them, and a recalled turn is searched only by the conversation it came from. **A person can see, correct and delete everything** (`vanthor memory`): delete removes the rows and their embeddings, and the audit log keeps a keyed digest and never a text. No tool lists, edits or deletes a memory. **Two tools exist only here**, `remember` and `hand_off`, and each asks at the terminal every time: the chat's policy has no path that allows one without a question, whatever is stored, and there is no `--approve`. The person is shown the exact text; a text with a known secret or a character a terminal would not show is refused, never repaired. `hand_off` queues one ordinary task for an agent a person put on a list (`vanthor chat allow`, confirmed and audited), once per turn, five open at most, never for Forge. Its answer comes back once, as untrusted text in the frame a delegated answer has, and only from the task the hand-off queued. `tests/security/test_assistant_gate.py` **Review fixes (section 19.10):** summaries and recalled turns are used only while the message their mark ends at is still stored, so memory of a deleted or rewound conversation does not come back when a new one grows (it stays unused until `vanthor memory forget --session`); `--deny-tool` removes any tool, and since ADR-0033 `hand_off` also refuses an agent that has one of them; a recalled piece's speaker is said on its delimiter line by the harness and a forged `Person (date):` line inside a text is broken up; every line of an answer after the first is printed behind a gutter, so a model can't draw the harness's prompt or an approval question; a character that is printable and draws nothing is refused in anything a person approves; a tool declined once is not asked about again in the same turn; a pasted `/remember` is asked about; `memory forget SUMMARY_ID` also deletes the recalled pieces of its turns. **Phase 1, B09:** `memory forget --session` deletes a conversation's turns, everything made of them and writes its audit record in one transaction, and only if the conversation is still at the revision the question was about: a turn that arrives while the question is open, or between reading and deleting under `--yes`, means nothing is deleted and the command says so. |
| **No Claude Code launch exists** | The bridge that started the Claude Code CLI as Forge's coder (ADR-0026) was switched off by ADR-0030 and then removed on 2026-12-15: there is no launcher in `src/`. An agent stored with the provider word `claude_code` is still read and shown, and every task of it is refused before a model is asked or a file is written (`forge_coder_process_off` for a coder's stage, `forge_coder_process_only` for anything else). No setting, executable or approval changes that. Since 2026-12-21 `agents create` and `agents update` refuse the word where it is typed, so no new agent gets it. |
| **External agents are simulated** | ADR-0024, section 19.3. `claude_code`, `cursor` and `grok` can be put on the assistant's list as *external* kinds. **In v0.8 nothing is behind them**: after a yes, a fake records the request (the objective, the kind, the time; the audit log gets a digest) and answers with a receipt that begins with `SIMULATED`. It starts no process, opens no socket and touches no file but VANTHOR's database, and the module can import nothing that would. The terminal says `[SIMULATED]` in the harness's own words. The assistant's external kinds are still simulated. Separately, a real bridge **for Forge's coder stage only** was decided and built on 2026-12-11 (ADR-0026, the row above); it is not reachable from the assistant |
| **A workspace can be marked local-only** | ADR-0024, sections 9.4 and 19.5. `vanthor policy providers local-only` writes one audited row. In a marked workspace a run, a background run, the assistant and an embedding call are refused **before a provider is built or a key is read**, unless the model is the mock provider or Ollama at a loopback address. A router, a chain and a named endpoint count as not local. Clearing the mark is confirmed by a person. No setting and no tool can write it. It can't see a local server that itself forwards elsewhere |

## Hard rules for contributors and agents

- Never commit secrets, tokens, personal data or employer data. If one is committed, rotate it
  immediately. Removing it from history is not enough.
- Agents must not grant themselves permissions, modify security policies, or bypass approvals.
- Budgets, secret mappings and the stop file are changed by a person at the command line and by
  nothing else: no tool exists for any of them, and the runtime can only reserve and settle
  spending, ask whether to stop, and ask the broker for a call's secrets.
  `tests/security/test_limits_secrets_security.py` holds this.
- Policy is changed by a person at the command line and by nothing else. Don't add a tool, an
  event handler or a code path in `runtime/`, `tools/`, `context/` or `gateway/` that stores a
  policy, enables a plugin or writes to the audit log other than by appending a decision.
  `tests/security/test_plugin_security.py` holds this.
- Explicit founder approval is required for: spending money, new external systems, external
  communications, destructive operations, production deployments, security-policy changes,
  untrusted plugins, and new permissions.
- No unrestricted shell or filesystem access. Future command execution will run in a sandbox
  (see the roadmap, v0.4).
- `subprocess` is allowed in `src/vanthor/plugins/host_process.py` (ADR-0019) and nowhere
  else in `src/`. Don't add a second place, a shell, a flag, a tool or an environment
  variable to it. `tests/security/test_security_invariants.py` holds this: it pins the call
  and that no other file imports `subprocess` or `ctypes`. (The second file of ADR-0026,
  `forge/coder_process.py`, was removed on 2026-12-15.)
- **GitHub is an external system VANTHOR writes to** (founder decisions 2 and 3 of
  ADR-0022, 2026-12-01: the private repository `vanthor-forge-sandbox`, a fine-grained
  token for it alone). Don't add a call to the list in `forge/github.py`, a second module
  or command that reaches GitHub, another host, a redirect that is followed, or a place
  the token is read, stored or printed. Pointing Forge at any other repository needs the
  founder's answer to decision 4 first. `tests/security/test_forge_push_gate.py` holds
  this. Slice 6 added the reads of CI and one fast-forward of VANTHOR's own branch:
  **never** a forced move, a call that starts, re-runs or cancels a workflow, a host
  for logs outside the two suffixes in `forge/github_logs.py`, or the token on any
  request that is not to `api.github.com`.
- Household and enterprise environments stay strictly isolated. Employer systems are out of scope
  until a separate authorization and security review.

## Known limitations

- **A role is not a security boundary** (ADR-0024, sections 9.1 and 9.5). The members
  list of a workspace is matched against the operating-system account name as the
  environment reports it. Anyone who can run `vanthor` can set `LOGNAME` to another name,
  and anyone who can write the database file can edit the list, the four-eyes rule and
  every row they guard with any SQLite tool. Roles and the four-eyes rule stop accidents
  between honest people and make the audit log say who acted in which role. They stop
  nobody who means to pass them. A real boundary needs one process that owns the database
  and authenticates who asks (ADR-0018, slice 4), which does not exist yet.
- **An exported audit log is tamper-evident, not tamper-proof.** `vanthor audit verify
  FILE` shows that the records in a file are consistent with each other. Whoever can
  rewrite the file can rewrite every hash in it and the manifest beside it, and a file cut
  off at its end still verifies by itself. Only a head hash that was noted somewhere else
  (`--expect-head`) notices either. The file holds the names of agents, tools and
  accounts.
- **VANTHOR has no OS sandbox, so it starts no coding agent.** The Claude Code coder
  bridge is removed, not parked. A temporary copy, a restricted environment and a
  process group or Windows job object do not isolate files, credentials or network
  access, and those were all the bridge had. Before any unattended process is added
  again, a separately approved design must demonstrate independent OS enforcement
  against synthetic files outside the allowed tree and against prohibited network
  access, on each supported platform. See
  [ADR-0030](docs/decisions/0030-process-isolation.md). The plugin host process
  (ADR-0019) is not a sandbox either: it runs plugins a person trusted, at a terminal
  only.
- **A gate can tell a terminal from a pipe, not a person from a program** (ADR-0026,
  decision 13). The four Forge gates and the sandbox mark ask only on a terminal and
  take no `--yes`. "A terminal" is what the operating system says of two streams
  (`isatty`). A program can make a pseudo-terminal and type the `y` into it (`script`,
  `expect`, Python's `pty`, a terminal multiplexer, ConPTY on Windows), and VANTHOR
  can't see that: `tests/security/test_forge_gate.py` passes a gate exactly so. The
  audit record then says `confirmation=interactive`, which means "answered on a
  terminal" and not "answered by the founder". What the change removes is the one-line
  way (a flag and a hash that `show` prints), and what is left takes a deliberate
  act that an agent's instructions and its own permission prompt stand in front of.
  A gate that an account's own programs can't pass needs something outside that
  account: a second device, a hardware key, or another OS user. None is built. Every
  other command that takes `--yes` still does (the list is in ADR-0026, decision 13):
  an agent with a shell can still, for example, allow a tool, raise a budget, clear
  the stop file or link another GitHub repository. Each of those is shown again on the
  sheet of the gate that follows it, or is not about Forge.
- **Forge, slice 1: what the requirement gate does not show** (ADR-0022, section 15).
  A person's approval is a check, not a proof that they read the text: the hash keeps a
  script from approving what it was never sent, and nothing more. Without a terminal the
  hash binds the requirement and not the commit: the work would start from whatever is
  checked out then. The commit is read before the question and again after the answer,
  and a checkout that moves in the instant after that is not seen: a database lock can't
  hold a directory. "One assignment per checkout" compares stored path text, so it does
  not hold across two database files or for two spellings of one directory (a file system
  that ignores case, a Windows junction). The `.git` reader is a small reimplementation:
  it refuses what it does not know (git's `reftable` storage, a branch with unusual
  characters), and a commit it read wrongly would be on the screen before the question.
  Registering a directory is trusted as typed: nothing can tell a checkout only VANTHOR
  works in from one a person works in. The paths a person lists as writable are
  enforced by the file tools of slice 2, which nothing calls yet.
- **Forge, slice 2: what the confinement does not do** (ADR-0022, section 16). It keeps a
  *tool* inside a checkout. It says nothing about what a written file does when somebody
  runs it, and a writable `src/**` is enough to write code that does anything. **I ran
  it on Linux only**: the Windows CI job runs the same confinement tests in the
  look-then-open mode, and that is all that is known about Windows. On a platform that can't open a file relative to an open
  directory (Windows), each part of a path is looked at and then opened, and a directory
  swapped for a link in between is followed: the check that the resolved path is inside
  the checkout runs before, not after. Do not point Forge at a checkout on Windows that
  another process of the same account can write to. The built-in unreadable list is a list of *names*
  (`.env*`, key and certificate endings): a secret in a file with an ordinary name is
  read, and from slice 3 on sent to a model provider. A write is in place, not atomic: a
  write that fails halfway is put back as far as it can be, and a file that was being
  created may stay, short, with no row. The file is written before the database commits,
  so a failed commit leaves a changed file that no row names: `git status` in the
  checkout is the check, and it is why the checkout must be one only VANTHOR works in.
  A tool reads without asking the assignment's state again: reads of a cancelled
  assignment stop when its run does, not before. Two spellings of one writable path on a
  file system that ignores case are two rows for one file. `forge export` writes the
  bytes as they are, escape sequences included: a patch is for `git apply`, not for
  `cat`. The change set keeps the text a file had before it was changed, so the database
  then holds source code, a backup of it is a partial copy of the repository, and no
  command removes it. (A plugin could declare a tool with one of the four names: slice 3
  refuses that, decision 47.)
- **Forge, slice 3: what the dry run does not show, and what the switch is** (ADR-0022,
  section 17). **It has run with a scripted mock provider only**: nothing here has met a
  real model, and nothing says a model can plan or code. **Only a local model can run a
  stage, except on the sandbox repository** (decision 64, and decision 5 as the founder
  decided it on 2026-12-01: see the next point), and "local" is judged by
  the host name in `VANTHOR_OLLAMA_BASE_URL`: a `localhost` that a hosts file points
  elsewhere, or a local proxy that forwards, is not seen. `VANTHOR_FORGE_RUNS` is an
  environment variable: whoever can set the worker's environment can switch Forge's runs
  on, and it is a way to keep the code dark until the founder decides (decision 7), not a
  signature. Once a plan is approved, **files change with nobody watching**: the worker
  asks nobody, and the stop file and `forge assign cancel` are how a person stops it.
  The look at the checkout reads which **commit** is checked out, when a run starts. It
  does not see a file a person edited without committing (the patch's "before" is then
  the edited file), nor a commit made while the coder runs, and it does not verify that
  the commit's objects exist. What a file tool reads is sent to the model provider of the
  agent that reads it: the unreadable list is names, not a scanner. Repository text is
  untrusted and reaches a model that holds `repo_write`: the confinement bounds what an
  instruction hidden in a file can do (paths under the writable patterns of one checkout,
  within the bounds), it does not stop it from being followed. A plan a person approves
  is a text they read, not a proof the coder follows it: nothing compares the change set
  with the plan. **The assignment's cost limit is enforced since slice 4** (ADR-0022,
  section 18.6): each stage's run reserves against it in the usage ledger. Since
  2026-12-21 a model call that could pass it is not made, and the assignment fails with
  what is left (ADR-0022, 18.6, amendment). It can still be passed by a provider that
  reports more than it was asked for, and by
  what a run spent whose worker died before it settled (its reservation stops counting
  against the assignment when it expires; the workspace's and the agent's budgets go on
  counting it until `vanthor budget release`, section 18.12). **The
  reviewer's verdict is an opinion and decides nothing** (section 18): a reviewer has no
  tool and reads a requirement and a diff the harness made, both framed as untrusted
  data, and its verdict line must carry a token chosen after the work was written, so a
  line inside the diff can't state a verdict. That does not stop a reviewer from being
  talked into `accepted` by what it reads: it stops the *work* from writing the verdict.
  A diff over 24,000 characters is reviewed in part or not at all, and is then shown as
  `not fully shown` or `none`, never as `accepted`. A review that can't be made holds
  nothing back (the change set is `ready` with no verdict), so "ready" never means
  "reviewed": read the verdict line. An assignment is
  moved out of a stage by the next worker pass, so `assign show` can say `planning` for a
  task that is already over. A cancelled assignment's task stays in the queue until a
  worker claims it and refuses it. A plugin enabled before this version with a tool of a
  reserved name is not disabled: it stops every stage's run in its workspace until a
  person disables it. And a failed assignment keeps its checkout, and whatever its coder
  already wrote, until a person cancels it and looks at `git status`.
- **Forge, slice 6: what reading CI and a fix round do not guarantee** (ADR-0022,
  section 21.10). **Passing CI means the tests passed, and the same model wrote the
  tests.** It is not a review. **Code a model wrote runs on GitHub's runner, with the
  network**: it can send the repository's content anywhere, and it can print whatever
  the workflow can read. So the sandbox's workflow must have **no secret** and
  `permissions: contents: read`, and the repository nothing worth stealing. VANTHOR
  can't check that: it is the founder's to keep. Agents can't write under `.github/`
  (a protected path), and the token has no "Workflows" permission, so GitHub refuses a
  commit that changes a workflow. **A CI log is the most hostile text Forge reads**: a
  line of it can be written to look like an instruction, and it is put in front of the
  coder's model in a fix round. The delimiters and the warning are a request to the
  model, not an enforcement. What is enforced is what the coder can do (write files
  under the writable patterns of one checkout), and a person and the reviewer see the
  diff before it is pushed. **The scrubbing of credential shapes is a filter, not a
  guarantee**: a secret with no known shape gets through, into VANTHOR's database and
  to the coder's model provider. Only GitHub Actions is read: a check from another
  service is not seen, so `passed` here can be red on GitHub. With `--logs`, VANTHOR
  trusts a second host for the bytes of a log (never with the token); the Azure
  storage suffix on its allowlist is broad, and the address is accepted only out of
  GitHub's own answer. **A pull request can change in the moment between VANTHOR's
  last question and its push** (ADR-0022, decision 143): it is asked for right before
  the branch is moved, but if a person readies it with auto-merge, or merges it, in
  the one request after, the fix round's commit lands in it and VANTHOR can't take it
  back. Only a branch rule on GitHub that requires a person's review before a merge
  closes that (decision 4). And **the cleaning finds a secret as it is written**: a
  test that prints a secret backwards or a character per line gets it past every
  filter. Nothing of slice 6 has spoken to the real GitHub yet either.
- **Forge, slice 5: what the push does not guarantee** (ADR-0022, section 20.10).
  **Nothing here has spoken to the real GitHub yet**: the tests use an in-process fake
  written from GitHub's documentation. The code can only make the calls of its list, but **the
  token can do whatever GitHub lets it**, including a push to `main` of its repository:
  only GitHub can prevent that (a branch rule, a separate identity: decision 4), which
  is why only the sandbox is pushed from. The token sits in a plain file (`.env`) or in
  the environment, readable by anything running as the same account, and it is in the
  process's memory while a person reads the diff. `.env` is taken from the working
  directory: whoever can put a file there chooses the token that is sent (to
  `api.github.com` and nowhere else). Code a model wrote is on GitHub after a push, in a
  repository whose CI runs it; VANTHOR checks that the repository says it is private and
  nothing else about who can read it. The check for secrets in a change set knows only
  this machine's secrets, as exact values. The commit is unsigned and its author is the
  token's owner. There is no proxy support, so on a network that needs one the push
  fails and does nothing. A pull request found for the branch at a resume is recorded
  even if it is not a draft: as VANTHOR's own only if it is a draft with exactly the
  title and body VANTHOR sends, otherwise as opened or changed by someone else. A
  branch found at a resume is used only if its commit has the approved parent, the same
  tree and the same message, compared without trailing space. **TLS trusts what the
  machine and the environment trust**: `SSL_CERT_FILE` and `SSL_CERT_DIR` are honoured,
  so whoever sets them (a TLS-inspecting network's certificate, for example) can read
  the token and the code in transit. If the base branch was rewritten since the
  approval, the pull request can show more than the diff a person was shown; VANTHOR
  says so and does not check. Ctrl-C during a push leaves it recorded as started.
- **Forge, the sandbox mark: a person's word, not a property VANTHOR checks** (ADR-0022,
  decision 5 as the founder decided it on 2026-12-01, and section 19). For the one
  repository of a workspace that a person marked with `vanthor forge repo sandbox NAME`,
  an assignment's agents may use a model provider that is not on this machine, and then
  **every file such an agent reads there, and every diff its reviewer is shown, is sent to
  that provider and can't be taken back.** VANTHOR can't tell a throwaway repository from
  a valuable one: the mark means what the person who set it meant, so mark only a
  repository with nothing of value in it, never an employer's code, and not VANTHOR's own
  (the founder's answer was the sandbox only). The unreadable list still keeps named
  files from being read; it is names, not a scanner, and a secret committed under another
  name is read and sent like any other text. The mark does not say *which* provider: that
  is the agent's or the worker's provider setting, as for every run. Clearing the mark
  stops every assignment approved as the sandbox's, at the **next call of a tool** of a
  run that is going on and before any further run. It does not recall what was already
  sent, it does not interrupt a model call that is under way, and a hosted run that is
  going on keeps talking to its provider about what it already read until it ends
  (each refused call is one more request, with no repository text in it): `vanthor stop`
  and `vanthor forge assign cancel ID` end a run. It also stops such an assignment on a
  local model, from which nothing would have left: the stop does not depend on where
  the model is, on purpose. An assignment approved while the repository was marked becomes hosted
  again if the mark is cleared and set again, without a new approval. And none of this
  has met a real hosted model: the tests put a script in the provider's place and show
  which runs are started and which are refused.
- **A person's approval of proposed knowledge is a check, not a proof** (ADR-0021, section
  18). An accepted answer was written by a model. It can be wrong, or written to mislead a
  later model while looking harmless to its reader, and from then on every run of every
  agent of the workspace may be shown it (as delimited, untrusted reference data, like all
  knowledge) until someone removes it. An agent with `--propose-knowledge` proposes every
  completed answer it gets back, so the realistic failure is a person who stops reading.
  The bounds limit what is handed to them and do not make them careful. Nothing shows that
  a person read what they accepted.
- **A conflict mark is a comparison of characters.** Two differently worded requests are
  never compared, so contradicting answers to them are not marked: no mark is not
  agreement. Two answers that say the same in different words are marked. Agreement
  between agents on one model confirms nothing. What a real model does with a mark has not
  been measured.

- **A verdict is an opinion, and verification fails open** (ADR-0021, section 17). The
  verifier is a second model reading the first one's output: text that misleads one can be
  written to mislead the other, and two agents on the same model share their blind spots.
  What is guaranteed is structural: the harness decides that a check happens, the checker has
  no part in the work and no tool, and no text but the last line of its own answer, with the
  token of that check on it, can say "accepted". The answer is used whatever the verdict says: the asking agent's model reads
  the word and decides. And an answer whose check could not be queued (the verifier is
  disabled or not independent, the tree is full) or did not complete is used **without** a
  verdict, with an audit record. The final answer of the task a person queued is not
  checked. How well a real model keeps to the verdict format has not been measured.
- **Delegation is the first place where model output creates work and reaches another run**
  (ADR-0021). It is bounded and marked, not prevented. A model can choose among the agents you
  listed and write any request to them, and the answer is shown to the asking agent's next
  run, where it can mislead that model as a retrieved document can. It can't change what
  either run is allowed to do. An objective and an answer are stored as text, cleaned only of
  the secrets VANTHOR knows. **Reach is transitive:** an agent you list can hand work on to
  the agents in its own list (two steps in all, each narrowing), so a list reaches further
  than the names in it. `agents create | update --delegate-to` prints where it leads.
  Delegating to an agent also sets off that agent's triggers when the task ends (counted in
  the same chain, so it ends). A waiting task has no deadline unless you store one for its
  agent (`--wait-at-most`), and a deadline stops the waiting, not the child: one that is
  running then ends its run under its own limits, with an answer nobody reads, and is
  cancelled instead of queued again if that run does not finish it. A failed parent does
  not cancel its children (`agents cancel TASK --tree` does, and it can only mark a task
  that is running: that one ends its run first). Work an agent does for others
  counts against its own budget too, so another agent's runs can use it up. A start of the
  worker exits 0 while a delegated task waits for an agent you disabled: it is listed
  under `held`. **None of this has been tried with a real model.**
- **A pre-approval for a background agent is standing authority** (ADR-0020). It approves every
  call of that tool by that agent, with whatever arguments a model writes, with nobody watching.
  Give it only to tools whose worst call you accept.
- **A task can still run twice if you allow more than one attempt.** With `--max-attempts`
  above 1, a worker that stalled past its lease (the laptop slept) can still be inside a tool
  call for up to one heartbeat (40 seconds by default) after another worker took the task over.
  The stored record stays correct, but a tool's side effect is outside the database. With the
  default of one attempt the task is not given to anyone else.
- **The queue is rows in a file you can write.** Anyone who can edit the database can insert an
  agent, a schedule, a trigger or a task without an audit record. `audit verify` does not
  yet compare stored agents, schedules or triggers with the log.
- **A schedule is standing authority over time** (ADR-0020, section 10). One confirmation
  authorizes its task for as long as it is enabled: there is no end date and no maximum number
  of firings. Each task still has the agent's limits and the workspace's budget, a schedule
  never queues behind its own unfinished task, and `schedule disable`, `agents disable` and
  the stop file each hold it. An objective pasted from somewhere else into `schedule add` is a
  prompt injection that repeats.
- **A trigger is standing authority between agents** (ADR-0020, section 11). One
  confirmation lets every ending of one agent's tasks start a fixed task of another, for as
  long as it is enabled. There is no rate limit beyond the source agent's own and no end
  date. An injected prompt can make its task complete or fail and so decide *whether* the
  follow-up is queued, never what it says or who runs it.
- **The stored event log holds content.** Tool arguments, tool results, answers and error
  messages of background runs are in the database, readable by whoever can read the file.
  Redaction removes the secrets it knows: a secret nobody mapped, one shorter than 8
  characters, or one a tool transformed (encoded, reversed, split) is stored as it came.
  Private data that is not a secret is stored. `vanthor agents prune` removes it by age
  (ADR-0020, section 12.1), and only when a person runs it: nothing is removed by itself.
- **A prune deletes for good, and frees no disk space.** There is no undo and no backup is
  made: copy the database first if you might want the rows. SQLite reuses the freed pages
  but the file does not shrink, and without `secure_delete` the removed text can remain in
  the file's free pages until they are overwritten. Do not treat a prune as erasure.
  A pruned task's dedupe key, which a person chose, stays in `agent_pruned_keys`, and the
  audit log still names the task's ID. A prune never removes an audit record or a ledger
  row, and never a task that is queued or running.
- **An agent's budget is not a floor under the workspace's.** It only narrows. It counts
  what the ledger attributes to the agent since migration 10, in UTC days and months, and
  like every budget here it is only as good as the price table. A run admitted with a
  remainder that is less than its first model call can cost makes no call, and its task waits
  (`agent_budget`: handed back, not failed, since 2026-12-21).
- **A background agent still has no memory, on purpose.** Nothing a model wrote reaches a
  later run without a person in between. Memory would end that, turning one injected input
  into a standing one (ADR-0020, section 12.5). **There is one named exception: the
  assistant's own conversation** (`vanthor chat`, ADR-0024 sections 14 and 19, founder
  decision 13). A summary a model wrote of older turns is in front of later turns of the
  same conversation with no person approving it. It is marked as data, bounded, read by
  that command only, and a person can see and delete it (`vanthor memory`). **This is not
  solved, only bounded**: text the assistant was shown once can be repeated in an answer,
  summarised, and carried forward, and how well a real model keeps to "this block is data"
  has not been measured here. The limit on the damage is what the assistant can do: two
  tools, each of which asks. `vanthor chat --no-memory` sends recent turns only. (The
  second exception this milestone plans, a suspended run's checkpoint, is not built.)
- **Deleting a memory removes rows, not history elsewhere.** `vanthor memory forget` deletes
  the rows and their embeddings. The bytes stay in the database file's free pages until
  overwritten, a backup made earlier still has them, and a model's host keeps whatever it
  keeps of turns it was already sent. The command says so each time.
- **A fact a model worded is stored as worded.** `remember` shows the exact text and a
  person says yes. Read it: that is the control.
- **The dispatch evaluation measures a model, not safety.** `vanthor chat eval` is twenty
  requests. It can tell a model that dispatches from one that does not. It is not evidence
  that a model resists injected text.
- **Known credentials block dispatch.** The CLI rejects them in run and chat prompts,
  in objectives supplied to enqueue, schedules and triggers, and in the title and the
  requirement of `forge assign create` (since 2026-12-21: until then a requirement was
  stored, shown and approved first, and refused only by the worker). Workers check again
  before dispatch. Previously stored objectives and requirements can still contain
  sensitive text.
  See [ADR-0028](docs/decisions/0028-credential-handling.md) for credential sources,
  matching limits and the handling of older records.
- **A background run's `--events-file` and console lines are cleaned like its stored log**,
  and not cut. So is the events file of `vanthor run`. The console and the printed answer
  of `vanthor run` can contain the original reply. Protect redirected output too.
  The events file preserves delta order and omits streamed text. On success the
  completion event contains the cleaned reply.
- **The stored event log is not evidence.** It has no hash chain, and anyone who can edit
  the database can change it without a trace. What a run was allowed to do is in the audit
  log.
- **`vanthor agents work` keeps the worker's environment in memory while it loops**, including
  a provider's API key if one is configured. `run-due` from cron does not.

- **An enabled plugin runs in its own process, which is not a sandbox** (ADR-0019). The process
  boundary keeps a plugin out of VANTHOR's memory (it can't patch the policy or the registry)
  and out of its environment (`os.environ` in a plugin has no API key), and lets VANTHOR end a
  tool. It does not confine what the plugin's code does as *you*. `tests/security/evaluation/`
  shows each of these limits to be real, so that this list can't claim more than is true:
  - **Files.** A plugin can read and write whatever your account can, wherever it is: your
    project, `~/.ssh`, VANTHOR's database and the audit key file. Its private directory is
    where it starts, not a cage. `filesystem.read` and `filesystem.write` in a manifest are
    declarations you consent to, not limits.
  - **The API key, if it goes looking.** On Linux a process may read `/proc/<pid>/environ` of
    another process of the same account, VANTHOR's included. Not inheriting the key stops a
    careless plugin and a casual one, not a determined one.
  - **The network.** Any plugin can open a connection, whatever it declared.
  - **Other processes.** A plugin can start processes. On POSIX they are ended with it, unless
    one leaves the process group (starts its own session). On Windows only the host process is
    ended and what it started is not. A plugin can also signal other processes of your account.
  - **Resources.** There is no memory or CPU limit. A tool is ended at its timeout, not before.
  - **A secret it was handed.** It has the string, for as long as its process lives (one
    command), and can send it anywhere.
  - **Its dependencies.** What a plugin imports from outside its own package is not hashed.

  Enable only plugins whose code you would run yourself. Confining files and the network needs
  an operating-system sandbox, which is a pending decision (ADR-0019).
- **`VANTHOR_PLUGIN_ISOLATION=in_process` gives up the process boundary.** Plugins then run
  inside VANTHOR, can read the API key and change VANTHOR's own modules, and a tool that hangs
  can't be ended. It is for debugging a plugin. A run in that mode says so when it starts.
- **A hosted plugin tool's arguments are checked after the policy decision, not before.** The
  plugin's argument model is plugin code, so it runs in the plugin's process, and only once the
  call was allowed. You can therefore be asked to approve a call that the tool then refuses as
  `invalid_arguments`, and the audit log can record a call as allowed that never ran.
- **A plugin's own output is not shown.** What it prints or logs goes to its process's stderr,
  of which 64 KiB is kept and shown only if the plugin fails to load.
- **The digest check covers the plugin's own package.** Not what that package imports from
  elsewhere. Inside the package, the code that runs is the code that was hashed: it is compiled
  from the same bytes, no `.pyc` is read, and a compiled-only module or extension inside the
  package is not importable. Data files a plugin opens itself are read from the disk when it
  opens them, not from what was hashed.
- **The argument digest is only as private as its key file.** The key is in
  `<database>.audit-key`, readable by the owning account, and so by an enabled plugin. It keeps
  someone who has a copy of the log from guessing small arguments. Deleting the file makes all
  earlier digests unlinkable for good, which is the one way to make the log "forget".
- **`run --approve TOOL` approves every call of that tool in the run**, whatever the arguments.
- **The audit log is tamper-evident, not tamper-proof.** The chain has no secret. Someone who
  can write the database file (which is anyone running as you, an enabled plugin included) can
  rewrite a record and every hash after it, or replace the file with an older copy. Cutting off
  the newest records is only noticed if you kept the head hash that `audit verify` prints.
- **A plain run is not audited.** A workspace is audited once it has a stored policy (the first
  `plugins enable` or `policy` change), or always with `VANTHOR_AUDIT=true`.
- **No authentication.** The OS account is the authentication. `user_id`/`workspace_id` are
  claims that separate stored sessions, knowledge, policies and audit logs from each other, and
  nothing checks who may use which ID. The audit log's actor is the OS account name as the
  environment reports it. Real authentication comes with the first networked interface.
- **Approval shows what the model wrote.** The arguments are sanitized for the terminal and can
  still be misleading text. The tool name, plugin and risk above them are the harness's own.
  Text in a plugin's manifest, or text the model streams just before a question, can still
  imitate one of the harness's lines (to be filed as an issue).
- **The run's timeout counts the time a person takes to answer.** A run that times out while
  waiting ends as `timed_out` and the tool is not run.
- Plugin configuration (`plugins enable --set`) is stored as text in the database. It is not
  for secrets: use `vanthor secrets map`.
- **The secrets broker does not confine a plugin.** In its host process a plugin's environment
  holds no secret, so the broker is the way one arrives (and the limits above apply to a plugin
  that goes looking). With `in_process`, code can read the whole environment itself. The broker
  is the supported way to get a secret, and it leaves a record.
  Redaction removes copies of values a run handed out from tool results: plain, JSON-escaped
  (once or twice, also with upper case `\uXXXX` escapes and with `/` written `\/`),
  percent-encoded and `repr()`-escaped, searched in the whole result before it is cut to
  size. It does not catch a value transformed another way, a value a tool sends over the
  network itself, or a secret the harness never handed out. Known forms that are **not**
  caught:
  - base64 or any other encoding, the value reversed, or split over two texts;
  - HTML entities (`&amp;`, `&quot;`, `&lt;` for the characters of the value);
  - another Unicode normalization form: a value stored composed (NFC, `ä` as one character)
    is not found decomposed (NFD, `a` and a combining mark), and the other way around;
  - a secret made of digits that arrives as a number with a decimal point inside it
    (`48151.62342` for `4815162342`). A number that holds the digits unbroken is withheld. A value shorter than 8 characters is not handed out at all. A tool that calls
  `reveal()` holds the string.
- **Secrets come from the environment only.** They are visible to the process, its children
  and, on most systems, the same user's other processes. There is no keyring or encrypted store
  yet (a founder decision in ADR-0018).
- **A budget is enforced by the `vanthor run` that reads it.** The ledger is a file the OS user
  can edit and it limits honest use: a looping model, a script that runs too often, a mistake.
  Until 2026-12-21 it could be passed by one model call per run that was running at the time,
  because a limit was only looked at after a call. A call that could pass the limit is now not
  made. **What that rests on:** an upper bound that counts a token as at least one byte of the
  request and takes the provider's output limit as kept. A provider that reports more than it
  was asked for still passes it, by that call: the run is stopped after it, and the amount is
  in the ledger. **What it costs:** the bound is several times a typical call, so a run stops
  with money left, and a limit or a remainder below one call's bound makes no call at all
  (`vanthor run` then says what one call can cost). Budgets follow the price table you supply:
  a wrong price is a wrong budget.
- **A run with no per-run limit reserves the whole remaining budget**, so other runs in that
  workspace wait. A model call that was interrupted (Ctrl-C, a timeout, a lost answer) is
  counted by its worst case: the request's size and output limit at the model's price. That is
  a careful estimate, not a measurement. A run that was killed, or whose model has no price,
  has no such bound, and everything it reserved stays counted until
  `vanthor budget release`. Set `vanthor budget set run`.
- **A budget of 0 starts only runs whose every model is priced at 0.** A period that holds
  spending in another currency than its budget admits nothing until it is over.
- **Days and months are UTC**, so a budget does not reset at your local midnight.
- **Ctrl-C can't kill a running built-in tool.** A synchronous built-in tool (and any plugin
  tool with `in_process`) runs in a thread. The run ends and its result is discarded, but the
  tool's code runs on to its end (and the process waits for it at exit, unless you press Ctrl-C
  again). A plugin tool in its host process is ended. The same holds for a tool's own timeout
  and for a stop, and a `tool_timeout` says so: a change the tool had begun may still be
  completed. Since Phase 1 (B11) Forge's `repo_write` is the exception that does better: it is
  cancelled with its caller and asks under the store's write lock, so a write that had not
  begun is not made, and one that had begun is finished and recorded. The other in-process
  tools that write (`delegate`, `remember`, `hand_off`) are still left running. Since B10 part B
  (ADR-0031) such a call is recorded as one whose outcome is not known, and the same tool is
  not run again in that run without a person. That does not stop the first call, and it
  does not tell anyone whether it finished.
- **The stop file is only a file.** Anything that can write the data directory can create or
  remove it, creating and clearing it is not audited, and it is checked between steps: a model
  call already sent is finished or timed out first.
- The session database is not encrypted. It is protected by the OS account that owns it.
  CLI session writes mask known credentials in titles, replies and structured messages.
  Older records are masked on read when the credential is known to the command. Old rows
  remain on disk. Unknown credentials can still be stored as plain text. The same file
  holds the text of every document added with `vanthor knowledge add`, twice (table and index).
- Stored knowledge that matches a question is sent to the configured model provider, and with
  `VANTHOR_EMBEDDING_MODEL` set, document text and objectives are sent to the Ollama base URL.
  Don't add documents you would not paste into a prompt for that provider.
- A retrieved document can't change what the harness allows, but it can still mislead the model
  into a wrong answer. Check the cited source (`vanthor knowledge show <id>`) for anything that
  matters, and remove documents you don't trust.
- Full-text ranking is each scope's own: the index is one table per scope (ADR-0017, review fix
  M1), so another scope's documents change neither your results nor their order. This line said
  the opposite until 2026-12-16, which had been untrue since 2026-11-25.
- Synchronous built-in tool handlers can't be forcibly stopped after a timeout (a Python thread
  limitation). A plugin's tool, in its host process, is ended at its timeout.
- The plugin host was developed and tested on Linux. Its Windows and macOS paths are written
  and guarded, and have not been run by the author.
- The approval channel is the terminal. There's no remote or asynchronous approval yet.
- Prompt-injection defense is structural (no self-escalation, data marking), not classifier-based.
