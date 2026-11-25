# ADR-0010: Development tools are not runtime dependencies

- **Date:** 2026-11-24
- **Status:** Accepted

## Context

VANTHOR is built with Claude Code, Codex and Cursor. It would be easy to let the product lean on
them, for example by shelling out to a coding agent or using an agent SDK as the loop.

## Decision

- Nothing under `src/` may import, invoke or require Claude Code, Codex, Cursor or their SDKs.
- Their shared instructions live in `AGENTS.md` (primary), `CLAUDE.md` and `.cursor/rules/`, and
  those files only affect development, not runtime behavior.
- VANTHOR may later integrate external coding agents as **optional tools** (v0.7 Forge), behind
  the same registry and permission policy as any other tool.

## Consequences

- VANTHOR runs on a clean machine with Python and its declared dependencies only.
- Any future coding-agent integration is opt-in, permissioned and replaceable.
