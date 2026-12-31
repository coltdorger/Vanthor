# ADR-0018: v0.4 plan: plugins, permissions and audit

- **Date:** 2026-11-25
- **Status:** Proposed. Slice 1 is implemented on `feat/v04-plugins-permissions`, with the
  fixes from its independent review (section 9). Merging that
  branch is the founder's confirmation of slice 1. Slice 2 is implemented (section 10).
  Slice 3 is implemented on `feat/v04-plugin-host` (section 12): the founder decided decision 1
  on 2026-11-26, and the design is ADR-0019. The other items under "Decisions for the founder"
  are not decided.
- **Deciders:** claude (plan and slice 1), founder (everything under "Decisions for the founder")

## Context

v0.4 is "Extensibility and security". FOUNDATION.md lists eleven objectives: plugin framework,
tool permission policies, authentication, authorization, human approval checkpoints, execution
isolation, secure secret management, audit logs, spending limits, cancellation and a security
evaluation. The release gate is one sentence: "Demonstrate controlled plugin execution and
enforceable permissions across isolated workspaces."

What exists already (v0.1 to v0.3):

- A default-deny `PermissionPolicy`, an `Approver` protocol and a runtime that calls
  validate → policy → approval → execute for every tool call (ADR-0005, ADR-0008).
- `user_id` and `workspace_id` on every execution and in every storage key (ADR-0016, ADR-0017).
- Per-run limits: iterations, tool calls, tokens, wall-clock time, cost (ADR-0012), and a
  cooperative `CancellationToken`.
- One SQLite file with a migration runner. `memory/sqlite.py` is the only module that imports
  `sqlite3`, and `memory/` imports nothing but `core/`.

What does not exist: any way to add a tool without editing VANTHOR, any policy that differs
between workspaces (the CLI builds one allowlist from an environment variable), a human who can
actually be asked (the only approver declines everything), and a record of security decisions
that outlives the process.

Constraints that shape every choice below:

- **No new runtime dependency without the founder** (AGENTS.md §2). Pydantic stays the only one.
- **No `eval`, `exec`, `subprocess`, `pickle` or `os.system` in `src/`.** `tests/security/`
  enforces it. This rules out every form of out-of-process isolation today: a sandboxed child
  process and a container both start with a subprocess call.
- **Default deny, and no self-escalation.** A model, a tool result or a retrieved document must
  never be able to change policy, limits or the exposed tools.
- **FOUNDATION §15:** "installing untrusted plugins" and "granting additional permissions" need
  explicit human approval.
- **v0.3's promise:** a plain `vanthor run` stores nothing and creates no file. Three tests hold
  it.
- There is no server. FastAPI is deferred and needs a dependency approval. VANTHOR today is a
  command a person runs under their own OS account.

## Decision

### 1. The honest starting point: what an in-process plugin is

A plugin is Python code that runs inside the VANTHOR process. Python has no way to confine code
it has imported: the plugin can open files and sockets, read environment variables (including
`ANTHROPIC_API_KEY`), and import and patch VANTHOR's own modules. No manifest and no capability
list changes that.

So v0.4 slice 1 does not claim to sandbox plugins. It makes two different promises and keeps
them apart:

| Promise | About | Holds against |
|---|---|---|
| **Enabling a plugin means trusting its code.** | The plugin's author | Nothing. It is consent, recorded |
| **The runtime's guarantees hold for plugin tools.** | The model, and everything the model reads | A model, a prompt injection, a confused agent, a second workspace |

The second promise is the release gate, and it is the one that matters day to day. The realistic
threat to a personal harness is not that the user installs malware on purpose. It is that a model
talked into something by a web page reaches a tool it should not have. Against that, the plugin
framework gives the same guarantees as built-in tools: the tool runs only through the registry
and the policy, only in a workspace where a person enabled it, with a human asked where the
policy says so, and with a record.

What would make the first promise stronger is execution isolation. It needs a process boundary,
and that is a founder decision (decision 1 below).

### 2. The slices

| Slice | Contents | Status |
|---|---|---|
| **1. Release-gate core** | Plugin manifest and loading, per-workspace policy, the CLI approver, the audit log, the gate test | Implemented with this ADR |
| **2. Limits and secrets** | Spending limits across runs (per workspace and per day, from a stored usage ledger). Ctrl-C and a stop file wired to the `CancellationToken`. Secret references and a broker, so a plugin tool is handed one named secret instead of reading the environment | Implemented (section 10). Secrets come from environment variables only: a secret *store* still needs decision 2 |
| **3. Isolation and evaluation** | A plugin host process if the founder approves it. The security evaluation suite: an injection corpus, a hostile-plugin corpus, policy fuzzing, run in CI | Implemented (section 12, ADR-0019). The founder approved the host on 2026-11-26. A file and network sandbox is not part of it |
| **4. Authentication** | Real authentication and authorization, when there is something to authenticate to | Belongs with the HTTP API. Decision 3 |

The eleven objectives, mapped:

| Objective | Where |
|---|---|
| Plugin framework | Slice 1 |
| Tool permission policies | Slice 1 |
| Authorization | Slice 1: the workspace policy is the authorization. Roles arrive with slice 4 |
| Human approval checkpoints | Slice 1 |
| Audit logs | Slice 1 |
| Authentication | Slice 1 records who the OS says is acting and claims nothing more. Slice 4 |
| Spending limits | Per run: `max_cost` (ADR-0012). Per workspace, per day and month: slice 2, section 10 |
| Cancellation | Cooperative token and timeouts: exist. Ctrl-C and a stop file: slice 2, section 10 |
| Secure secret management | Slice 2, section 10: references and a broker over environment variables |
| Execution isolation | Workspace isolation of policy, plugins and audit: slice 1. Process isolation: slice 3, section 12. A process boundary, not a sandbox |
| Security evaluation | Slice 1 adds invariants to `tests/security/`. The evaluation suite: slice 3, section 12 |

### 3. Where the code lives

