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
