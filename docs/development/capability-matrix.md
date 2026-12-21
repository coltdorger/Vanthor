# Capability matrix — what VANTHOR does today

**Current as of 2026-12-21 · branch `claude/project-thread-m0n6fc` (Phase 1 repairs; the small review findings are the newest)**

This is the one place that says what is shipped. The
[Phase 0 baseline](phase-0-baseline.md#2-capability-inventory) is the same
question answered for `ae10478` and stays as it was written. The
[roadmap](../../ROADMAP.md) says what is planned. If this file and the code
disagree, the code is right and this file has a defect:
`tests/unit/test_capability_matrix.py` fails when a command exists that no
row names, when a linked file is gone, or when a row loses its date or the
owner of its gap.

## How to read a row

- **State.** *Shipped*: on by default. *Shipped, off by default*: a person
  switches it on. *Restricted*: built, and deliberately kept from running
  somewhere. *Simulated*: an interface with a fake behind it. *Removed* and
  *Proposed* say what they mean.
- **Evidence** uses the baseline's words. *Observed*: a check ran against
  this code, on the date given. *Reported*: a dated trial or log in the
  repository records it, for other code. *Inspected*: read in source only.
- **Gap** is what the evidence does not cover or what is known to be wrong.
  **Owner** is the subsystem that has to close it and the planned item it
  belongs to. An item in brackets is a row of the [handoff](../specs/00-handoff.md)
  (B10) or of the numbered specs (A1 to A6 and K1 to K5 in
  [01](../specs/01-architecture-and-knowledge.md), D and R in
  [02](../specs/02-assistant-and-routing.md), C, F and W in
  [03](../specs/03-control-and-automation.md), V and H in
  [04](../specs/04-voice-home-and-reliability.md)). "Founder" means a
  decision that only the founder can take.

**The observed run.** Unless a row says otherwise, "Observed 2026-12-16"
means the full test suite on this branch on that date: Linux, Python
3.13.18, no provider key in the environment, every test against a mock
provider, a fake HTTP server or a disposable database. The counts per commit
are in the [devlog of that date](../devlogs/2026-12-16.md). GitHub's CI ran
the same suite on Linux (Python 3.12 and 3.13), a base install without the
provider SDKs, and Windows. **No row's "Observed" involves a real model, a
real account or real money.** Where that exists, it is listed as "Reported".

## The matrix

| Capability (commands) | State | Evidence | Gap | Owner |
| --- | --- | --- | --- | --- |
| **Agent run**: model, tool, policy, approval, limits (`run`, `tools`) | Shipped | Observed 2026-12-16: [agent loop](../../tests/integration/test_agent_loop.py), [CLI](../../tests/integration/test_cli.py), [security invariants](../../tests/security/test_security_invariants.py). Reported 2026-12-09: 9 of 9 calculator runs with a hosted model ([trial](../trials/2026-12-09-first-real-run.md)). Reported 2026-12-14: 4 local runs through Ollama ([baseline](phase-0-baseline.md#model-evidence)) | Whole and streamed tool behavior is not compared across every adapter with a real model | Runtime and gateway (A2) |
| **Stopping a run**: Ctrl-C, stop file, timeouts (`stop`) | Shipped | Observed 2026-12-16: [cancellation](../../tests/integration/test_cancellation.py), including a start that is 2.5 s late, and [abandoned writes](../../tests/integration/test_forge_abandoned_write.py). Observed 2026-12-21: [a call given up on is not repeated in the run](../../tests/integration/test_effect_unknown.py) | `delegate`, `remember` and `hand_off` can finish after their caller was told "timed out"; since ADR-0031 the same tool is then not run again without a person, but nothing finds out whether the first call finished. The process waits for a thread that hangs | Runtime. No planned item |
| **Providers**: mock, Ollama, Anthropic, Bedrock, OpenAI-compatible endpoints, streaming | Shipped. The default is the mock | Observed 2026-12-16: [provider contract](../../tests/contract/test_provider_contract.py), [streaming contract](../../tests/contract/test_streaming_contract.py), [credentials](../../tests/security/test_provider_credentials.py), all against fakes. Reported 2026-12-09: an OpenAI-compatible endpoint with real models ([trial](../trials/2026-12-09-first-real-run.md)). Reported 2026-12-14: Ollama on loopback ([baseline](phase-0-baseline.md#model-evidence)) | No recorded run of the Anthropic or the Bedrock adapter against the real service. Extended thinking, prompt caching and images are not built | Gateway (R1). A real key needs the founder |
| **Routing and cost accounting**: routes by purpose, chains, prices (`usage`) | Shipped | Observed 2026-12-16: [routes by purpose](../../tests/integration/test_routes_by_purpose.py), [chains](../../tests/unit/test_route_chains.py), [cost and routing](../../tests/integration/test_usage_cost_routing.py), [accounting](../../tests/unit/test_accounting.py) | When to escalate to a larger model, and the quality of the choice, are not measured. The 2026-12-09 trial found the ledger's estimate above the provider's own figure | Gateway (R2, R3) |
| **Budgets and limits** (`budget`) | Shipped | Observed 2026-12-21: [a limit is asked before a call](../../tests/integration/test_budget_before_call.py), [spending through the runtime](../../tests/integration/test_spending_runtime.py), [commands](../../tests/integration/test_cli_budget.py), [ledger](../../tests/unit/test_usage_store.py) | A call is refused on a bound that counts a token for each byte, so a run can stop with money left. A provider that reports more than the bound is caught only after the call | Runtime. No planned item |
| **Sessions**: save, resume, rewind, delete, retention (`sessions`) | Shipped, off by default | Observed 2026-12-16: [commands](../../tests/integration/test_cli_sessions.py), [runtime](../../tests/integration/test_session_runtime.py), [isolation between scopes](../../tests/security/test_session_isolation.py), [retention](../../tests/unit/test_retention.py) | Stored as plain text. No encryption at rest. A plain run trims old history and does not summarize it | Memory (A4) |
| **Knowledge**: ingestion, search, retrieval into a run, proposals a person accepts (`knowledge`) | Shipped | Observed 2026-12-16: [commands](../../tests/integration/test_cli_knowledge.py), [runtime](../../tests/integration/test_knowledge_runtime.py), [security](../../tests/security/test_knowledge_security.py), [retrieval](../../tests/unit/test_retrieval.py). The full-text index is one table per scope | Semantic quality is not measured. Text and Markdown only. The Obsidian vault is not built | Memory (K1 to K5) |
| **Assistant**: a conversation with facts, summaries and off switches (`chat`, `memory`) | Shipped | Observed 2026-12-16: [chat](../../tests/integration/test_cli_chat.py), [assistant](../../tests/integration/test_cli_assistant.py), [forgetting](../../tests/integration/test_cli_memory_forget.py), [gate](../../tests/security/test_assistant_gate.py) | A chat that is open goes on after its conversation was forgotten from another terminal. `sessions delete` leaves the assistant's memory, by decision 86 of ADR-0024. No recorded day of real use | Assistant (A2, D1 to D5) |
| **External agents on the assistant's list** (`claude_code`, `cursor`, `grok`) | Simulated | Observed 2026-12-16: [assistant](../../tests/integration/test_cli_assistant.py). A fake records the request and answers with a receipt that begins with `SIMULATED` | Nothing is behind them | Founder (decisions 91 and 92 of ADR-0024), then Forge (F2) |
| **Plugins**: manifest, loader, host process, capabilities (`plugins`) | Shipped for `run`, `chat` and `tools` at a terminal. **Restricted: no plugin code runs in a worker or with redirected input** (ADR-0030) | Observed 2026-12-16: [loader](../../tests/unit/test_plugin_loader.py), [host](../../tests/unit/test_plugin_host.py), [isolation](../../tests/security/test_process_isolation.py), [hostile plugins](../../tests/security/evaluation/test_hostile_plugins.py), which also records what is not prevented | The host is a process of the same account, not a sandbox: no file or network confinement. The restriction stays until a confinement design is approved and verified | Plugins and security (F2). Founder approves the design |
| **Policy, approvals and secrets**: allow, deny, require approval, local-only workspaces (`policy`, `secrets`) | Shipped | Observed 2026-12-16: [workspace policy](../../tests/unit/test_workspace_policy.py), [terminal approval](../../tests/unit/test_cli_approval.py), [secrets](../../tests/integration/test_cli_secrets.py), [limits and secrets](../../tests/security/test_limits_secrets_security.py) | A worker can't ask a person: an approval that waits across runs is not built. Secrets come from environment variables only | Founder (decision 5 of ADR-0024), then security (C4, W4) |
| **Audit log**: record, verify, export, retention (`audit`) | Shipped, off by default | Observed 2026-12-16: [log](../../tests/unit/test_audit_log.py), [export](../../tests/unit/test_audit_export.py), [through the runtime](../../tests/integration/test_audit_runtime.py) | The log is not anchored outside the machine that writes it | Security (C3) |
| **Events**: console, JSONL file, reported loss | Shipped | Observed 2026-12-16: [events](../../tests/integration/test_cli_events.py), [loss is reported](../../tests/integration/test_cli_event_delivery.py), [gate](../../tests/security/test_events_gate.py) | None recorded | |
| **Agents, queue and worker**: stored agents, tasks, schedules, triggers (`agents`) | Shipped | Observed 2026-12-16: [commands](../../tests/integration/test_cli_agents.py), [scheduling](../../tests/integration/test_cli_scheduling.py), [store](../../tests/unit/test_agent_store.py), [security](../../tests/security/test_agent_security.py). Observed 2026-12-21: tool calls with an unknown outcome, [in the queue](../../tests/unit/test_task_effects.py) and [through the worker](../../tests/integration/test_cli_effects.py). Reported 2026-12-14: restore and restart drills on disposable data ([baseline](phase-0-baseline.md#migration-and-restore-drills)) | A task whose run left a tool call without an answer waits for a person (ADR-0031): VANTHOR cannot find out whether the change happened, and no tool has an idempotency key. `delegate` could look in the queue for its own call and does not. No verified always-on installation | Agents (W3). Founder (decision 3 of ADR-0024) |
| **Delegation, verification, shared context, parallel children** | Shipped | Observed 2026-12-16: [delegation](../../tests/integration/test_cli_delegation.py), [gate](../../tests/security/test_delegation_gate.py), [verification](../../tests/integration/test_cli_verification.py), [shared context](../../tests/integration/test_cli_shared_context.py), [parallel](../../tests/integration/test_cli_parallel.py) | Never run with a real model | Agents (W5) |
| **Forge**: assignments, file tools, change set and recovery, stages, push to the sandbox repository, CI results, fix rounds (`forge`) | Shipped, runs off by default (`VANTHOR_FORGE_RUNS`) | Observed 2026-12-16: [paths](../../tests/security/test_forge_paths.py), [run gate](../../tests/security/test_forge_run_gate.py), [push gate](../../tests/security/test_forge_push_gate.py), [recovery](../../tests/integration/test_forge_recovery.py), [push](../../tests/integration/test_cli_forge_push.py), [CI](../../tests/integration/test_cli_forge_ci.py) | Nothing has spoken to the real GitHub: the tests use a fake. No assignment has run with a real model: the founder's answer to decision 6 of ADR-0022 is "not yet" (recorded in ADR-0024) | Forge (F1 to F3) |
| **Claude Code as Forge's coder** | Removed 2026-12-15 | Observed 2026-12-16: [refused](../../tests/integration/test_cli_forge_claude_code_refused.py). The provider word is read, shown and refused, and since 2026-12-21 no command stores it. No launcher is in `src/` | Returns only with an approved and verified confinement design | Founder, then Forge (F2) |
| **Operator view** (`status`, `inbox`, `report`) | Shipped, read-only | Observed 2026-12-16: [status](../../tests/unit/test_status.py), [commands](../../tests/integration/test_cli_operate.py), [gates](../../tests/security/test_status_gate.py) | The inbox shows what waits. It does not hold an approval open | Operations (C1 to C4) |
| **Workspaces as tenants**: members, roles, four-eyes (`members`) | Shipped | Observed 2026-12-16: [tenants](../../tests/integration/test_cli_tenants.py), [members](../../tests/unit/test_members.py), [roles](../../tests/security/test_roles_gate.py) | A role is a recorded rule for honest use, not a security boundary. VANTHOR has no authentication: a member is the operating-system account that ran the command, and whoever can write the database file is not stopped | Security (V3, W5) |
| **Platforms** | Linux and Windows | Observed 2026-12-16: GitHub CI at `1c32e32`, Linux 3.12 and 3.13, base install, Windows, all passed. `mypy` passes for both platforms | macOS has never been run. The Windows job takes 45 to 53 minutes | CI |
| **Voice and home** | Proposed (ADR-0025) | None: nothing of it is in `src/` | Everything | Founder, then V1 to V4 and H1 to H4 |

## Known defects that are not in a row

Found by the review of 2026-12-15 at `e74b477`, rated P3, and outside what
the founder first approved for Phase 1. On 2026-12-21 the founder approved
repairing them before Phase 2, one at a time. A row leaves this table with
the commit that repairs it. S7 was measured on 2026-12-21 and its row says
what is left. The row below it has not been checked again since the review.
It named a third item until 2026-12-21, and named it wrongly: the finding
was a credential *inside* a requirement's text (review S3), not a
credential an assignment needs. That one is repaired, and so is the one about
the provider word `claude_code` at `agents create`.

| Finding | What | Owner |
| --- | --- | --- |
| S7, what is left of it | `audit export` reads, renders and writes the log under the database's write lock: about 1.1 s per 100,000 records (measured 2026-12-21), so another writer is refused near 450,000. The Forge write under the same lock was measured (5 ms) and is kept: ADR-0029, amendment of 2026-12-21 | Operations. Measure again at 100,000 records or with a second worker |
| Smaller | A tool that is missing for a reason other than an unloaded plugin does not fail the task as `tool_unavailable` | Forge and agents. Approved, next |

## What changed since the baseline

The baseline's inventory at `ae10478` listed what was still to establish.
Phase 1 closed these parts of it:

| Baseline said | Now |
| --- | --- |
| Concurrent forgetting is open | Closed by B09: forgetting is one write, bound to the revision that was shown |
| Forge recovery behavior to establish | Closed by B05 and the review fix R2: an interrupted write is recovered or abandoned by a recorded command |
| Same-account plugin processes depend on trusted code | Unchanged in substance. B06 keeps plugins out of the worker until there is confinement |
| Cross-run deduplication is open | Narrowed by B10 part B (ADR-0031): a call whose outcome is not known is not repeated without a person, in the run or by the queue. Recognising a repeat in the system that is changed (an idempotency key per tool) is still open |
| The optional external coder is experimental | Removed (R7) |
| Local Windows type checking fails | Closed by B07. CI checks it on both platforms |

Its [documentation reconciliation](phase-0-baseline.md#documentation-reconciliation)
named five places where the documents disagreed with the code. Their state:

| Document | Was | Now |
| --- | --- | --- |
| FOUNDATION, ADR-0010, AGENTS and ADR-0026 on an external coder | A second process exception | Fixed with R7: ADR-0026 is superseded and AGENTS has one process exception |
| The roadmap understated what is on main | The old roadmap | Replaced on 2026-12-15. It states targets ("a row describes a target, not release status") and points here for what is shipped |
| ARCHITECTURE, "Deliberately not built yet" | Listed Bedrock, summaries and audit export as missing | Fixed with this file: section 13 |
| SECURITY and ADR-0017 on shared search statistics | Said another scope's documents can change the order of results | Fixed with this file: the index has been one table per scope since 2026-11-25 |
| FOUNDATION and ADR-0025 on spoken approvals | A proposal | Still a proposal. The row "Voice and home" above |