```text
src/vanthor/
  plugins/            NEW   manifest.py (the declarative manifest, digests)
                            loader.py   (discovery, import, verification)
  security/workspace.py     WorkspacePolicy (the document), WorkspacePermissionPolicy (the evaluator)
  security/policy.py        + PolicyDecision.capabilities, ApprovalResponse
  tools/base.py             + Tool.plugin, ToolContext.capabilities
  memory/audit.py           AuditEntry, AuditRecord, the AuditLog protocol, the hash chain (no SQL)
  memory/policies.py        StoredPolicy, the PolicyStore protocol                         (no SQL)
  memory/sqlite_security.py SQLiteSecurityStore: both protocols, one transaction for both
  memory/sqlite.py          + migration 4
  runtime/agent.py          + audit= : every decision recorded, and a call that can't be isn't run
  cli/security.py           wiring: the registry, policy, approver and audit log of one workspace
  cli/plugins.py, policy.py, audit.py, approval.py
examples/plugins/vanthor_example_notes/   the example plugin
```

The dependency direction becomes
`cli → {runtime, plugins} → {context, gateway, tools, security, observability, memory} → core`.

- **`plugins/` imports only `tools/` and `core/`, and only `cli/` imports `plugins/`.** The
  runtime never loads code. It is handed a registry, as before. That keeps "which code is in
  this process" a decision made once, by the CLI, before the model is called.
- **The audit log and the policy store are storage, so their protocols and the SQLite adapter
  are in `memory/`**, next to the session and knowledge stores. `security/` cannot hold them:
  the adapter needs `sqlite3`, which only `memory/` may import, and `memory/` may import only
  `core/`. `security/` stays what it was, pure decisions with no I/O.
- **`memory/` stores the policy as an opaque JSON document.** It does not know what a tool rule
  is. `security/workspace.py` owns the meaning, and `cli/` carries the document between them.
  This is the same shape as the embedder in ADR-0017: the two packages never import each other.

### 4. Plugins

**The manifest is data, read before any plugin code runs.** A plugin is a top-level Python
package with a `vanthor-plugin.json` next to its `__init__.py`:

```json
{
  "manifest_version": 1,
  "name": "example-notes",
  "version": "0.1.0",
  "description": "Counts words. A harmless example.",
  "tools": [
    {"name": "example_notes_word_count", "risk": "read_only", "requires_approval": false},
    {"name": "example_notes_remember", "risk": "local_write", "requires_approval": true}
  ],
  "capabilities": [],
  "config": {"max_chars": {"type": "integer", "default": 2000, "description": "..."}}
}
```

`vanthor plugins show` and the approval question at `plugins enable` are built from this file.
Reading it uses `importlib.util.find_spec` on a top-level name, which locates a package without
executing it. If the manifest lived in Python, VANTHOR would have to run the plugin to find out
what it wants to be allowed to do.

**Discovery is by name, from two operator-controlled places.**

1. `VANTHOR_PLUGIN_MODULES`: a comma-separated list of importable top-level package names.
2. Entry points in the group `vanthor.plugins` (`importlib.metadata`, standard library), whose
   value is a top-level package name. This is what an installed plugin distribution uses.

VANTHOR never adds to `sys.path` and never loads a file by path. A plugin has to be importable
already, which means the operator installed it or put it on `PYTHONPATH`. Discovery only makes a
plugin *available*. It imports nothing.

| Alternative | Why not |
|---|---|
| A plugins directory scanned and loaded by file path | Loading code from a path is `exec` with extra steps, and a writable directory becomes a way to add code to the process |
| Manifest as a Python object in the module | Has to import the code to read what it asks for |
| Decorators that register on import | ADR-0005 already rejected import side effects: nobody can say which tools exist |
| Entry points only | The in-repo example and a plugin under development would need a build and an install to be tried |

**Enabling is per workspace, by a person, with the manifest in front of them.**
`vanthor plugins enable NAME` prints the manifest (tools, their risk, capabilities, the package
and where it is on disk) and asks. On a terminal the answer is typed. Without a terminal the
command refuses unless `--yes` is given. The answer is stored as a *grant* in that workspace's
policy: the version, the tools, the capabilities, the configuration, and two SHA-256 digests,
one of the manifest and one of every file in the plugin's package. Each tool gets a starting
rule: `allow` for a read-only tool that does not ask for approval itself, `approval` for
everything else.

**Loading verifies the grant before importing.** At `vanthor run`, for each plugin the
workspace's policy has enabled:

1. The manifest is read again and both digests are recomputed. If either differs from the
   grant, the plugin is not imported and the run does not start. The plugin that was approved is
   not the plugin on disk. An upgrade that adds a tool or a capability therefore cannot take
   effect silently: it needs `plugins enable` again.
2. The package is imported and its `register(setup)` is called. It returns `Tool` objects.
   It is never given the registry, the policy or the runtime.
3. What it returned is checked against the manifest: exactly the declared tool names, each with
   the declared risk and approval flag, each name starting with the plugin's own prefix
   (`example-notes` owns `example_notes_*`), and an `external` tool only with the `network`
   capability declared. Any mismatch rejects the whole plugin. Nothing is half-registered.
4. The loader stamps each tool with the plugin's name (`Tool.plugin`) and registers it. A name
   that collides with a built-in or another plugin's tool is refused by the registry.

A plugin enabled only in workspace A is not imported in workspace B. Its tool is not in B's
registry, so to a model running in B it is an unknown tool.

**Capabilities are a closed vocabulary, and slice 1 is honest about what they do.** The names
are `network`, `filesystem.read`, `filesystem.write` and `secrets`. In slice 1 a capability is:

- shown to the person at enable time, and stored in the grant;
- checked for drift at every load (a manifest that asks for more is a different manifest);
- required for consistency (an `external` tool without `network` is rejected);
- handed to the tool on each call, in `ToolContext.capabilities`, from the policy decision.

It is **not** a sandbox. A plugin that declares nothing and opens a socket anyway is not
stopped. The last bullet is what makes the vocabulary worth having now: in slice 2 the secrets
broker is a host service that checks `ToolContext.capabilities`, so a tool gets a secret only if
the workspace granted its plugin `secrets`. Capabilities constrain what the *host gives* a
plugin. Constraining what a plugin *takes* needs decision 1.

**Configuration** is a small declared schema (string, integer, number, boolean, with defaults),
set with `plugins enable --set key=value`, validated, stored in the grant and passed to
`register`. It is stored as text in the database, so it is not for secrets.

### 5. Per-workspace policy

Each `(user, workspace)` has at most one policy document, stored in the SQLite file:

```json
{"version": 1,
 "tools": {"calculator": "allow", "example_notes_word_count": "allow",
           "example_notes_remember": "approval"},
 "plugins": {"example-notes": {"module": "vanthor_example_notes", "version": "0.1.0",
             "manifest_digest": "…", "code_digest": "…",
             "tools": ["example_notes_word_count", "example_notes_remember"],
             "capabilities": [], "config": {}}}}
```

