# ADR-0005: Structured tool execution

- **Date:** 2026-11-24
- **Status:** Accepted

## Context

Tools are where model decisions turn into real effects, so they are the primary risk surface. We
need a uniform way to describe, validate, authorize, run and audit tools, and new tools must be
registerable without editing the loop (FOUNDATION §6.4).

## Decision

- A `Tool` is a frozen dataclass: a constrained `name` (`^[a-z][a-z0-9_]{0,63}$`), a
  `description`, a **Pydantic `args_model`** (the JSON Schema shown to the model *and* the
  validator for what it sends back), a `handler` (sync or async), and security metadata (`risk`,
  `requires_approval`, `timeout_seconds`, `tags`).
- The `ToolRegistry` enforces unique names and provides two separate steps:
  `validate()` (name lookup against the *exposed* set, then strict schema validation) and
  `execute()` (run with a timeout, normalize output to bounded JSON, contain crashes).
- The runtime calls **validate → policy → (approval) → execute**, in that order.
- Every rejection or failure becomes a `ToolResult(is_error=True)` with a machine code
  (`unknown_tool`, `invalid_arguments`, `permission_denied`, `approval_declined`,
  `tool_timeout`, `tool_crashed`, `duplicate_tool_call`, …), so the model can recover.
- Handlers receive a `ToolContext` with identifiers only, never the runtime.
- The demonstration `calculator` takes `{operation, a, b}`. There's no expression parsing and no
  `eval`, and operands and results are bounded.

## Alternatives considered

| Option | Why not |
|---|---|
| Free-form string arguments | Can't be validated, and invites injection |
| JSON Schema written by hand | Duplicates the type definition, so the two drift apart |
| Decorator-based registration via import side effects | Implicit, and hard to reason about which tools exist |
| A calculator that evaluates an expression with `ast` | Safe only if done perfectly, and needless for a demo |

## Consequences

- Adding a tool is one module and one `register()` call, with zero loop changes.
- Pydantic validation errors are reported to the model in a compact form.
- Output is capped at 16k characters to protect the context budget.

## Security implications

Validation happens before authorization, so policies see typed data. Unexposed tools look
"unknown" to the model. Crash details are never leaked. Destructive tools must require approval
at registration time.
