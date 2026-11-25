# ADR-0007: GitHub Issues and Projects as the source of truth

- **Date:** 2026-11-24
- **Status:** Accepted

## Context

Work will be done by the founder and several AI agents across sessions. Status must live somewhere
all of them can read and update, and that outlives any conversation.

## Decision

- GitHub Issues hold every substantial assignment (objective, scope, acceptance criteria,
  dependencies, tests, definition of done, estimate, priority).
- A GitHub Project, **"VANTHOR — Mission Control"**, holds status, priority, subsystem, sprint,
  complexity, estimate, agent owner, dependencies and target date, with views for the board,
  current sprint, roadmap, bugs, architecture, agent operations and security.
- Milestones map to roadmap versions (`v0.1 Genesis`, …). Labels follow
  `docs/project-management/mission-control.md`.
- The repository's docs (devlogs, ADRs, ROADMAP) are the narrative record. Issues and the board are
  the status record.
- We don't build a custom PM tool now. Mission Control UI (v0.8) will sync *from* GitHub.

## Consequences

- Agents need GitHub access. Board configuration needs `gh` with the `project` scope, or manual
  setup (exact steps documented).
- The issue backlog is generated from `docs/project-management/sprint-001-issues.json`, so it's
  reproducible.