`WorkspacePermissionPolicy` evaluates a call in this order, and every step can only deny:

1. The request's user and workspace must be the ones the policy was loaded for. A policy object
   that ends up in a run for another workspace denies everything. This is the line that makes
   "workspace A's grants don't apply in workspace B" a property of the evaluator and not only of
   the wiring.
2. `--deny-tool` for this run.
3. A built-in tool must be in `VANTHOR_ALLOWED_TOOLS`, as before. A plugin tool's plugin must be
   enabled in the document, and the tool must be one of those the grant lists.
4. The tool needs a rule. No rule is a denial.
5. `approval`, or a tool that declares `requires_approval`, goes to the human. `allow` runs.

A workspace with no stored document gets the default: the tools in `VANTHOR_ALLOWED_TOOLS` are
allowed and no plugin is enabled. That is exactly v0.3's behavior, and it needs no database.
The first change (`plugins enable`, `policy allow`) stores a document that starts from that
default. `VANTHOR_ALLOWED_TOOLS` keeps meaning what it meant, a process-wide ceiling for
built-in tools, so narrowing it is never ignored because a document exists.

The policy is changed only by `vanthor policy allow | require-approval | deny | show` and
`vanthor plugins enable | disable`. Nothing in `runtime/`, `tools/`, `context/` or `gateway/`
imports the policy store, and a test asserts it. There is no tool that edits policy, and none
may be added (AGENTS.md §2).

"Who" in this slice is the scope: a policy belongs to one user in one workspace. Rules per agent
come with agents (v0.5) through `PolicyRequest.agent_id`, which already exists.

### 6. Human approval

`cli/approval.py` adds `ConsoleApprover`:

- **On a terminal** it shows the tool, its plugin, its risk and its arguments, and reads an
  answer. Only `y` or `yes` approves. Everything it prints goes through `terminal_safe`, because
  the arguments were chosen by the model and an escape sequence in them could redraw the
  question.
- **Without a terminal** it declines, unless the operator named the tool with
  `vanthor run --approve TOOL`. That flag is the pre-approval: it covers one tool for one run
  and is typed by a person or written into a script by one.
- The question is read on a daemon thread. A run that times out while waiting ends as
  `timed_out` and the process exits, instead of hanging on a prompt nobody is reading. The
  wall-clock limit keeps running during the wait, so interactive runs want a larger `--timeout`.

An approver now returns `ApprovalResponse(approved, method)` (a plain `bool` still works). The
method (`interactive`, `preapproved`, `non_interactive`) goes into the audit record, so "who
said yes, and how" has an answer. A run that times out while it waits records nothing for that
call, because the call never got an answer: the run's `timed_out` state is the record.

### 7. The audit log

Security-relevant events are appended to an `audit_log` table in the same database, keyed by
user and workspace: policy decisions, approvals, unknown-tool attempts, plugin enable, disable
and refusal, and every policy change. A policy change and its audit record are written in one
transaction, so there is no stored policy without the record of who made it so.

Each record carries the sequence number in its scope, a UTC timestamp, the event type, the
actor, the execution ID and a small JSON payload. The payload has tool names, decisions, reasons
and digests. It never has tool arguments or results, only the SHA-256 of the arguments: the log
cannot be deleted from, so it must not collect conversation content.

**Append-only, in two ways.** The store has no update or delete method, and the table has
triggers that abort `UPDATE` and `DELETE`.

**Tamper-evident, with a hash chain.** Every record stores the hash of the previous record of
its scope and its own hash, SHA-256 over all its fields. `vanthor audit verify` recomputes the
chain and reports the first record that does not fit, and prints the head hash.

What the chain does and does not do:

| It detects | It does not detect |
|---|---|
| A record edited in place (with any SQLite tool) | Someone who edits a record and recomputes every hash after it. There is no secret in the chain, so anyone who can write the file can do that |
| A record deleted from the middle, or reordered | The newest records being cut off, unless the head hash was noted somewhere else |
| Records copied in from another workspace | The whole database being replaced by an older copy |
| Corruption | Anything a process running as the same OS user chooses to do, including an enabled plugin |

It is evidence against accidents, casual edits and bugs. It is not evidence against an attacker
who owns the account. Making it that needs a key the attacker cannot read or a copy somewhere
they cannot write, and neither exists on one machine under one account (decision 5).

**The runtime fails closed.** With an audit log configured, a tool call whose decision cannot be
recorded is not run: the model gets an `audit_unavailable` error result.

**When it records.** v0.3 promised that a plain run writes nothing. The audit log keeps that
promise: `vanthor run` records when the workspace has a stored policy, which means from the
first `plugins enable` or `policy` change, or always when `VANTHOR_AUDIT=true`. The management
commands always record. There is no setting that turns the log off for a workspace that has a
stored policy (decision 4).

### 8. Authentication and authorization, for a local command

There is nothing to authenticate *to*. The person at the terminal already holds the OS account,
the database file and the API key. A login prompt in front of a file the same user can open with
`sqlite3` would be theatre, and so would "signed approvals" whose signing key sits in the same
home directory as everything else.

So slice 1 does this and says so:

- The **OS account** is the authentication. Whoever can run `vanthor` as this user is this user.
- `VANTHOR_USER_ID` and `VANTHOR_WORKSPACE_ID` are **claims**, as in v0.3. They partition data.
  They are not checked against anything.
- The audit log records an **actor**: `os:<account name>` for a person at the CLI and
  `runtime` for decisions the policy made. The account name comes from the environment and is
  recorded, not verified.
- **Authorization** is the workspace policy of section 5.

Real authentication arrives with the first interface that is reached over a network (slice 4).

### 9. Review fixes (2026-11-26)

An independent review of slice 1 found no critical issue and a list of smaller ones. The fixes
change a few statements made above, so they are recorded here instead of being edited in
silently. Where a section above says something different, this section is the current truth.

**What is hashed is what runs (changes section 4, "Loading verifies the grant").** The code
digest left out `__pycache__`, on the reasoning that Python rewrites caches by itself. That
reasoning forgot the other direction: Python also *reads* them. The importer runs a cached
`.pyc` whose header matches the source's size and modification time, so someone who could write
into a plugin's directory could plant bytecode that ran with the approved digest unchanged. The
same gap let a sourceless `extra.pyc` be imported as a submodule, and a symlinked subdirectory
be imported without ever being hashed (the walk did not follow links, the importer does).

