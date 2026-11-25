# ADR-0001: Build an independently engineered agent harness

- **Date:** 2026-11-24
- **Status:** Accepted
- **Deciders:** founder; Claude (architect)

## Context

VANTHOR's purpose (FOUNDATION §3.1) is to *be* the intelligence infrastructure: the runtime,
loop, tools, permissions, context and orchestration. Off-the-shelf frameworks (LangChain, CrewAI,
AutoGen, LlamaIndex agents, the Claude Agent SDK, OpenClaw) already provide versions of these.
Building on one would be faster on day one, but it would hand the most important design decisions
to someone else, hide the mechanics the founder wants to learn, and couple VANTHOR to another
project's abstractions, release cadence and security posture.

## Decision

Implement the agent runtime, loop, model abstraction, tool registry, permission engine, context
assembly and observability ourselves. Use mature commodity libraries for everything that is *not*
the harness: Pydantic for validation, the standard library's asyncio, and later provider SDKs
(inside adapters only), FastAPI, SQLAlchemy and PostgreSQL.

## Alternatives considered

| Option | Why not |
|---|---|
| Build on LangChain / LangGraph | Large abstraction surface, frequent breaking changes, and it hides the loop we want to own |
| Build on CrewAI / AutoGen | Multi-agent-first. We need a reliable single-agent core first, on our own terms |
| Build on the Claude Agent SDK / Claude Code | Couples the runtime to one provider and to a development tool (ADR-0010) |
| Wrap OpenClaw | Its architecture is a reference to study, not a foundation to inherit |

## Consequences

- More code to write and maintain, and early velocity is lower.
- Full control over semantics (states, limits, permissions, events) and a codebase the founder
  understands line by line.
- We must study existing systems deliberately, to avoid repeating solved mistakes.
- Rule: no agent-framework packages in runtime dependencies (enforced by review, AGENTS.md §2).

## Security implications

We own the whole trust boundary between the model and tools, so there is no hidden framework
behavior that could bypass permissions. That also means there's no framework doing security work
for us, which is why the Sentinel slice (ADR-0008) ships in v0.1, not later.
