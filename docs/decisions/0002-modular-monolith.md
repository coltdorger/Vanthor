# ADR-0002: Start as a modular monolith

- **Date:** 2026-11-24
- **Status:** Accepted

## Context

The architecture names a dozen logical subsystems (Core, Gateway, Memory, Agents, Forge, Nexus,
Command, Presence, Voice, Terminal, Sentinel, Enterprise). There's one developer, one laptop and
no server yet. Distributed systems add network failure modes, deployment complexity, and
observability and consistency problems that buy nothing at this scale.

## Decision

One Python package and one process, with strict module boundaries:

- Each subsystem is a sub-package with an explicit public interface (`__init__` exports).
- Imports flow one way: `cli → runtime → {context, gateway, tools, security, observability} → core`.
- Modules talk through typed interfaces (Protocols and Pydantic models), never through each other's
  internals.
- Sub-packages are created only when their first real code lands, so there are no empty scaffolds.

## Alternatives considered

| Option | Why not |
|---|---|
| Microservices from day one | Operational cost far exceeds benefit, and there's nothing to scale yet |
| A single flat module | Boundaries would erode, and later extraction would be painful |
| Several separately versioned packages | Release overhead with no consumers outside this repo |

## Consequences

- Fast local development and simple deployment (one container, eventually).
- Extracting a service later (for example the gateway or a voice service) means replacing an
  in-process interface with a network client, and callers don't change.
- We need discipline (review, and later an import-linter check) to keep the dependency graph clean.