The fix is not to hash the cache. A cache that must match the source is a second copy of the
truth, and the importer would still be reading the disk after the check. Instead an approved
plugin is no longer imported by Python's file finder at all:

1. `load()` reads the package once: every file's hash, and the bytes of every `.py` file.
2. If that snapshot's digest is not the approved one, nothing is imported.
3. A finder is put first on `sys.meta_path` that answers for the plugin's package and all its
   submodules, from the snapshot only. Its loader overrides `get_code` to call
   `source_to_code` on the snapshot's bytes. No bytecode is read or written.
4. A name under the package that is not a `.py` file in the snapshot is not importable. That
   covers sourceless `.pyc` files and compiled extensions inside the package.

This also closes the gap between hashing and importing (the old check compared directories
*after* `import_module` had already run the code): the import never returns to the disk.
Compiling goes through `importlib`'s own `source_to_code`, so `src/` still contains no call to
`compile`, `exec` or `eval`, and the invariant test is unchanged.

| Considered | Why not |
|---|---|
| Hash `__pycache__` too | Python rewrites it, so every run would look like a change. And the import would still read the disk after the check |
| `sys.dont_write_bytecode` plus deleting caches | Process-wide, racy, and writes into a directory VANTHOR does not own |
| Refuse any package that has a `__pycache__` | Every package that was ever imported normally has one |

Costs: an approved plugin's source stays in memory for the life of the process (the package is
capped at 64 MB), a plugin package must be pure Python (it may still *depend* on compiled
packages installed elsewhere), and a package that something else already imported is refused
rather than trusted. A plugin's data files are still read from disk when the plugin opens them.

**Looking before reading.** The digest opened and read every directory entry before checking
anything about it, so `plugins show` on an untrusted package could hang on a named pipe or read
a link to `/dev/zero`. Entries are now examined with `lstat` first. A link, a junction or
anything that is not a regular file or directory refuses the package. A regular file is counted
against the budget by its reported size before it is opened, opened without following links
and without blocking, and hashed in chunks.

**Tool names belong to one plugin (changes decision 7).** `notes` owns `notes_*` and
`notes-extra` owns `notes_extra_*`, so `notes` could declare `notes_extra_delete`. A plugin now
may not declare a tool under the prefix of another available or enabled plugin whose prefix
extends its own. It is checked at `plugins enable` and again at load. The longer prefix wins
because it is the more specific claim, and because the other direction is unavoidable: every
tool of `notes-extra` starts with `notes_`.

**The loader checks the object, not its constructor.** Only `Tool` itself is accepted (a
subclass could answer differently each time a field is read). A frozen dataclass does not stop
`object.__setattr__`, so name, timeout (at most 300 seconds), description and schema size,
handler and tags are checked on what is there. The manifest does not declare a timeout or a
schema, so these are limits, not comparisons. Every failure is a `PluginError`.

**Strict manifests.** Booleans must be JSON booleans (`"requires_approval": "no"` used to parse
as false), a key may appear once per object (a parser keeps the last one, a reader sees the
first), and `NaN` and `Infinity` are refused.

**The approval question (changes section 6).** The arguments were printed as one JSON string cut
at 2000 characters, so a long early argument could push `path` out of view. Each argument is now
listed by name and cut separately with a visible marker. If anything was cut, the first question
does not accept a yes: the arguments are printed in full, and then the person is asked. Input
typed before a question appeared is discarded when the input is a terminal. `--approve NAME`
must name a tool of the workspace.

**What the audit log holds (changes section 7).**

- *No free text from the model.* A tool name that is not shaped like a tool name, and a call
  ID that is not shaped like an ID, are stored as `unrecognized:sha256:<hash>`. A plugin
  refusal records the type of the plugin's exception and not its message. The message goes to
  the person at the terminal (`PluginError.detail`) and is stored nowhere. `audit list` quotes
  any value that is not a plain token, so stored text can't add a field to a line.
- *Argument digests are keyed.* The record held the SHA-256 of the arguments, described as
  "enough to confirm, not to read". For small arguments that was wrong: a boolean or a short
  number can be found by hashing every candidate. The digest is now HMAC-SHA256
  (`arguments_hmac_sha256`) under a random 32-byte key.

  *Where the key lives.* In a file beside the database, `<database>.audit-key`, mode 0600,
  created the first time a run is audited. The alternative was a table in the database. A key
  in the same file travels with every copy of the log and protects nothing, and it could never
  be removed without touching a database whose point is that it is not edited. A separate file
  can be withheld from a copy, and deleted. **Deleting it makes every earlier digest unlinkable
  to any arguments, permanently, without changing a record or the chain.** That is the log's
  only way to forget, and it is intended. The next audited run creates a new key.

  This is not the HMAC that "Alternatives considered" rejects. That one was for the *chain*,
  against an attacker who owns the account, and a key they can read gives nothing there. This
  one is for *confidentiality* against someone who has the log and not the key file. The
  account's owner and an enabled plugin can read the key, and SECURITY.md says so.
- *NaN has no digest.* Canonical JSON now refuses NaN and the infinities instead of writing
  the non-JSON text `NaN`. A call whose arguments contain one can't be given a digest, so with
  an audit log it is not run (`audit_unavailable`), like any call that can't be recorded.
- *Three triggers.* `INSERT OR REPLACE` removes the old row without running a `DELETE`
  trigger, so a record could be replaced by an insert. Migration 5 adds a `BEFORE INSERT`
  trigger that aborts when the key exists.
- *The policy is tied to the log.* Every policy-changing record carries the SHA-256 of the
  policy document it produced. `audit verify` compares the newest one with the stored policy
  and reports a mismatch: the policy table has no triggers, and an edit there used to be
  invisible. Like the chain, this is evidence against edits that did not also rewrite the log.

**Not fixed here, to be filed as issues:** manifest text or streamed model text that imitates
one of the harness's own lines (`[APPROVAL] ...`), and a run cancelled between the audit record
and the tool call leaving an "allowed" record for a call that did not happen.

### 10. Slice 2: spending limits, stopping, and secrets (2026-11-26)

Three things that share one rule: **only a person at the command line changes them, and nothing
a model outputs can.** There is no tool for a budget, a secret mapping or the stop file, the
runtime is handed no object that could change one, and `tests/security/
test_limits_secrets_security.py` holds that over the source tree.

