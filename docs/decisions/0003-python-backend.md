# ADR-0003: Python 3.12+, uv, Pydantic v2, async core

- **Date:** 2026-11-24
- **Status:** Accepted

## Context

The backend language must have first-class AI provider SDKs, strong typing options and good async
support, and it must be productive for one developer. The founder's laptop has Python 3.13. CI
runs on Linux.

## Decision

- **Python ≥ 3.12**, tested on 3.12 and 3.13. 3.12 brings `asyncio.timeout`, PEP 695 generics and
  faster startup. Supporting both catches version drift.
- **uv** for environments, dependency resolution, locking (`uv.lock`) and running tools. One fast
  tool replaces pip + venv + pip-tools, and the lockfile makes installs reproducible.
- **Pydantic v2** as the *only* runtime dependency in v0.1, for boundary validation and JSON Schema
  generation (tool argument schemas come for free).
- **Async core** (`asyncio`). Timeouts and cancellation are real, and streaming providers and FastAPI
  fit naturally.
- **Quality:** Ruff (format + lint, including bandit-style `S` rules), mypy `--strict`, pytest.
- **Build backend:** hatchling. `src/` layout, so tests run against the installed package.

## Alternatives considered

| Option | Why not |
|---|---|
| TypeScript / Node | Viable, but the Python AI and data ecosystem is deeper, and Node isn't installed yet |
| Go / Rust | Excellent runtimes, but slower iteration and thinner AI SDK support for a learning project |
| Poetry / pip-tools | Slower and more moving parts than uv |
| dataclasses only | Would mean hand-writing validation and JSON Schema |
| Sync core with threads | Timeouts and cancellation are unreliable, and it's a poor fit for streaming |

## Consequences

- Async everywhere in the runtime. Sync tool handlers run via `asyncio.to_thread`. A timed-out
  sync handler can't be killed (a documented limitation), so long-running tools must be async.
- Contributors need uv installed. On Windows: `winget install astral-sh.uv` or the official installer.
