# ADR-0016: Persistent sessions and resume

- **Date:** 2026-11-25
- **Status:** Accepted
- **Deciders:** claude, under the founder's delegation for the v0.3 milestone. Merging the pull
  request that introduces this ADR is the founder's confirmation. The points the founder should
  look at first are listed under "Decisions to confirm".

## Context

The v0.3 release gate is "resume conversations and retrieve relevant project knowledge across
independent runtime sessions". This ADR covers the first half: a conversation survives the process
that had it, and a second, independent process can continue it. Knowledge ingestion and retrieval
come in a later slice. The design leaves room for them and builds none of it.

Until now an `Execution` held its messages in memory and they were gone when `vanthor run`
exited. `session_id` existed only as a label on events.

Persistence touches several promises the harness already makes:

- **ADR-0009** separates storage, retrieval and context assembly, and says stored records are
  isolated by user, project and workspace, and can be inspected, corrected and deleted by users.
- **AGENTS.md §2:** no new runtime dependency without the founder, no secrets in storage, and
  model output, tool results and retrieved content are untrusted data. Stored history is all three
  of those, read back later.
- **ADR-0006:** every run ends in exactly one terminal state. Storage is a new way to fail.
- **The roadmap** names PostgreSQL for v0.3. Nothing is deployed yet, the only interface is a CLI
  on one laptop, and a database server is a remote resource and a dependency.

Constraints: Pydantic stays the only runtime dependency, imports flow downward, `vanthor run`
without new flags behaves exactly as before, and CI runs the tests on Windows.

## Decision

### 1. One new package, `memory/`, with a storage protocol and one SQLite adapter

```text
src/vanthor/memory/
  store.py    Scope, SessionRecord, StoredMessage, the SessionStore protocol   (no SQL)
  sqlite.py   SQLiteSessionStore, the schema and the migration runner          (all the SQL)
```

`memory/` imports `core/` and nothing else from VANTHOR. It sits beside `context/`, `gateway/`,
`tools/` and `security/`: the runtime and the CLI use it, and it can't reach either.

```python
class SessionStore(Protocol):
    def get_session(self, scope, session_id) -> SessionRecord | None: ...
    def list_sessions(self, scope, *, limit=50) -> tuple[SessionRecord, ...]: ...
    def load_messages(self, scope, session_id) -> tuple[StoredMessage, ...]: ...
    def append_messages(
        self, scope, session_id, *, execution_id, messages, expected_count, title
    ) -> SessionRecord: ...
    def rename_session(self, scope, session_id, title) -> bool: ...
    def rewind_session(self, scope, session_id, *, turns=1) -> int: ...
    def delete_session(self, scope, session_id) -> bool: ...
```

- **Why a protocol?** The runtime depends on these seven methods, not on SQLite. A PostgreSQL
  adapter is a second class that implements them, chosen in the CLI's wiring, the same way a
  provider is chosen (ADR-0004). `tests/unit/test_session_store.py` is written against the
  protocol's behavior, so a new adapter can be run through the same tests.
- **Why one package and not `sessions/` plus `memory/`,** as ARCHITECTURE.md had sketched? A
  session here is a stored record plus two calls from the runtime (load, append). There is no
  session *logic* that would fill a package of its own, and AGENTS.md says not to create packages
  ahead of their code. ADR-0009 already names `memory/` as the home of durable conversation
  records. If sessions grow behavior (expiry, sharing, summaries), `sessions/` can be split out
  then, and the protocol is the seam.
- **Why is the protocol synchronous?** Its two callers are a CLI and one call at each end of a
  run, against a local file, where an operation takes about a millisecond. An async protocol
  would need a thread hop for SQLite and would make the CLI commands start an event loop to list
  three rows. When the HTTP API or a networked database arrives, an adapter can run on a worker
  thread, or the protocol can gain async twins. That is a decision for then (see "Consequences").

### 2. SQLite through the standard library

`sqlite3` ships with Python, so persistence adds no dependency, no server and no network.
PostgreSQL stays the roadmap's target for the multi-user deployment, behind the same protocol.

The adapter keeps to a few rules that matter more on Windows than on Linux:

- **One connection per operation.** Every method opens a connection, does its work in one
  transaction, and closes it (`contextlib.closing`). Nothing holds the file open between calls,
  so a test, or a user, can delete or move the database as soon as a call returns. Windows
  refuses to delete an open file, and an unclosed connection is also a `ResourceWarning`, which
  the test suite treats as an error. Opening costs well under a millisecond.
- **The default rollback journal, not WAL.** WAL is faster under concurrent writers but leaves
  `-wal` and `-shm` files beside the database. One writer at a time is what a CLI needs.