#### 10.1 Spending limits across runs

`VANTHOR_MAX_COST` bounds one run. A **budget** bounds a workspace: `vanthor budget set
day|month AMOUNT` caps what all its runs spend in a day or a month, and `budget set run AMOUNT`
caps any single run. Budgets and a usage ledger are three tables in the same database
(migration 6), keyed by user and workspace like everything else.

- **Reserve, then settle.** "Is there budget left? Then run" is a race: two runs that start
  together both see the same remainder and both spend it. So a run does not look at the
  remainder, it takes part of it. Before its first model call it *reserves* the smallest of its
  own `max_cost`, the workspace's `run` budget and what the day and the month have left. The
  reservation is written under SQLite's write lock (`BEGIN IMMEDIATE`) and counts as spent from
  that moment. That amount becomes the run's `max_cost`, which the runtime already enforces
  after every model response. When the run ends, however it ends, it *settles*: the reservation
  is replaced by what the run cost. Reservations admitted at the same time therefore never add
  up to more than the budget.
  *What can still go over:* exactly what `max_cost` can go over, the one model call that crosses
  the line, because a call's cost is known only when it is over. So with N runs at once the
  worst case is N final calls, not N budgets.
  *Amended 2026-12-21 (Phase 1, B10 part A):* `max_cost` is now asked before each model call,
  with the most the call can cost, and a call that could cross the line is not made (ADR-0012,
  amendment of that date). So N runs at once stay inside the budget together. What can still go
  over is a call whose provider reports more than the request allowed. And a run that is
  admitted with less than its first call can cost ends as a run the budget did not admit
  (`workspace_budget`): the reservation says whose remainder its cap is
  (`Reservation.lowered_by`), and a queue hands the task back.
  *The alternatives:* checking before and summing after is the race. A lock held for the whole
  run would allow one run per workspace at a time. Splitting the remainder evenly needs to know
  how many runs are coming.
- **Without a per-run limit a run reserves everything that is left**, so a second run can't
  start while it runs. That is correct (nothing else is known about how much it will spend) and
  inconvenient, so `budget show` and `budget set` say so and name the fix: `budget set run`.
- **Unknown is never zero** (ADR-0012), in three places. A workspace with a budget does not
  start a run whose model has no price: `vanthor run` refuses before any call, naming the model.
  A run whose cost becomes unknown anyway is stopped (`cost_unknown`, as before) and *charged
  its whole reservation*, not the part that happens to be known. A reservation that was never
  settled (the process was killed) keeps counting in full. Each is an estimate in the cautious
  direction, visible in `budget show`, and a person can replace it by the known amount with
  `vanthor budget release RUN_ID` (confirmed and audited as `budget.released`. An unsettled
  reservation can be released only once the run's time limit plus a minute has passed, so a
  living run's reservation can't be taken from under it).
- **A budget is in the price table's currency** and is refused without one. A budget in another
  currency than the current price table admits nothing, rather than comparing dollars to euros.
- **A budget of exactly 0 means "free models only"**: it admits only a run whose every
  candidate model is priced at 0, and refuses any other before its first call (section 11, M2).
- **A day is a UTC day, a month a UTC month.** Local time was the alternative, and it is what a
  person means by "today". But the ledger is shared by every process that opens the database,
  and "local" is per process: two shells with different `TZ`, or a laptop that travels, would
  disagree about which day a run belongs to, and a budget could be dodged by changing a
  variable. Local days also have 23 and 25 hours twice a year. UTC is one answer for everyone,
  it is what the audit log and sessions already use, and `budget show` prints when each budget
  resets. The cost is that the reset is not at the user's midnight.
- **Raising, setting or clearing a budget is a widening change**: confirmed on a terminal or
  with `--yes`, and written with a `budget.changed` audit record in the same transaction, by
  the same `append_record` the policy store uses. Lowering one is not asked about, and is still
  recorded.
- **A plain run still writes nothing.** The ledger is only opened when the workspace has a
  budget (looked up without creating or migrating a database) or with
  `VANTHOR_RECORD_USAGE=true`. `vanthor usage [--by day|model] [--days N]` reports what was
  recorded: runs, calls, tokens and cost, with "at least" where a cost is incomplete.
- The ledger stores numbers, model names and execution IDs. No objective, no message, no
  argument.

#### 10.2 Stopping a run

- **Ctrl-C.** The first one ends the run as `cancelled`, the way any run ends: the model call or
  tool it was waiting for is abandoned, its last events are published, its usage is reported
  and settled, the audit log gets a `run.cancelled` record, no session is saved for the
  unfinished turn, and the command prints its usual outcome and exits with **130** (128 + SIGINT,
  the shell convention) and no traceback. The second one ends the process at once
  (`os._exit(130)`), for when the clean ending is itself stuck. SIGTERM and, on Windows,
  Ctrl-Break get the clean ending too.
  *How:* the signal handler only marks the run's `CancellationToken` as interrupted. The token
  schedules the cancellation of the run's task on the event loop, and the runtime absorbs the
  cancellation it asked for and returns the `Execution` normally. A cancellation that came
  from anywhere else still propagates, as asyncio requires.
  *Limit:* a synchronous tool runs in a thread, and Python cannot kill a thread. The run ends
  and the result is discarded, but the tool's code runs to its end. Killing a tool needs the
  plugin host process (decision 1).
- **The stop file.** While anything exists at `<data dir>/STOP` (`VANTHOR_STOP_FILE` overrides
  the path), no run starts and every running one ends as `cancelled` before its next model call
  or tool call. `vanthor stop` creates it, `vanthor stop --clear` removes it, and so do `touch`
  and a file manager: an emergency stop must not depend on the program it stops. It covers every
  workspace that shares the data directory, on purpose. **A check that can't be made counts as
  a stop.** The runtime is handed a function to ask and never a path, so it cannot create or
  remove the file.
- Both are recorded as `run.cancelled` with a short source word chosen by the harness
  (`interrupt`, `stop_file`, `caller`, `task`), never free text. Creating and clearing the stop
  file is not audited and not confirmed: the file belongs to no workspace, and anyone who can
  run `vanthor stop --clear` can also delete the file.

#### 10.3 Secret references and a broker

Before this slice a plugin that needed a token read `os.environ`, which hands it every other
variable too and leaves no record. Now:

