# ADR-0006: Explicit runtime state machine

- **Date:** 2026-11-24
- **Status:** Accepted

## Context

Executions will eventually be long-running, persisted, resumed, approved asynchronously and
observed in Mission Control. Implicit status flags ("is_running", "done", "error") create
impossible combinations and make recovery logic guesswork.

## Decision

- `ExecutionState` enumerates exactly: `created`, `queued`, `running`, `awaiting_tool`,
  `awaiting_approval`, `completed`, `failed`, `cancelled`, `timed_out`, `budget_exhausted`.
- Legal moves are one declarative table, `TRANSITIONS`. Terminal states have no exits. An
  illegal move raises `InvalidStateTransition`.
- Only the runtime mutates the state, through `Execution.transition()`, and every transition
  emits a `STATE_CHANGED` event with `from`/`to`.
- All exits funnel through one `_finish()` path, which sets `error_code`/`error_message`,
  stamps `finished_at`, and emits exactly one `EXECUTION_COMPLETED` or `EXECUTION_FAILED`.
- Limits map to distinct terminal states: `timed_out` (wall clock), `budget_exhausted`
  (iterations, tool calls, tokens), `cancelled` (token or task cancellation), `failed`
  (provider or invalid response).

## Alternatives considered

| Option | Why not |
|---|---|
| Boolean flags | Impossible combinations, no audit trail |
| A state-machine library | Our machine is small. A table plus a check function is clearer and has no dependency |
| A single `failed` state with reasons | Loses information callers act on differently (retry a timeout vs. raise the budget) |

## Consequences

- Persistence (v0.3) can store the state and replay events. Resume logic switches on a closed set.
- Tests can assert the full transition sequence of an execution.
- `queued` exists for the background scheduler (v0.5) but isn't used yet.
