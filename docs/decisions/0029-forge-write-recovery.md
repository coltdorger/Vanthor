# ADR-0029 — Recover interrupted Forge writes

Accepted 2026-12-14 by the founder for Phase 1, B05. This revises the
write guarantees of ADR-0022 and batch imports in ADR-0026.

## Context

A process can die after a file is truncated or flushed and before SQLite
commits. SQLite can roll back its own rows only. Recording a coder import
one file at a time also lets a prefix of an interrupted import look complete.

## Decision

Migration 26 adds one reusable intent slot per user, workspace and assignment.
One tool call is a batch. A coder import puts every admitted file in one batch.
The first transaction checks authority, paths, history and cumulative limits
and saves the intended paths, originals, hashes, sizes and run identifiers.
The second checks the batch identifier and authorization again, stages all
change and audit rows, publishes files through the existing descriptor checks,
and verifies the results. Clearing the slot commits with the rows.

A reclaimed coder checks the approved checkout and runs reconciliation
before dispatch. A person can also run `vanthor forge changes ID --reconcile`.
Ordinary inspection stays read-only. Recovery checks prior files and the batch
under the SQLite write lock. It never writes, removes or renames a file.

| Observed checkout | Action |
| --- | --- |
| All original bytes or original absence | Clear the intent without recording a write |
| All intended hashes and sizes | Record every change and audit entry once and clear the intent |
| Mixed, torn, inaccessible, or inconsistent | Keep the intent and block further writes, export, push and checkout release |

Use `vanthor forge changes ID` to identify pending paths. Inspect the entire
batch and any prior changes. Preserve unrelated edits. After human review,
restore the original state or establish the complete intended result and
rerun reconciliation. A failed assignment stays failed. Reconciliation
does not approve another run or grant a lease.

## Alternatives and consequences

Automatic completion would write under potentially stale authorization.
Blind rollback could destroy a person's intervening edits. Renaming files
would change Forge's filesystem policy and still leave a multi-file gap.
The chosen policy costs another database commit and file reads. It can
hold a checkout until a person intervenes. The lock coordinates Forge
writers only. External editors can still change files after verification.
This covers process interruption and database failures. It does not promise
atomic filesystem snapshots or power-loss durability for directory entries.
Pre-migration crashes have no intent and require manual inspection.

## Security implications

The database temporarily retains original text for each path. It must be
protected like the change ledger. The intent excludes the lease credential
and new file bodies. Audit rows use the existing path digest. Recovery
uses approved paths and the existing safe reader. It does not call a model,
start a shell or contact GitHub.

## Amendment, 2026-12-15: what recovery asks, who may run it, and the way out

Accepted by the founder on 2026-12-15, after the independent review of
Phase 1 (findings R2 and R4). The design above stands. Three things change.

### 1. Recovery asks about integrity, not about authority to write now

Recovery checked a stored batch with the same function that authorizes a
new write, with a few exceptions. One check that stayed was the sandbox
mark: an assignment approved for the sandbox may write only while the
repository carries the mark. If a person cleared the mark while a batch
was pending, recovery refused. Cancelling refused too, because a pending
batch blocks the release of the checkout. The assignment could be neither
recovered nor cancelled until the mark was set again.

The two questions are different:

- **May a file be written now?** That needs the mark, a live lease and an
  open stage. It is asked of every new write, and still is.
- **Can this stored batch and this checkout be trusted as a record?** That
  needs the batch to decode, to belong to this approval and task, to stay
  inside the approval's paths and bounds, and every file to be either as it
  was or as intended. Recovery asks only this, because it writes no file:
  it records what a write that was allowed when it began left behind, or
  drops it.

So recovery no longer asks for the sandbox mark. A cleared mark still
stops the next run (`sandbox_cleared`), every further write, and the push.

### 2. Recovery is a recorded decision, and needs the role that may cancel

`vanthor forge changes ID --reconcile` changes what the ledger says, and
ran under the role that may only look, leaving no record of its own. Now:

- `--reconcile` and `--abandon` need the `decide` permission (owner or
  operator), like `forge assign cancel`. The plain listing still needs
  only `read`.
- A batch that recovery resolves leaves `forge.batch.reconciled` in the
  same write: the assignment, the repository, `discarded` or `recorded`,
  a count of files, and the account (or `forge` for the worker's own
  recovery before a retried run). Never a path.

### 3. `--abandon`: the explicit way out