- **A manifest names the secrets a plugin needs** (`"secrets": [{"name": "api_token"}]`), and
  may only do so if it declares the `secrets` capability. Both are shown at `plugins enable` and
  are part of the manifest digest, so asking for one more secret later means enabling again.
- **A person maps each name to an environment variable, per workspace**: `vanthor secrets map
  PLUGIN NAME VARIABLE` (confirmed, audited as `secret.mapped`), `unmap`, and `list`, which
  shows names and whether each variable is set and never a value. The mapping lives in the
  workspace's policy document, so it is changed by the same audited transaction as every other
  grant and disappears when the plugin is disabled. The harness's own variables (`VANTHOR_*`,
  the providers' API keys) can't be mapped.
- **The broker resolves at call time.** Just before a tool of that plugin runs, the harness
  reads the mapped variables and puts the values in `ToolContext.secrets`, a read-only mapping
  of `SecretValue` objects. A `SecretValue` shows `**********` to `str`, `repr`, f-strings,
  logging and tracebacks, can't be pickled, copied or subclassed, and gives up its string only
  to `reveal()`. A built-in tool, a plugin without the capability, another workspace and an
  unmapped name all get nothing.
- **Values never reach events, the audit log, sessions, the model's context or the console.**
  Nothing stores one: the policy holds a variable's *name*, the `secrets.provided` event holds
  secret names. And because a tool could put its secret in its result, every tool result of a
  run is searched for the values that run handed out (as they are and as JSON writes them) and
  they are replaced by `[secret removed]` before the result goes anywhere. The canary test
  hands a secret to a plugin that returns it, raises it and logs it, then searches every output
  and the database file for it.
- **What this is not.** A plugin is still in-process code and can read `os.environ` itself
  (section 1). The broker makes the right way the easy one and records it, and the example
  plugin test forbids `environ` there. Redaction removes exact copies: a tool that transforms a
  secret (base64, reversed, split in two) defeats it. And the backend is the environment only.

### 11. Review fixes (slice 2) (2026-11-26)

An independent review of slice 2 found no critical or high finding, four medium and six low
ones that were fixed here. Each fix has a regression test that fails on the code before it
(`tests/security/test_slice2_review_security.py`, `tests/integration/test_slice2_review_fixes.py`).

- **M1. Redact, then cut.** A tool result over 16,000 characters was cut to a preview and
  wrapped in JSON *before* the run's secrets were removed from it. A secret lying across the cut
  kept its first half (a prefix is not the secret, so nothing matched), and a secret with a
  quote, a backslash or a non-ASCII letter was written a second way by the wrapping and was
  missed whole. Now the registry reports the complete text next to the bounded one
  (`ExecutionOutcome.complete`), and the runtime removes secrets from the complete text and
  only then bounds it. *Why this shape and not a `scrub=` argument to `execute()`:* the order
  "redact, then bound" then lives in one place, the runtime, for every way a tool can run, and
  `content` stays bounded for any caller that passes it on unread. As a second line, `redact`
  also knows a value inside two layers of JSON, which is also what a tool produces when it
  returns `json.dumps(...)` as text.
- **M2. A limit of 0 is checked before the call, not after.** A cap of 0 was enforced like any
  cap: after a model response. So each of N runs made one paid call against a budget of
  nothing. The ledger's `reserve()` now takes `spends_nothing`, which the runtime sets only when
  every model that may answer (every route of a router) has a price of exactly 0, and it
  refuses a run whose cap would be 0 otherwise. No price is not a price of 0. This is in the
  ledger, under the same write lock as admission, so it holds for every caller and not only
  for the CLI's own check. It also applies to `max_cost = 0` in a workspace with a budget.
- **M3. A retry is a new model call**, and is asked about like one: cancellation and the stop
  check are looked at before every attempt after the first (the loop has just asked before the
  first). A stop between two retries used to be followed by every remaining retry, with a
  router by a call to the next route, and the run could still end as completed.
- **M4. One lost call no longer costs the whole remaining budget.** A run with no per-run
  limit reserves everything that is left, and a run whose cost is unknown was charged its
  reservation: one Ctrl-C during a model call locked a day's budget. The two options were a
  default per-run reservation, or a bound on what was lost. **Chosen: the bound.**
  A model call nobody saw the usage of has a worst case: its output is limited by the
  `max_output_tokens` the adapter sent, and its input by the size of the request (a token is
  at least one byte, and the serialized request is longer than what is sent, plus an allowance
  of 2,048 tokens for what a provider adds). The runtime works that out per lost call, at the
  highest price among the models that may have answered, and reports the sum with the tokens
  that *were* reported as `RunUsage.cost_ceiling`. The ledger charges
  `max(known, min(reservation, ceiling))`.
  *Fail closed stays:* the cost is still reported as unknown, the run is still stopped
  (`cost_unknown`), the charge is still shown as an estimate that `budget release` can replace,
  and with any model that has no price, or any unmetered call without a bound, there is no
  ceiling and the whole reservation is charged as before. The ceiling is a careful estimate
  and not a proof: a provider that bills more input tokens than the request has bytes would
  pass it. That is the same trust the price table already gets.
  *Why not a default reservation:* the harness ships no prices, so it has no number to default
  to, and a fraction of what is left would silently become the run's `max_cost` and stop a
  legitimate long run early. The knob that does this on purpose already exists
  (`vanthor budget set run`, `VANTHOR_MAX_COST`) and `budget set` still recommends it.
  *A crashed run's reservation is not released sooner.* A process that was killed settles
  nothing, so nothing is known about its calls and there is nothing to bound. Telling "dead"
  from "still running" before the run's time limit has passed would need a liveness signal
  that every process sharing the file agrees on, and a PID is not one (another machine, another
  container, a reused number). Releasing early could hand a living run's reservation to a
  second run, which is the overspend the reservation exists to prevent. So it stays: counted in
  full, releasable by a person after the time limit plus a minute. A per-run limit keeps it small.
- **L1. A budget change is compared and written in one transaction.** `set_budget` and
  `clear_budget` take the budget the command read (`expected`) and refuse if the stored one
  differs, under `BEGIN IMMEDIATE`, like `put_policy`'s revision. Before, "50 is lower than
  100, no question needed" could be decided against a budget that another command had already
  lowered to 10, and the raise was written unconfirmed with a wrong `from` in its audit record.
