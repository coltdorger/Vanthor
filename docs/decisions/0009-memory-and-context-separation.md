# ADR-0009: Separate memory storage, retrieval and context assembly

- **Date:** 2026-11-24
- **Status:** Accepted (context assembly implemented; memory planned for v0.3)

## Context

What a model sees determines what it does, and context windows cost money. Mixing "where facts
are stored", "which facts are relevant" and "how the prompt is laid out" into one component makes
each impossible to test or swap.

## Decision

Three responsibilities with separate interfaces:

1. **Storage** (v0.3, `memory/`): durable records of conversations, knowledge and decisions,
   isolated by user, project and workspace, and inspectable, correctable and deletable by users.
2. **Retrieval** (v0.3): ranks stored items for an objective (keyword first, pgvector when needed).
3. **Context assembly** (`context/`, now): builds the `ModelRequest` from the system instructions,
   history, retrieved items and tool specs, and later applies token budgeting and compaction.

The runtime asks the `ContextBuilder` for a request each iteration, and providers only see the
result. VANTHOR keeps its own history and never relies on a provider's server-side conversation state.

## Consequences

- Today's `ContextBuilder` is deliberately small (prompt + history + tools). Retrieval and
  budgeting slot in without touching the runtime or providers.
- Tool results and retrieved content enter context marked as untrusted data.
