# VANTHOR roadmap

**Revised 2026-12-15 · Next work is foundation repair.** Start with
[the implementation handoff](docs/specs/00-handoff.md). It distinguishes the
GitHub baseline from the six repairs under review and gives the next test to run.

**For Claude / Fable** · [Copy the review prompt](docs/specs/FABLE.md).

The first useful outcome is a local assistant that can pick up a project
after a long absence, explain earlier decisions with sources, and turn
today's work into a brief for tomorrow. A single developer should be able
to ship and evaluate each step independently.

## Delivery order

Each row has one release test. Follow the linked specs for smaller work items,
negative cases and scope limits. A row describes a target, not release status.

| Order | Deliverable | Evidence required to advance |
| --- | --- | --- |
| [Phase 0](docs/development/phase-0-baseline.md) | Verified baseline, complete at `ae10478` | Reproducible inventory and open defects preserved |
| [Phase 1](docs/specs/00-handoff.md) | Repair B01–B12 | Demonstrate the fixes on the intended branch and clear unresolved regression failures |
| [Phase 2](docs/specs/01-architecture-and-knowledge.md) | Separate application logic from CLI and storage | Run a chat turn through the CLI and a headless test adapter with the same policy, effects and audit |
| [Phase 3](docs/specs/01-architecture-and-knowledge.md) | Obsidian-compatible knowledge and decision memory | Rebuild the index from a disposable vault, preserve edits and cite the right source |
| [v0.8](docs/specs/02-assistant-and-routing.md) | Everyday assistant | Resume a project offline, generate a briefing and approve a daily note |
| [v0.9](docs/specs/02-assistant-and-routing.md) | Model selection and escalation | Replay the benchmark, explain each route and prove zero prohibited remote calls |
| [v0.10](docs/specs/03-control-and-automation.md) | Local control center | Inspect a task and its evidence without opening a network listener |
| [v0.11](docs/specs/03-control-and-automation.md) | Supervised Forge | Complete the outstanding v0.7 engineering trial with independent review, verified confinement and a tested draft PR |
| [v0.12](docs/specs/03-control-and-automation.md) | Workflows and selected integrations | Preview and run one bounded automation, recover from interruption without duplicating effects |
| [v0.13](docs/specs/04-voice-home-and-reliability.md) | Voice and mobile | Resume one private conversation on a paired device and revoke access |
| [v0.14](docs/specs/04-voice-home-and-reliability.md) | Home Assistant | Demonstrate one authorized, reversible device action and a denied request |
| [v1.0](docs/specs/04-voice-home-and-reliability.md) | Operational reliability | Restore a clean installation, replay the evaluation suite and complete independent review |

## How this changes the previous plan

- Preserve the Python modular monolith, model-neutral runtime, local CLI,
  explicit permissions and audit trail. Keep the ability to work offline.
- The [original schedule](ROADMAP-history.md) and [foundation milestones](FOUNDATION.md#12-development-roadmap)
  describe the earlier scope. Use this sequence for planning. The version
  labels do not imply tags or completion of the original release gates.
- The [Phase 0 inventory](docs/development/phase-0-baseline.md#2-capability-inventory)
  records working parts of v0.1–v0.6, Forge and several later slices. Reuse
  them. The real engineering round trip remains open. Avoid rebuilding chat,
  budgets, scoped retrieval, routing, audit, task queues or operator reports.
  What is shipped after the Phase 1 repairs, with dated evidence and the owner
  of each gap, is in the [capability matrix](docs/development/capability-matrix.md).
- [ADR-0024](docs/decisions/0024-v08-plan-enterprise-and-mission-control.md)
  spans several releases here. Move the interface to v0.10 and use a synthetic
  second workspace for the original enterprise exercise in v0.12. Defer
  service deployment, organization administration and public hosting.
- [ADR-0025](docs/decisions/0025-v09-plan-home-assistant.md) remains design
  input for v0.13–v0.14. Authenticate devices and scope household data first.
  Since 2026-12-31 **VANTHOR** names the whole system and **Winston** the assistant
  a person talks to. Section 14 has his models, memory and wake words.
- Existing security decisions still apply. A roadmap entry grants no authority
  to use live data, pay for inference, launch an unconfined coder or contact
  another service.

## Planning rules

Work on one numbered item at a time. Review the diff and evidence before
starting the next. Sizes in the specs are relative. **S** fits one focused
change, **M** crosses a boundary, **L** needs smaller reviewed changes. Split
an L before implementation. Optional backlog items never silently become
release requirements. Record new decisions using [AGENTS.md](AGENTS.md).
