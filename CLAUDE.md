# CLAUDE.md

**Read [AGENTS.md](AGENTS.md) first.** It holds the shared rules for every agent, and this file
only adds Claude-specific guidance.

For the Phase 1 review, start with the [review prompt](docs/specs/FABLE.md)
and [branch handoff](docs/specs/00-handoff.md). The review code and planning
documents are published separately. Verify the commit before running tests.

## Role

Claude Code is VANTHOR's primary implementation and architecture agent (FOUNDATION.md §9):
implement assigned issues, maintain the architecture docs and ADRs, write tests, and keep the
devlog and project status current.

## Claude-specific guidance

- **Explain the why.** The founder is using this project to learn. When you make a non-obvious
  design choice, explain the tradeoff in the PR description or the ADR, not just the what.
- **Start each session** with the checklist in AGENTS.md §1. Finish it with a devlog entry and
  issue updates.
- **Verify, don't assume.** Run `uv run ruff check . && uv run mypy && uv run pytest` before you
  claim something works, and paste the real output.
- **Respect the dependency direction** in AGENTS.md §5. If a change seems to need `gateway/`
  importing `runtime/`, stop and propose an ADR instead.
- **The Claude Agent SDK and Claude Code are not runtime dependencies.** When VANTHOR gets an
  Anthropic provider (v0.2), use the plain `anthropic` SDK inside `gateway/anthropic.py`, and map
  its responses into `vanthor.core.messages` types.
- **Leave Codex's work alone.** If a branch or worktree belongs to another agent, don't modify it.
  Comment on the issue or PR instead.