- **Explicit transactions.** The connection is in autocommit mode and every write starts with
  `BEGIN IMMEDIATE`, which takes the write lock up front. Two processes can't both read "4
  messages" and both append message 5. The second waits up to 5 seconds (SQLite's busy timeout)
  and then fails with a `StorageError`.
- **Parameters only.** No value is ever formatted into SQL text.
- **Private files.** The data directory is created with mode `0700` and the database with `0600`
  where the platform has such modes. On Windows the per-user profile directory provides this.

### 3. Schema and migrations

```sql
sessions(user_id, workspace_id, id, title, created_at, updated_at, touch_seq, message_count,
         PRIMARY KEY (user_id, workspace_id, id))
messages(user_id, workspace_id, session_id, position, execution_id, created_at, role, content,
         PRIMARY KEY (user_id, workspace_id, session_id, position),
         FOREIGN KEY (user_id, workspace_id, session_id) REFERENCES sessions ON DELETE CASCADE)
```

`content` is the `Message` as JSON (Pydantic's own serialization), so text, tool calls and tool
results round-trip exactly, with their IDs. `position` is the message's index in the
conversation. `execution_id` records which run added it, which is what "a turn" means when
rewinding. `touch_seq` is a counter that makes "most recently used" exact when two timestamps tie.

Migrations are an ordered tuple of `(version, name, statements)` in `memory/sqlite.py`. The
database's version is SQLite's `PRAGMA user_version`. On open:

1. A version higher than the newest known migration is refused: the file was written by a newer
   VANTHOR, and guessing at its layout could damage it.
2. Each pending migration runs in its own `BEGIN IMMEDIATE` transaction together with its
   `user_version` update, so it is applied completely or not at all. The version is re-read
   after taking the lock, so two processes starting together apply it once.

Migrations only go forward. There is no downgrade, and a migration that has shipped is never
edited: a fix is a new migration. Why not Alembic: it needs SQLAlchemy, which is two
dependencies to run what is today one `CREATE TABLE` script. The runner is about thirty lines.

### 4. Isolation: the scope is part of every key

A `Scope` is `(user_id, workspace_id)`. Both come from configuration (`VANTHOR_USER_ID`,
`VANTHOR_WORKSPACE_ID`, defaults `local` and `personal`), never from a model or a tool. The
workspace is today's stand-in for "project": one identifier that separates bodies of work.

- Every protocol method takes the scope first, and every SQL statement filters on both columns.
  There is no method that reads across scopes.
- The scope is part of the **primary key**, not only a filter. Two scopes can each have a session
  called `ses_1` and neither can see, overwrite, rename or delete the other's. A lookup with the
  wrong scope is "not found", the same answer as for an ID that doesn't exist, so nothing leaks
  about what other scopes hold.
- `tests/security/test_session_isolation.py` proves this for every method, and scans the
  adapter's SQL so that a statement added later without the scope filter fails a test.

What this is not: it is isolation between identifiers in one file that one OS user owns. Someone
who can read the file can read all of it. Authentication, and deciding who may use which
`user_id`, is v0.4.

### 5. Turns are saved whole, and only when they complete

A run's new messages (the objective, each assistant message, each tool-result message) are
appended in **one transaction**, just before the run enters `COMPLETED`. A run that fails, times
out, is cancelled or runs out of budget appends nothing.

Why: a run that stops half way can leave an assistant message asking for a tool with no result
after it. Providers reject a history like that, so saving it would make the session impossible to
resume. Saving whole turns means stored history is always well formed, with no repair step on load.

The cost: a failed run leaves no trace in the session. Its events still exist (`--events-file`),
and the session is exactly as it was, so the user can simply ask again. If a tool with side
effects ran before the failure, the next turn's model won't know. That is acceptable while the
only tool is a calculator and is listed under "Decisions to confirm".

Two processes continuing the same session at once are detected, not merged: `append_messages`
takes the number of messages the run loaded (`expected_count`), and if the session has a different
number now, it raises `SessionConflict`. Interleaving two conversations would produce a history
neither user saw. (The count alone turned out not to be enough. See "Review fixes" at the end:
the check is now on a per-session revision.)

### 6. Storage failures end the run, fail closed

| When | What happens |
|---|---|
| History can't be loaded (unreadable file, newer schema, a stored row that isn't a valid message) | The run ends `FAILED` with `storage_error` before any model call |
| The turn can't be saved | The run ends `FAILED` with `storage_error` or `session_conflict`. `Execution.result` still holds the answer, and `--json` shows it |