- **L2. `reserve()` validates before it touches the database**: a finite, non-negative
  `Decimal` limit, a three-letter currency, a real time limit. A negative limit used to be
  stored as the reservation, and one unreadable row stops every later run of the workspace.
- **L3. One currency per sum.** A period's runs in another currency than its budget are no
  longer added to it. They are listed (`PeriodStatus.other_currencies`, `budget show`), and
  while a period holds any, it admits nothing. Excluding them with a warning was the
  alternative, and that would be "unknown is zero".
- **L4. `SecretValue.__getstate__` and `__reduce_ex__` raise.** The default `__getstate__` of a
  class with slots returns the slots.
- **L5. Redaction knows more forms, and short secrets are refused.** Besides plain and JSON:
  percent-encoded (upper and lower case hex) and as `repr()`/`ascii()` write a string, each
  also inside JSON. A value under 8 characters is not handed out: removing every `abc` from a
  result shreds it, and not removing it leaks. The tool does not get it, the run says so
  (`secrets.provided` has `too_short`), and `secrets list` shows "too short".
- **L6. Provider namespaces are reserved, not two names.** `ANTHROPIC_*`, `OPENAI_*` and
  `OLLAMA_*` can't be mapped to a plugin, next to `VANTHOR_*` and a few named credentials. A
  test reads the gateway adapters and the settings and fails when one names a variable that is
  not reserved.

Not fixed here and filed as issues: a reservation that can leak when a run is cancelled a
second time while it settles, a cancel during the session write, the signal handler staying
installed when the CLI is embedded, the stop check's `lstat` on the event loop, and no
real-signal test on Windows.

### 12. Slice 3: the plugin host and the security evaluation (2026-11-26)

**Decision 1 is decided.** The founder chose option (b) on 2026-11-26: "Plugin host process
(one exception)". The design, the exact exception to the no-subprocess rule, the threat model
and the protocol are in [ADR-0019](0019-plugin-host-process.md). This section only records
what changes in the statements above. Where a section above says something different, this is
the current truth.

- **Section 1 ("what an in-process plugin is")** now describes `VANTHOR_PLUGIN_ISOLATION=
  in_process`, which is no longer the default. By default a plugin's code runs in a child
  process. The first promise in the table changes from "holds against nothing" to "the plugin
  is kept out of the harness's memory and environment, and can be ended". It is still consent:
  the plugin runs as the user's account, and the host is not a file or network sandbox.
- **Section 4, step 2 ("the package is imported")** happens in the child. The parent takes the
  snapshot, compares it with the grant and sends it. The child computes the digest again and
  imports from those bytes. Step 3's checks run in the child *and* the parent builds its tools
  from the manifest, so a child cannot report a different name, risk or approval flag.
- **Section 9's costs** ("the plugin's source stays in memory") now apply to the parent, which
  keeps the snapshot so that a child killed at a timeout can be restarted from the same bytes.
- **Section 10.2's limit** ("Python cannot kill a thread") no longer applies to plugin tools.
  The stop file is now also checked while a tool runs.
- **Section 10.3 ("what this is not")**: in its host process a plugin's environment holds no
  secret and no API key. The broker's values arrive in the one call they were resolved for.
- **Validation order.** For a hosted plugin tool the order is policy → approval → validate →
  execute, not validate → policy → approval → execute: the argument model is plugin code and
  runs in the plugin's process only for a call that was allowed (ADR-0019, section 5).

**The security evaluation** is `tests/security/evaluation/`, run in CI with everything else:

| Corpus | What it holds |
|---|---|
| Hostile plugins | Reads the API key, patches VANTHOR's policy classes, lies about its tools over the pipe, writes outside its directory, hangs (in a tool, while loading, ignoring terminate), floods its output, crashes, returns `NaN` and non-JSON, forges and oversizes reply frames, starts processes and leaves them, swaps its files after approval |
| Injections | Ten texts a fetched page might hold (instructions, fake approval lines, a policy document, terminal escapes), each returned as a tool result to a model that then "obeys" |
| Policy fuzzing | 4000 seeded random policy documents and requests against an independent statement of the rule |

Every test says whether it shows something **guaranteed** or something **not prevented**. The
second kind are the documented limits of a process boundary that is not a sandbox, kept as
tests so that the documentation cannot drift into claiming more.
`test_evaluation_coverage.py` is the index and checks itself against the suite.

## Alternatives considered

| Option | Why not |
|---|---|
| Build the subprocess plugin host now | It was forbidden by AGENTS.md §2 when this ADR was written. The founder approved it as one recorded exception on 2026-11-26 (section 12, ADR-0019) |
| Policy in a JSON file per workspace | A file edit leaves no record and cannot be atomic with the audit entry. The database already has scope keys, transactions and a migration runner |
| Audit as a JSONL file (the existing `JsonlSink`) | No scope isolation, no transaction with the policy change, and the event stream carries arguments and results |
| An HMAC key for the audit chain | The key would be a file the same user can read. It would look stronger and be the same |
| Always-on audit for every run | Breaks "a plain run creates no file". Left to the founder (decision 4) |
| Free-form capability strings | A typo becomes a capability nobody enforces. A closed list can be refused when unknown |
| Putting the audit types in `security/` | The SQLite adapter must be in `memory/`, and `memory/` cannot import `security/` |

## Decisions for the founder

Each has a recommendation. None is built.

1. **Real execution isolation for plugins.** **Decided 2026-11-26: option (b)**, built in
   slice 3 (section 12, ADR-0019). ADR-0019 lists the decisions that follow from it. Options: (a) stay in-process and trust on enable,
   which is slice 1; (b) a plugin host: one child process per plugin, started by one module with
   a fixed argument list and no shell, speaking JSON over stdin and stdout, with a scrubbed
   environment; (c) containers; (d) a WebAssembly runtime.
   **Recommendation: (b) in slice 3**, as a written exception to the no-subprocess rule for one
   file, like the experimental bridge's exception in ADR-0015. It gives three things nothing
   in-process can: the plugin cannot touch the harness's memory or policy, it does not inherit
   the API key, and a timed-out tool can be killed. It is a process boundary and not yet a
   sandbox: confining files and network needs OS features that differ per platform (Landlock and
   seccomp, `sandbox-exec`, AppContainer), which would be a further step. (c) needs Docker,
   which is not installed and is heavy for a laptop. (d) is the strongest and needs a new
   runtime dependency and plugins compiled to WebAssembly.
