# Phases 2 and 3 — application boundaries and knowledge

[Roadmap](../../ROADMAP.md) · Requires the [Phase 1 gates](00-handoff.md).
These are proposed design contracts. Confirm decisions involving new dependencies,
storage formats or trust boundaries under the project's ADR process.

## Phase 2 — extract one use case at a time

Keep the Python modular monolith. The [baseline import map](../development/phase-0-baseline.md#3-architecture-cli-and-data)
shows why a directory rename alone would leave the CLI responsible for policy,
dispatch and persistence. Start with a single chat turn. Move one behavior at
a time while keeping the old entry point callable.

| Item | Keep | Change and validate |
| --- | --- | --- |
| A1 · S | CLI parsing, output and exit codes | Record CLI and in-memory fixtures for tool success, denial, stop, unavailable provider, truncation and memory off. Normalize generated IDs and time only. |
| A2 · M | `runtime/agent.py`, `core/messages.py` and gateway contracts | Extract a turn service from `cli/chat.py` and `cli/main.py`. Pass scope, input, session revision, permitted features and cancellation explicitly. Return outcome, usage, citations and effects. Prove CLI and test adapter parity. |
| A3 · M | Policy evaluation, human approval, secret filtering and durable audit | Build one execution policy from workspace, agent, run and interface constraints. Intersect permissions. A worker cannot inherit terminal authority. A retry cannot restore a disabled feature. |
| A4 · M | SQLite transactions, leases, scoped queries and migrations | Define narrow interfaces where the turn service actually needs storage. Move orchestration out of commands. Keep transaction ownership with the repository that enforces each invariant. Test rollback and concurrent edits with real SQLite. |
| A5 · M | Scheduler, worker claim checks and Forge approvals | Route a bounded queued task through shared services. Compare cancellation, budgets, redaction and audit with a foreground run. Preserve stage revision and recovery checks at the write boundary. |
| A6 · S | Public command names and stored records | Delete duplicate branches only after the replacement passes both fixture suites. Update import tests, architecture map, setup guide and upgrade notes. |

Proposed dependency direction is interface adapters → application use cases →
existing domain contracts. Adapters implement the interfaces and are wired at
startup. Core types stay independent of CLI, UI, SQL and provider SDKs.
No global service locator, distributed queue, new web service or database
migration is needed just to separate a function.

**Example acceptance run.** Execute the same calculator question through the
CLI and an in-memory adapter. Both return 425, one authorized effect and
equivalent usage. Disable tools, repeat, and verify zero tool invocations.
Repeat with a failed audit write, cancellation and a credential in the prompt.
Require the same refusal before any prohibited effect.

**Rollback.** Switch the adapter back to its previous implementation before
removing that path. Never execute old and new effectful implementations on
the same task for comparison.

## Phase 3 — a vault the owner can edit

An Obsidian vault is a directory of Markdown files. Reading it must work
without Obsidian running. Separate durable user knowledge from operational
state so a manual note edit cannot change an agent's permissions.

| Information | Authority | Retention and recovery |
| --- | --- | --- |
| Working context | Current run | Rebuild from permitted sources within the token budget. Discard temporary context at completion. |
| Episodes | SQLite sessions and approved run history | Apply retention, export and revision-bound deletion. Never automatically export full conversations. |
| Semantic memory | Human-approved Markdown facts, decisions and project notes after opt-in cutover | Preserve stable IDs and file history. SQLite search is derived and rebuildable. |
| Procedures | Reviewed, versioned workflow definitions | Notes can propose a change. Only a separately approved workflow revision can execute. |
| Access and effects | SQLite policy, approvals, audit, recovery records, usage and leases | Back up alongside the vault. A vault restore cannot grant permissions or replay a task. |

### K1 · S — define a disposable fixture

Use a separate approved root per user and workspace. Begin with
`Inbox/`, `Projects/`, `Decisions/`, `Reference/` and `Daily/`. Leave
`.obsidian/`, hidden paths, attachments, links to outside files and executable
content out of scope. Never infer scope from a note. Test two roots containing
the same filenames, note IDs and unique canary text.

Example note, sufficient to test round trips without personal data:

```markdown
---
id: dec-001
kind: decision
project: example
status: accepted
source: episode-017
review_after: 2027-03-01
---
# Keep transaction records in SQLite

A checkout write can outlive a database transaction. Preserve the intent
until the observed result is reconciled. Revisit if the effect store changes.
```

Treat every field as untrusted content. In particular, `status: accepted`
cannot act as a tool approval. Keep unknown metadata and unrelated text intact.
Reject ambiguous IDs and invalid encodings with a per-file diagnostic.

### K2 · M — read-only index first

1. Enumerate regular Markdown files inside the approved root using bounded,
   link-safe reads. Reject traversal, symlinks, junctions and ambiguous aliases.
2. Record scope, stable ID, relative path, content hash, headings, backlinks
   and source references. Reuse scoped search in `memory/sqlite_knowledge.py`.
3. Re-index changed files only. Recognize moves by ID. Preserve the last
   consistent index on an interrupted scan and mark unavailable sources stale.
4. Return excerpts with path, heading, revision and source. Revalidate before
   showing a citation. Suppress deleted, inaccessible or out-of-scope sources.

Run twice unchanged, rename a note, edit it externally, remove a source and
rebuild from scratch. Compare results for the same corpus. Cross-workspace
matches, statistics, counts and excerpts must all be absent.

### K3 · M — propose, preview, publish

Extract candidate facts and decisions from a selected episode. Show the
source, proposed Markdown diff, destination and expected current hash.
A person may accept, edit or decline. A changed hash invalidates approval.
Recheck scope, current bytes and credential filtering immediately before
publication. Use a recoverable intent for the file and index. On uncertainty,
inspect the observed bytes and stop for review. Never overwrite an unknown edit.

Test a refusal, a simultaneous editor save, a crash after publication, duplicate
capture and a malicious note requesting tool execution. Repeating an accepted
capture creates at most one note. No note text becomes an instruction.

### K4 · M — opt-in migration and reversal

Start with `memory/sqlite_assistant.py` and `cli/memory.py`. Produce a dry-run
manifest mapping each eligible fact to a note ID, source revision, path and
hash. Exclude raw sessions, secrets and pending approvals. Back up both stores,
import into a staging vault and compare counts, citations and representative
queries. Resolve duplicates and conflicts explicitly. Cut over one workspace
only after owner acceptance. Keep one authority per record and retain a
rollback manifest. Preserve post-cutover edits separately before reverting.
Never bulk-delete the old store as part of migration.

**Winston's memory.** The assistant's memory belongs to him alone. Before K4,
decide between a workspace of his own and an assistant ID in every key, and
whether learned facts need approval
([ADR-0025, section 14.8](../decisions/0025-v09-plan-home-assistant.md#148-winstons-own-memory)).

### K5 · M — continuity and correction

Generate a project brief from goals, accepted decisions, unresolved questions,
recent evidence and next actions. A decision records alternatives, rationale
and conditions for revisiting it. Link conflicting facts side by side and
ask which remains current. Review dates flag stale facts without erasing them.
Represent relationships as note links first. A graph database requires measured
need. For historical views, use retained versions only and indicate gaps.
Forgetting removes derived excerpts and graph edges, prevents automatic
re-import and explains what remains in the user's own files and backups.

**Exit exercise.** Seed two synthetic projects with contradictory decisions.
Ask why one design was chosen. Verify the cited decision, alternative and
superseding edit. Disable memory and prove no vault or retrieval reads. Restore
the index from an empty database without reconstructing any permissions.
