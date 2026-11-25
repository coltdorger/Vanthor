# VANTHOR — Mission Control (GitHub Project specification)

GitHub Issues and Projects are the project's source of truth (ADR-0007). This document specifies
the board and explains how to create it, both automatically and by hand.

## Automated setup

Prerequisite: `gh auth login -h github.com -p https -w -s project` (the `project` scope is required).

```bash
uv run python scripts/bootstrap_github.py --dry-run            # preview every call
uv run python scripts/bootstrap_github.py --commit <sha>       # labels, milestone, issues, project, fields
```

The script is idempotent for labels, the milestone and issues (matched on the `VAN-NNN` prefix),
and it closes the already-delivered issues with a comment naming the commit. GitHub's API **can't
create project views**, so do those by hand (below).

## Board definition

**Status** (single select): Backlog → Ready → In Progress → Testing → Review → Blocked → Done

**Custom fields**

| Field | Type | Values |
|---|---|---|
| Priority | Single select | P0 (critical path), P1 (needed this milestone), P2 (should), P3 (nice to have) |
| Subsystem | Single select | core, gateway, tools, security, context, runtime, observability, config, cli, api, testing, docs, architecture, infrastructure, project-management |
| Sprint | Single select | Sprint 001 — Genesis, Sprint 002, … |
| Complexity | Single select | Low, Medium, High |
| Estimate | Single select | XS (<1h), S (1–2h), M (2–4h), L (4–8h), XL (>8h) |
| Agent owner | Single select | claude, codex, cursor, human |
| Dependencies | Text | e.g. `VAN-009, VAN-011` |
| Target date | Date | |
| Milestone, Assignees, Labels | Built in | Milestone = roadmap version (`v0.1 Genesis`) |

**Views** (create via *New view* in the project UI)

| # | Name | Layout | Filter / grouping |
|---|---|---|---|
| 1 | Mission Control | Board | Group by Status |
| 2 | Current Sprint | Board | `sprint:"Sprint 001 — Genesis"`, group by Status |
| 3 | Roadmap | Roadmap | Date field: Target date; group by Milestone |
| 4 | Bug Tracker | Table | `label:"type: bug"`, sort by Priority |
| 5 | Architecture | Table | `label:"type: architecture","type: infrastructure"` |
| 6 | Agent Operations | Board | Group by Agent owner, `-status:Done` |
| 7 | Security | Table | `label:"type: security" subsystem:security` |

## Labels

| Family | Labels |
|---|---|
| Type | `type: feature`, `type: bug`, `type: docs`, `type: test`, `type: security`, `type: infrastructure`, `type: architecture`, `type: tech-debt` |
| Status | `status: blocked`, `status: triage` |
| Priority | `priority: P0` … `priority: P3` |
| Subsystem | `subsystem: <name>` for each subsystem (including future ones: memory, agents, forge, …) |
| Sprint | `sprint: 001` |
| Agent | `agent: claude`, `agent: codex`, `agent: cursor`, `agent: human` |

## Manual setup (if the script can't run)

1. GitHub → your profile → **Projects** → **New project** → *Board* → name it
   `VANTHOR — Mission Control`.
2. Project ⋯ → **Settings** → **Status** field → rename and add options to match the Status list above.
3. Settings → **+ New field** for each custom field in the table above.
4. Project ⋯ → **Settings** → **Manage access** → link repository `coltdorger/vanthor`.
5. Create the seven views listed above.
6. Repository → Issues → **Milestones** → *New milestone* `v0.1 Genesis`, due 2026-12-06.
7. Create the issues from `sprint-001-issues.json` (the script automates this), then add them all
   to the project (Project → *Add item* → `#` → select).

## Working agreement

- Every substantial piece of work has an issue before work starts. Move it **Ready → In Progress**
  when you start and set **Agent owner**.
- A PR links its issue (`Closes #N`). The issue moves to **Review** when the PR opens, and to
  **Done** only when the acceptance criteria are verified and the PR is merged.
- **Blocked** always has a comment saying what it's blocked on.
- At sprint end, unfinished items move to the next sprint with a note in the devlog.