Some batches can't be resolved: a file that is neither as it was nor as
intended and that nobody can restore, a stored batch that no longer
decodes, a checkout whose commit moved, a path the built-in protected list
has since closed. Until now the only remaining tool was a SQLite editor,
which is the habit a ledger exists to make unnecessary.

`vanthor forge changes ID --abandon` shows the paths the batch names
(as data), says what abandoning means, and asks a person at a terminal.
There is no `--yes`. After a yes, in one write:

- the stored batch is cleared;
- an assignment that was still in a stage fails (`forge.stage.failed`,
  reason `invalid`), so nothing more is written, reviewed or pushed for it;
- `forge.batch.abandoned` records the account, the state it was in, the
  count of files, whether the batch could be decoded, and how it was
  confirmed.

**No file is read, written or removed.** The checkout may hold bytes that
no row of the change set explains. That is why the assignment fails and
why it keeps the checkout: the person looks at the files and then runs
`forge assign cancel ID`, which now succeeds and gives the checkout back.

A writer that is between its two transactions when a batch is abandoned
finds its batch identifier gone and publishes nothing, the same fence that
protects it from a concurrent reconcile.

*(Added 2026-12-21, review finding R8.)* A writer stopped by that fence is
told that nothing was written and that its write was superseded. It used to
get the "partial or uncertain write batch, inspect the checkout" answer,
which is for a batch that may have touched files. A fenced writer touched
none, and the batch that may now stand in its place belongs to another
writer.

### Why not the alternatives

- **Let cancel clear a pending batch.** One command fewer, but cancel
  would then silently discard the only record that a file may be torn.
  A separate, worded question makes the person say they have looked.
- **Let abandon restore the originals.** The database holds the original
  text, so it could. It would overwrite whatever is in the file now,
  including a person's own repair. Recovery never writes a file, and this
  keeps that true.
- **Keep the sandbox check and tell the person to set the mark again.**
  It works, and it asks someone to re-grant a permission they withdrew on
  purpose in order to clean up.

## Amendment, 2026-12-16 (Phase 1, B11): a write whose run has left

A write is one tool call. Its work blocks, so it runs in a thread, and the
longest wait in it is the wait for the database's write lock. If the tool's
timeout passed or the run was stopped during that wait, the caller had been
told the call was over, and the thread still went on to publish.

`repo_write` is now a coroutine (ADR-0005, amendment of the same date). A
timeout or a stop cancels it, and that is passed on to its thread. The
tools module starts no thread itself: `file_tools()` is handed the way to
leave the event loop by the module that builds the tools for a run, and
tools built without it write on the loop, where nothing overtakes them. The
publish step begins with one question, asked under the second write lock
and before any byte changes: has the caller left? If yes, the write is
refused with the new word `abandoned`. It is a refusal before mutation,
like `hash_mismatch` and `link`: the rows of the step are undone, the
intent is closed, the batch is not partial, nothing needs recovery, and
`forge.refused` records it. The same write asked again is made.

A write that is past that question when its caller leaves is finished: the
file, its row, its record, and the intent closed. Stopping it half way is
exactly the torn state this ADR exists to avoid, so it is not attempted.
The caller's `tool_timeout` says that a change that had begun may still be
completed, and `repo_read` shows which it was.

What is unchanged: a process that dies inside the publish step leaves the
intent, and recovery deals with it as before.

## Amendment, 2026-12-21 (review finding R10): a batch is one file

The decision above says "a coder import puts every admitted file in one
batch". The coder import was removed with the Claude Code bridge (ADR-0030,
R7). The store kept its half: `record_write` took a list of further files
and published them in turn. Nothing called it, in the source or in a test.

It was also wrong. It checked each file's preconditions only when that
file's turn came, so a batch of two whose second file had changed on disk
published the first and then refused: one new file in the checkout, both
paths listed `partial`, and a person to sort it out. A write of several
files has to check every file before it changes any.

The path is removed, not repaired. A repair would be code for a caller that
does not exist, checked by no real use, and what it must check depends on
that caller (the coder returns only with an approved confinement design,
ADR-0030). So:

- `record_write` takes one file. A stored intent is still a list, of one.
- Reading is unchanged. A database may still hold a batch of several files
  from an interrupted import, and `reconcile`, `forge changes` and
  `--abandon` treat it as before. A test stores such a batch and resolves it.
- Whoever brings back a write of several files adds the publish path with
  it, and its first rule is: every precondition of every file is checked
  before the first byte changes.