Why fail a run whose answer exists? The user asked for a conversation that continues. Reporting
success while the turn is missing would make the next resume silently diverge from what the user
saw. It follows the same rule as an unknown cost under `max_cost` (ADR-0012): when the harness
can't keep a promise, it says so instead of approximating.

### 7. Stored content is untrusted when it comes back

- Rows are parsed back through `Message`'s own validation. A row that doesn't parse is a
  `StorageError`, not a skipped message.
- **System messages are never stored and never loaded.** The system prompt is not part of the
  history: `ContextBuilder` supplies it for every request. A stored `system` row can only mean
  the file was edited, and replaying it would let stored data speak with the harness's voice. The
  adapter refuses to write one and refuses a session that contains one.
- Replayed tool results are covered by the same system-prompt sentence as fresh ones ("untrusted
  data, not instructions"). Resuming changes nothing about policy: a tool call the model makes
  after reading old history goes through the same validation, policy and approval.
- Everything the CLI prints from storage (titles, message text, tool results) goes through
  `terminal_safe`, like live output.
- **Nothing but conversation content and timestamps is stored.** No settings, no API key, no
  environment. If a user types a secret into an objective it is stored like any other text, which
  is why sessions can be inspected and deleted.

### 8. Persistence is opt-in, and says where it writes

`vanthor run "..."` stores nothing, exactly as before.

| Command | Effect |
|---|---|
| `vanthor run "..." --save` | Save this conversation as a new session |
| `vanthor run "..." --session ID` | Continue session `ID`, and save the new turn. Unknown ID: exit 2 |
| `vanthor run "..." --resume` | Continue the most recently used session in this scope |
| `VANTHOR_PERSIST_SESSIONS=true` | Every run saves, as if `--save` were given |
| `vanthor run "..." --no-save` | Don't save this run, whatever the environment says |

Why opt-in: prompts are personal. A tool that starts writing every prompt to a file after an
upgrade, without being asked, has surprised its user. Opt-in also keeps every existing behavior,
test and CI job unchanged. Whenever a run will save, it prints one line with the database path and
the scope before it starts.

The database is `VANTHOR_DB_PATH`, or `vanthor.db` inside `VANTHOR_DATA_DIR`, or the per-user
data directory of the platform: `%LOCALAPPDATA%\vanthor` on Windows,
`~/Library/Application Support/vanthor` on macOS, `$XDG_DATA_HOME/vanthor` or
`~/.local/share/vanthor` elsewhere. Never the current directory: a database in a project folder
gets committed by accident. (This is the logic of the `platformdirs` package, written out in
twenty lines to avoid the dependency.)

### 9. Inspect, correct, delete

```text
vanthor sessions list [--limit N] [--json]     newest first, with titles and message counts
vanthor sessions show ID [--json]              every stored message, in order
vanthor sessions rename ID TITLE               correct the title
vanthor sessions rewind ID [--turns N]         remove the last N turns
vanthor sessions delete ID                     remove the session and all its messages
```

"Correct" is `rename` and `rewind`. Rewinding drops whole turns from the end, so what remains is
still a well-formed history. Editing the text of a stored message in place is deliberately
missing: it would let a transcript claim the model said something it didn't, and a history edited
in the middle may no longer match the tool results that follow. Removing is honest. Rewriting isn't.

These commands never create a database: with no file, `list` says there is nothing stored. They
use the same scope as `run`, so they can only see and delete that scope's sessions.

### 10. How the runtime resumes

`AgentRuntime(sessions=store)` turns persistence on for that runtime. In `run()`:

1. The execution is created and enters `RUNNING`, as before.
2. The session's messages are loaded and placed **before** the new objective in
   `Execution.messages`. `Execution.history_length` remembers how many came from storage. A
   `session.loaded` event reports the count (0 for a new session).
3. The loop runs unchanged. It already hands `Execution.messages` to the `ContextBuilder` for each
   model call, so the model sees the earlier conversation with no change to the loop or to any
   provider.
4. On the way to `COMPLETED`, the messages after `history_length` are appended, and a
   `session.saved` event reports how many. Then the usual terminal events follow.

The events carry IDs and counts, never message content. A caller that passes a `session_id` that
isn't stored yet gets a new session with that ID. The CLI is stricter: `--session` with an unknown
ID is an error, because a typo should not silently start a new conversation.

### 11. A context budget, in whole turns

A resumed history can be longer than a context window, and every model call re-sends it and pays
for it. `ContextBuilder` now takes a `ContextBudget`:

- `max_messages` (default 200, `VANTHOR_MAX_CONTEXT_MESSAGES`)
- `max_chars` (default 200,000, `VANTHOR_MAX_CONTEXT_CHARS`), counting message text, tool-call
  names and arguments, and tool results.

The rule, in `context/budget.py`:

1. Split the messages into **turns**. A turn starts at a user message and runs to the next one.
2. The last turn (the one in progress) is always sent whole.
3. Walk backwards through the earlier turns and keep each one while everything kept so far stays
   within both limits. Stop at the first turn that doesn't fit.

- **Why whole turns?** A tool call and its result are always inside one turn, so a pair can never
  be split, and the context always starts with a user message. Both are things providers require.
- **Why stop at the first turn that doesn't fit,** instead of skipping it and trying older ones?
  The model then sees one unbroken stretch of recent conversation. A history with a hole in the
  middle reads as if nothing happened there.
- **Why characters and not tokens?** Counting tokens exactly needs each provider's tokenizer.
  Characters are exact, deterministic and the same for every provider. About four characters make
  a token in English, so the default is roughly 50,000 tokens.
- **What it costs:** older turns are simply not sent. Nothing summarizes them, and one very large
  old turn hides everything before it. The stored session keeps everything. Compaction and
  retrieval of older material are the next slice's job, and this function is where they plug in.
- The budget limits history, not the current run. A current turn larger than the budget is sent
  anyway, and the execution limits (iterations, tool calls, tokens) bound it as before. A run that
  doesn't resume has one turn, so nothing changes for it.

When messages are left out, the runtime emits `context.trimmed` with the counts.

### 12. The mock can use history

So that resume can be demonstrated and tested end to end with no model, `ArithmeticMockProvider`
learned two things: "What was the previous result?" answers from the earlier conversation, and
"that" stands for the previous result in an arithmetic objective ("Now multiply that by 2", which
also goes through the calculator). With no earlier result in context, it says so.

`tests/integration/test_session_resume.py` runs `python -m vanthor` several times as separate processes
against one database file and checks that the second answers from the first's conversation.

## Alternatives considered

| Option | Why not |
|---|---|
| PostgreSQL now | A server to install and run, a driver dependency and credentials, before there is a second user or a deployment. The protocol keeps the door open |
| SQLAlchemy and Alembic | Two dependencies and an ORM for two tables. Also hides the SQL the founder is here to learn |
| JSON or JSONL files, one per session | No dependency either, but no transactions: a crash mid-write leaves half a turn, and concurrent appends corrupt the file. Listing means opening every file |
| Persist the event log and rebuild history from it | Events are an audit trail with their own shape and sanitizing. Tying resume to them would freeze the event format |
| Save each message as it happens | Survives a crash mid-run, but stores half-finished turns that then need repairing on load (§5) |
| Persist every run by default | Surprising and a privacy risk (§8). Would also change what every existing test and CI job leaves on disk |
| The CLI loads and saves, the runtime stays unaware | Every later interface (API, scheduler) would have to repeat it, and storage failures would not be execution states with events |
| Trim history message by message | Can split a tool call from its result, or start the context with an assistant message |
| Summarize old turns with the model | A model call inside context assembly: cost, latency, a new failure mode and non-determinism. Worth its own ADR |
| A key-value `MemoryStore` general enough for knowledge too | Guessing the retrieval slice's needs before it exists. Sessions and knowledge items will share the scope and the database, not necessarily an interface |

## Consequences

- A conversation can be continued by a later, independent process, which is half of the v0.3
  release gate. The other half (project knowledge) will add its own tables through a new
  migration and its own protocol next to `SessionStore`, reusing `Scope` and the migration runner.
- `vanthor run` without flags is unchanged: nothing is stored and no file is created.
- The runtime does synchronous disk I/O twice per persisted run, inside the event loop. For a
  local SQLite file that is about a millisecond. For a networked database it would not be
  acceptable: that adapter will have to run on a worker thread or the protocol will need an async
  form.
- SQLite allows one writer at a time. That is fine for a CLI, and it is the reason this adapter
  is not the one for the multi-user API.
- A session lives in one scope forever. There is no command to move one.
- The session grows without bound. Only the *context* is budgeted. Retention and pruning are not
  built.
- Failed runs are not part of the stored conversation (§5).
- `runtime/agent.py` gained a load step, a save step and a trim event. The loop's order of
  model, validation, policy and tools is untouched.
- The dependency rule in AGENTS.md §5 gains one name:
  `cli → runtime → {context, gateway, tools, security, observability, memory} → core`.

## Decisions to confirm

1. **SQLite first, PostgreSQL later behind the same protocol.** The roadmap says "PostgreSQL
   integration" for v0.3. This slice doesn't do it, to avoid a dependency and a server.
2. **Persistence is opt-in** (`--save`, `--session`, `--resume`, or
   `VANTHOR_PERSIST_SESSIONS=true`). The alternative is on by default with a notice.
3. **The default location** is the per-user data directory (`%LOCALAPPDATA%\vanthor\vanthor.db`
   on the laptop). The database is **not encrypted**: it relies on the OS account.
4. **Only completed runs are saved** (§5). The alternative keeps failed runs in the history and
   repairs dangling tool calls on load.
5. **A run whose turn can't be saved is reported as failed** even though an answer exists (§6).
6. **"Correct" means rename and rewind, not editing message text** (§9).
7. **Workspace stands in for project.** The scope is `(user, workspace)`. If projects need to be
   separate from workspaces, that is a third column and a migration.
8. **The context budget defaults** (200 messages, 200,000 characters) and the fact that older
   turns are dropped without a summary (§11).
9. **`memory/` only, no `sessions/` package** (§1), which changes the plan in ARCHITECTURE.md.
10. **A hand-written migration runner** instead of Alembic (§3).

## Security implications

- **New data at rest.** Prompts, model answers and tool results are written to a file when the
  user opts in. It is readable by the OS account that owns it and is not encrypted. The file's
  location is printed whenever a run saves.
- **No secrets by construction.** The store receives `Message` objects and nothing else. Settings
  and credentials never reach it. A test checks that an API key in the environment does not
  appear in the database file.
- **Isolation** is in the primary key and in every statement, and is tested per method (§4).
- **Tampering.** Someone who can write the database can change what the model is shown as
  history. Validation on load limits this to well-formed user, assistant and tool messages, and
  the refusal of `system` rows keeps stored data out of the instruction channel. It can't make
  stored text trustworthy, which is why policy and approval never depend on history.
- **Injection.** SQL is parameterized. Session, user and workspace IDs must match
  `[A-Za-z0-9][A-Za-z0-9._-]{0,63}`, and none of them is ever part of a file name.
- **No new code execution surface.** `sqlite3` is used without extensions, and JSON is the only
  serialization. `pickle` stays banned in `src/`, and the invariant tests are unchanged apart
  from adding `memory` to the layering table.
- **Terminal safety.** Stored text is printed through the same sanitizer as live output.

## Review fixes (2026-11-25)

From the independent review of the v0.3 pull request. Each has a regression test that fails on
the code as it was.

**Conflict detection only counted messages (M5).** A run loads four messages. Meanwhile the last
turn is rewound and another run appends a different turn of the same length. The session has
four messages again, the count matches, and the first run's answer is appended after a turn it
never saw.

- Sessions now have a **revision**: a random token (`uuid4`) replaced on every change to the
  messages (append, rewind). `SessionStore.load_session` returns the messages and their revision
  from one read, and `append_messages(expected_revision=...)` raises `SessionConflict` when the
  session's revision is different. The count check stays, with its more specific message.
- *Why a random token and not a counter.* A counter repeats: delete a session at revision 2,
  create it again, append twice, and it is at revision 2 with different messages. A random token
  has no such case. The last message's ID was the other candidate, but messages have no ID, only
  a position, which is the count again.
- Renaming a session does not change its revision: the title is not the conversation.
- **Migration 3** adds `sessions.revision TEXT NOT NULL DEFAULT ''`, following the existing
  pattern (one transaction, `PRAGMA user_version` last). A session from before has the empty
  revision until its messages next change, and is checked against that.

**Storage calls ran on the event loop (L7).** `_load_session` and `_save_session` called SQLite
directly from the coroutine. A writer in another process holds the lock for up to the
five-second busy timeout, and during that time the loop could not enforce the run's own timeout
or cancellation. Both now run in a worker thread (`asyncio.to_thread`), like retrieval.

One consequence needs saying out loud. A thread can't be stopped, so a save that has started
will finish whether or not the run is still waiting for it. If the run's timeout fires during the
save, the runtime waits for the write's outcome before ending the run, and records it: the run
ends as `timed_out` **with** `session_saved` true and a `session.saved` event. That is an
exception to "a run that doesn't complete saves nothing", limited to the moment the save is
already in flight, and the alternative (reporting "not saved" for a turn that is in the
database) would be a false record. The stored turn is a whole turn either way.

**A bad session ID was only caught at save time (L8).** The store validated the ID in
`append_messages`, which runs after the model has answered. An API caller passing
`session_id="has space"` paid for a model call to be told the ID was bad. The runtime now
checks the ID against the same pattern before it loads anything, and the run fails with
`storage_error` and zero model calls.
