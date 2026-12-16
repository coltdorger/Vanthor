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

## Amendment, 2026-12-16 (Phase 1, B11): what a timeout may say, and tools that change things

`execute()` runs a synchronous handler in a thread, and Python can't end a
thread. When the tool's timeout passes, or the run is stopped or
interrupted, the runtime goes on and the handler runs to its end behind it.
Measured with Forge's `repo_write`, which was synchronous: the model was
told "tool timed out", the file did not exist, and 1.2 seconds later the
file was written.

Two rules follow. Neither changes what a handler is handed: `ToolContext`
is the same six fields of plain data, and the invariant tests that pin
them are untouched.

- **A `tool_timeout` does not say that nothing happened.** Its message now
  ends: "A change the tool had already begun may still be completed: look
  at the result before asking for it again". True for every tool, and the
  only honest thing to say about a thread.
- **A tool that changes something is a coroutine that passes its
  cancellation on.** A coroutine handler is really cancelled by its
  timeout and by a stop. If its work blocks, that work runs in a thread
  through `off_loop()` (`tools/registry.py`), which hands the work one
  question, "has my caller left?", and sets the answer on cancellation.
  The work asks at the last moment before the change. `repo_write` is the
  first such tool (ADR-0029, amendment of the same date). A synchronous
  handler remains right for a tool that only reads or computes.

*Considered and dropped: telling every handler through `ToolContext`* (a
function the handler can ask, set by the registry). It worked, and it
failed two security invariant tests, rightly: what a handler is handed is
plain data and nothing that leads back into the harness, and widening that
is a decision for the founder, not a side effect of a repair. The rule
above gets the same result with nothing new handed to a handler.

*Considered and dropped: the tool starting its own thread.* Forge's tools
module would have imported `asyncio` and `threading`. A security test pins
that module's imports so that nothing under `forge/` can start anything,
and `asyncio` can start a process. So `off_loop()` lives with the registry,
which already runs handlers in threads, and a module that is not allowed to
start things is handed it by the module that builds its tools
(`cli/forge_run.py`), as one function.

*Not done:* `delegate`, `remember` and `hand_off` are still synchronous
handlers that write one row. See the devlog of this date.

