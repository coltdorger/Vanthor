# ADR-0004: Provider-independent model interface

- **Date:** 2026-11-24
- **Status:** Accepted

## Context

VANTHOR must work with Anthropic, OpenAI, Google, Ollama and llama.cpp models, and route between
them (FOUNDATION §4.1, §6.3). Each SDK has its own message shapes, tool-call formats, stop reasons
and error types. If the runtime touched any of them, every new provider would mean a runtime change.

## Decision

- VANTHOR owns the conversation types (`core.messages`: `Message`, `ToolCall`, `ToolResult`,
  `Usage`) and the gateway contract (`gateway.provider`: `ModelRequest`, `ModelResponse`,
  `StopReason`, `ToolSpec`, and the `ModelProvider` protocol with `async complete()`).
- Adapters translate both ways and are the **only** code allowed to import a provider SDK.
- Errors are normalized to `ProviderError(retryable: bool)`. Retry policy lives in the runtime,
  not in adapters.
- All types are immutable, so recorded history can't be mutated after the fact.
- We begin with **deterministic mock providers**. `ArithmeticMockProvider` behaves like a tiny
  tool-using model, and `ScriptedMockProvider` replays exact responses and failures for tests.

## Alternatives considered

| Option | Why not |
|---|---|
| Use one provider's format (e.g. Anthropic's) as canonical | Leaks one vendor's quirks into the core |
| A translation library (LiteLLM etc.) | It's a large dependency doing exactly the job we want to own and understand |
| Separate interfaces per capability from day one | Premature. Streaming and embeddings get added when needed |

## Consequences

- Adding a provider = one adapter + passing a shared contract test suite (planned for v0.2).
- Features unique to one provider need a deliberate extension to the common types.
- The release gate for v0.2 ("same workflow across providers without core changes") is testable.

## Security implications

Model output is untrusted. The runtime validates the response shape before acting on it
(no tool_use without calls, assistant role only, non-empty final text).
