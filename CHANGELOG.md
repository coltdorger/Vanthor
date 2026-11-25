# Changelog

All notable changes to VANTHOR are documented here. The format follows
[Keep a Changelog](https://keepachangelog.com/en/1.1.0/), and the project uses
[Semantic Versioning](https://semver.org/).

## [Unreleased]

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
