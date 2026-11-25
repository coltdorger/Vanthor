# Changelog

All notable changes to VANTHOR are documented here. The format follows
[Keep a Changelog](https://keepachangelog.com/en/1.1.0/), and the project uses
[Semantic Versioning](https://semver.org/).

## [Unreleased]

### Added

- ADR-0011: what every provider adapter must do (message mapping, retryable versus non-retryable
  errors, malformed responses, tool-call ID generation, timeouts, no leaked exceptions).
- A provider contract test suite in `tests/contract/` that every provider must pass, including
  the same model → tool → model workflow through the unmodified runtime for each provider. New
  adapters plug in with a small driver.
- `gateway/ollama.py`: an Ollama adapter (`/api/chat`, non-streaming, tool calling) built on the
  standard library only. It refuses redirects, ignores proxy environment variables, accepts only
  `http`/`https` base URLs and caps the response size.
- `gateway/factory.py`: `build_provider()` selects a provider from configuration.
- Settings: `VANTHOR_PROVIDER` now accepts `ollama`, plus `VANTHOR_OLLAMA_BASE_URL` and
  `VANTHOR_PROVIDER_TIMEOUT_SECONDS`.
- CLI: `vanthor run --provider {mock,ollama} --model NAME`.

### Changed

- `VANTHOR_MODEL` has no built-in default any more. The mock provider still defaults to
  `mock-arithmetic-1`, and a real provider reports a clear error when no model is chosen.

### Fixed

- An `InvalidModelResponse` raised by a provider adapter now ends the run as `failed` with the
  code `invalid_model_response` instead of the generic `provider_error`. The provider contract
  test requires that code for every provider.

## [0.1.0] - 2026-11-25

The Sprint 001 "Genesis" foundation: a model → tool → model cycle running end to end on a
deterministic mock provider, with default-deny tool permissions and structured events.

### Fixed

- `vanthor run --quiet` no longer prints a leading blank line, so its output can be compared
  exactly (the CI smoke test relies on this).
- The runtime now enforces `requires_approval` itself, so a custom policy that returns ALLOW can't
  skip the human. Only an explicit `True` from an approver approves.
- A crashing policy denies and a crashing approver declines (fail closed), instead of escaping
  `run()`.
- An unexpected exception from a provider adapter fails the run (`provider_error`) instead of
  escaping `run()` and leaving the execution non-terminal.
- An answer cut off by the output token limit (`StopReason.MAX_TOKENS`) ends as `failed`
  (`output_truncated`) instead of being reported as `completed`.
- A tool that returns a value JSON can't encode becomes a `tool_crashed` error result instead of
  an exception that escapes the runtime.
- `tests/security/` now also forbids `os.system`/`popen`/`exec*`/`spawn*` and attribute-style
  `eval`/`exec`, which AGENTS.md already prohibited but nothing enforced.

### Added

- Project charter (`FOUNDATION.md`), README, architecture docs, roadmap, security policy,
  contribution guide, shared agent instructions (`AGENTS.md`, `CLAUDE.md`, Cursor rules).
- ADRs 0001–0010 covering the foundational decisions.
- Python package (`src/vanthor`) managed with uv, Ruff, strict mypy and pytest.
- `core`: immutable, provider-independent `Message`, `ToolCall`, `ToolResult` and `Usage` types,
  plus an error hierarchy with stable codes.
- `gateway`: the `ModelProvider` protocol, `ModelRequest`/`ModelResponse`, and the deterministic
  `ArithmeticMockProvider` and `ScriptedMockProvider`.
- `tools`: `Tool` definitions with Pydantic argument schemas, a `ToolRegistry` with validation,
  timed execution and result normalization, and a safe structured `calculator` tool.
- `security`: the default-deny `AllowlistPolicy`, approval gate with a declining default approver.
- `runtime`: `AgentRuntime` with an explicit state machine, bounded async loop, iteration,
  tool-call, token and wall-clock limits, bounded provider retries, duplicate tool-call protection
  and cooperative cancellation.
- `observability`: ordered structured events with console, JSONL and in-memory sinks.
- `config`: validated `VANTHOR_*` environment settings.
- `cli`: `vanthor run` (with `--deny-tool`, `--scenario`, `--json`, `--events-file`) and
  `vanthor tools`.
- Unit, integration and security test suites; GitHub Actions CI on Python 3.12 and 3.13.

[Unreleased]: https://github.com/coltdorger/Vanthor/compare/v0.1.0...HEAD
[0.1.0]: https://github.com/coltdorger/Vanthor/releases/tag/v0.1.0