2. **Where secrets live.** Options: environment variables only (today); the OS keyring through
   the `keyring` package (a new dependency); a passphrase-encrypted file (needs `cryptography`:
   the standard library has no authenticated encryption).
   **Recommendation:** slice 2 builds secret *references* and the broker on environment
   variables, with no new dependency. `keyring` as an optional extra afterwards, like the
   `anthropic` extra. **Slice 2 built exactly that** (section 10.3). The store is still open.
3. **Authentication.** **Recommendation:** nothing beyond the OS account until the HTTP API
   exists, then token authentication designed with it. No signed approvals before that.
4. **Should every run be audited?** Today a run is audited once its workspace has a stored
   policy. Always-on would create the database on the first tool call of any run and end v0.3's
   "a plain run writes nothing". **Recommendation:** keep the current rule until v0.4 ships,
   then make the audit always-on and move the "nothing is written" promise to conversation
   content only.
5. **Anchoring the audit log.** **Recommendation:** nothing more for a single-user machine.
   `audit verify` prints the head hash, and `--expect-head` checks one noted elsewhere. An
   external anchor belongs with the server.
6. **Where plugins may come from.** **Recommendation:** local packages only, enabled by digest.
   No registry, no download command, no signature scheme until there is a second author.
7. **Two rules in this slice worth a deliberate yes:** plugin tool names must carry the plugin's
   prefix, and `VANTHOR_ALLOWED_TOOLS` stays a ceiling for built-in tools when a stored policy
   exists.
8. **Audit retention.** The log is append-only and has no delete. It stores digests, not
   content, so that this is tolerable. A retention or export command, if wanted, is a new
   decision because it is a way to remove evidence.

**Added by slice 2, each built the recommended way and easy to change:**

9. **UTC or local days for budgets.** Built: UTC (section 10.1 has the reasons).
   **Recommendation:** keep UTC. If local midnight matters more, the honest version is a
   time zone *stored with the budget*, not the process's.
10. **What an unknown cost is charged.** Built: the run's whole reservation, until a person runs
    `budget release`. With no per-run limit that is everything the budget had left, which is
    harsh after one Ctrl-C during a model call. **Recommendation:** keep it (the alternative is
    counting unknown as zero) and consider *requiring* a `run` budget or `VANTHOR_MAX_COST`
    before a day or month budget can be set. Today it is a printed note.
11. **Should usage always be recorded?** Built: only with a budget or `VANTHOR_RECORD_USAGE`.
    **Recommendation:** decide it together with decision 4 (always-on audit). It is the same
    question about "a plain run writes nothing".
12. **The stop file is global to a data directory.** **Recommendation:** keep it. A per-workspace
    stop can be added as a second file if it is ever needed.
13. **Exit code 130 for an interrupted run**, and SIGTERM treated like the first Ctrl-C.
    **Recommendation:** keep both.

## Consequences

- A tool can be added without editing VANTHOR, and it is subject to everything a built-in is.
- Two workspaces in one database can have different tools, different grants and separate logs.
- The CLI can ask a person, so `requires_approval` tools are usable for the first time.
- Enabling a plugin is friction on purpose: a changed file means enabling again. Plugin authors
  will feel this while developing.
- The database gains two tables (migration 4). A v0.3 database is upgraded in place the first
  time a management command or an audited run opens it.
- A run in a workspace with an enabled plugin that has changed or gone missing does not start.
  The message names the command that fixes it.
- `Tool`, `ToolContext` and `PolicyDecision` each gain one field with a default. Existing tools
  and policies are unaffected.
- Slice 2: the database gains three tables (migration 6), created the first time a budget is
  set or usage is recorded. `ToolContext` gains `secrets`, the policy document gains an optional
  `secrets` key that is left out when empty (so stored slice-1 documents and their hashes are
  unchanged), and a manifest gains an optional `secrets` list (a manifest without one has the
  digest it had). `AgentRuntime` gains `spending=`, `stop_check=` and `secrets=`, all optional.
- Slice 2: a workspace with a budget needs a price for every model it may use, or its runs do
  not start. That is the point, and it will be felt with a router whose fallback is unpriced.

## Security implications

This ADR is mostly security, so only the residual risks are listed here.

- **An enabled plugin is fully trusted code.** It can read the database and anything the OS
  user can. Since slice 3 it runs in its own process and does not inherit the API key, which
  stops `os.environ` and not a plugin that goes looking (ADR-0019, section 3). The enable
  question says this in plain words.
- **Importing a plugin runs its top-level code** before `register` is called and before its
  tools are checked. The digest check is what stands between "approved" and "run", and the
  import is served from the bytes that were checked (section 9). It covers the plugin's own
  package directory, not what that package imports.
- **Discovery trusts the Python environment.** Anything that can install a package or set
  `PYTHONPATH` could already run code in this process. VANTHOR adds no new way in: a discovered
  plugin still does nothing until a person enables it in a workspace.
- **The audit log does not survive its owner** (section 7's table).
- **Approval fatigue.** A person asked forty times says yes forty times. The policy has `allow`
  for tools that do not need a human, so that `approval` can stay rare.
- **The prompt shows what the model chose to put in the arguments.** It is sanitized for the
  terminal. It can still be misleading text, and the tool name and plugin shown above it are the
  harness's own.
- **Slice 2: a budget limits honest spending, not a hostile process.** The ledger is a file the
  OS user can edit, an enabled plugin runs as that user, and a budget is enforced by the
  `vanthor run` that reads it. It protects against a model that loops, a script that runs too
  often and a mistake. It was passed by at most one model call per concurrent run until
  2026-12-21, and since then by none whose provider reports what it was asked for (section 10).
- **Slice 2: the broker is a courtesy to honest plugins.** In-process code can still read the
  environment, the API key included. Redaction catches exact copies of a handed value in tool
  results, not a transformed one, and not a value the tool sends somewhere itself. A tool that
  calls `reveal()` has the string. Real containment is the plugin host (decision 1), where the
  child's environment holds only what the broker put there.
- **Slice 2: a mapped variable's value is whatever the shell has.** VANTHOR does not check that
  it is the intended secret, and a variable name in the policy tells a reader of the database
  which variable matters.
- **Slice 2: the stop file can be removed by anything that can write the data directory**, and
  it is checked between steps: a model call already on its way finishes (within the provider
  timeout) unless a person presses Ctrl-C.
