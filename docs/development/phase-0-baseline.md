# Phase 0 — VANTHOR project baseline

**In progress · 2026-12-14 · [main at ae10478](https://github.com/coltdorger/Vanthor/tree/ae1047858acbe8d7feb1b75804ff63caf2881fb5)**

Phase 0 records what works today, what fails and what remains unknown before
the first repair or refactor. Use this commit as the comparison point for
Phase 1. Preserve the original results when adding later measurements.

**Scope.** Inspect source, run checks against disposable data and record
evidence. Leave production data, the personal vault, code, tests, dependencies,
schema and configuration unchanged. Keep signed-in services and paid trials
outside the offline checks.

## 1. Evidence and scope

- **Observed** means a check ran against the pinned commit.
- **Inspected** means the implementation was traced in source.
- **Reported** means an existing trial or devlog records the result.
- **Open** means evidence is missing or incomplete. Record a reason for any skip.

For each new result record the date, commit, OS, Python version, command or
scenario, expected and actual outcome, elapsed time, and a link to sanitized
evidence. Keep credentials, raw conversations and personal paths out of reports.
Track failures separately from untested behavior.

## 2. Capability inventory

The [roadmap](../../ROADMAP.md#L356-L368) understates the implementation on
main. Several v0.8 features are already present under
[Unreleased](../../CHANGELOG.md#L7-L12). Package version 0.1.0 in
[pyproject.toml](../../pyproject.toml#L1-L5) is a separate fact.

| Area | Evidence at the baseline | Still to establish |
| --- | --- | --- |
| Runtime, tools and policy | Observed a mock calculator run and focused loop, audit and cancellation tests. [Execution loop](../../src/vanthor/runtime/agent.py#L454-L509) | Compare whole and streamed tool behavior across every adapter. |
| Providers and routing | Inspected [retry-based routing](../../src/vanthor/gateway/routing.py#L167-L205). The [OpenRouter trial](../trials/2026-12-09-first-real-run.md#L79-L89) reports 9/9 runs. | Measure real local model quality and latency. Record whether escalation is explicit, automatic or unavailable. |
| Conversations and knowledge | Inspected [chat](../../src/vanthor/cli/chat.py#L1159-L1215) and [scoped search](../../src/vanthor/memory/sqlite_knowledge.py#L172-L205). SQLite holds sessions and knowledge. | Inventory retention, deletion, retrieval quality and export behavior. Obsidian integration is proposed. |
| Plugins and permissions | Inspected [workspace checks](../../src/vanthor/security/workspace.py#L237-L267) and the [same-account host](../../src/vanthor/plugins/host_process.py#L43-L49). | Record which guarantees are enforced by policy and which rely on trusted code or OS isolation. |
| Agents, queues and delegation | Inspected [worker execution](../../src/vanthor/cli/worker.py#L1598-L1706). [ADR-0024](../decisions/0024-v08-plan-enterprise-and-mission-control.md#L208-L223) records gaps in live validation. | Exercise process death, lease expiry, retries and duplicate effects. Separate mock delegation from live evidence. |
| Forge and GitHub | Inspected [stage execution](../../src/vanthor/cli/forge_run.py#L896-L1029). The [bridge devlog](../devlogs/2026-12-11.md#L204-L220) reports no signed-in run. | Establish recovery behavior and identify evidence for a real assignment, draft PR and CI round trip. |
| Operations and workspaces | Inspected [status](../../src/vanthor/cli/status.py#L90-L97), [roles](../../src/vanthor/cli/members.py#L1-L30) and [worker approvals](../../src/vanthor/cli/worker.py#L275-L299). | Separate operator visibility from restart-safe approvals. Verify backup, restore and worker health. |
| Home assistant | [ADR-0025](../decisions/0025-v09-plan-home-assistant.md#L1-L10) is a proposal. | Keep prototype results separate from integrated VANTHOR capabilities. No household rollout in Phase 0. |

## 3. Architecture, CLI and data

**Observed import map.** A static scan of absolute Python `from vanthor.…`
imports found the following direct dependencies. It excludes same-package
imports, other import forms and dynamic loading.

| Package | Imports from other VANTHOR packages |
| --- | --- |
| cli | agents, config, context, core, forge, gateway, memory, observability, plugins, runtime, security, tools |
| config | context, core, gateway, memory, runtime |
| runtime | context, core, gateway, memory, observability, security, tools |
| agents, forge | core, memory, tools |
| context | core, gateway, memory |
| plugins | core, tools |
| security | tools |
| tools | core, gateway |
| gateway, memory | core |
| core, observability | None observed |

**Observed CLI surface.** The [parser](../../src/vanthor/cli/main.py) exposes
19 top-level commands. Preserve this list for compatibility checks.

```text
agents audit budget chat forge inbox knowledge members memory plugins
policy report run secrets sessions status stop tools usage
```

**Observed storage.** Opening a new [SQLite session store](../../src/vanthor/memory/sqlite.py#L1606-L1622)
in a disposable directory produced schema version 24 with 39 tables.
`PRAGMA integrity_check` returned `ok`. This covers a fresh database only.

- [ ] Compare actual imports with [ARCHITECTURE.md](../../ARCHITECTURE.md#L43-L65) and document exceptions.
- [ ] Inventory runtime and optional dependencies, configuration defaults, feature flags and process boundaries.
- [ ] Capture CLI subcommands, flags, exit codes, JSON output and side effects for representative success and failure paths.
- [ ] Map each table and file to its owner, scope, writer, retention and recovery method. Identify authoritative and rebuildable data.
- [ ] Exercise supported upgrade paths on synthetic older databases. Compare records and scope boundaries before and after migration.
- [ ] Restore a disposable backup into an empty directory and verify sessions, knowledge, permissions, tasks, audit and usage.

## 4. Quality and performance measurements

Windows, Python 3.13.15, locked dependencies with all extras. The test and
type-check counts below come from the earlier independent review of this same
commit. Formatting, lint, the calculator and fresh schema were checked again
while preparing this document.

| Check | Observed result |
| --- | --- |
| Ruff format and lint | 355 files already formatted. All checks passed. |
| Mock calculator | `VANTHOR: The result is 425.` |
| Strict mypy | 12 errors in 3 files across 135 checked files. POSIX symbols in plugin and coder processes. |
| Unit and provider contracts | 3,644 passed, 34 skipped in 633.11 s. Combined coverage 67% for this subset. |
| Ten integration modules | 311 passed, 4 skipped in 119.04 s. Windows signal exclusions. |
| Six security modules | 306 passed, 106 skipped in 153.84 s. Includes descriptor-relative filesystem exclusions. |
| Selected suites combined | **4,261 passed, 144 skipped.** Full repository coverage remains open. |

The [Linux devlog](../devlogs/2026-12-11.md#L510-L534) reports 6,023 passed
and one skip before the final commits. Keep that historical result separate
from checks on this exact SHA. The [CI workflow](../../.github/workflows/ci.yml)
defines Linux 3.12/3.13 and Windows 3.13 jobs.

**Observed session read cost.** Median of five SQLite reads with alternating
500-character synthetic messages was 1.1 ms at 100 messages, 6.0 ms at 1,000
and 58.9 ms at 10,000. This measures [full session loading](../../src/vanthor/memory/sqlite.py#L1679-L1691)
only. It excludes inference and retrieval.

### Reproduction and remaining checks

Use a clean, credential-free environment with disposable data paths. Run
each check independently and retain failures. These commands describe the
full verification pass. The selected suites above are a smaller sample.

The earlier review ran all of `tests/unit` and `tests/contract`. The other
two selections used the following module names under each test directory
with the standard `test_` prefix and `.py` suffix.

- **Integration** — agent_loop, audit_runtime, cancellation, cli_chat,
  cli_chat_review, knowledge_runtime, review_hardening, session_runtime,
  spending_runtime and streaming_runtime.
- **Security** — forge_run_gate, forge_paths, session_isolation, assistant_gate,
  provider_credentials and roles_gate.

```sh
git rev-parse HEAD
git status --short
uv sync --locked --all-extras
uv run python --version
uv run python -m ruff format --check .
uv run python -m ruff check .
uv run python -m mypy
uv run python -m pytest --cov --cov-report=term-missing --cov-fail-under=85
uv run python -m vanthor run "Calculate 25 multiplied by 17" --provider mock --quiet
```

- [ ] Record full Windows and Linux results at the pinned commit, including skipped cases and coverage by critical module.
- [ ] Verify the base installation without optional provider SDKs using the separate CI job.
- [ ] Measure startup, retrieval, queue recovery, memory use and database growth on a documented synthetic workload.
- [ ] Record real-model evidence by model version, configuration, workload, accuracy, latency and cost. Mark unavailable trials explicitly.

## 5. Starting defect register

The first four rows were reproduced during the independent review. The last
two describe design risks found by inspection. Keep them distinct in Phase 1.

| ID | Evidence | Expected behavior to verify after repair |
| --- | --- | --- |
| B01 | [Ollama](../../src/vanthor/gateway/ollama.py#L636-L646) treated a truncated calculator call as executable in both response modes. | A truncated response dispatches no tool. |
| B02 | [Forge approval](../../src/vanthor/memory/sqlite_forge.py#L3488-L3495) accepted a 16-call coder. The [worker](../../src/vanthor/cli/worker.py#L984-L990) later claimed the queued stage with a revised limit of 99. | Widened authority requires renewed approval. |
| B03 | [Chat](../../src/vanthor/cli/chat.py#L996-L1007) still advertised the calculator under `--no-tools --no-memory`. | Off switches have explicit, tested outbound request semantics. |
| B04 | A synthetic token deliberately included in a saved prompt survived in the [session title and content](../../src/vanthor/memory/sqlite.py#L1737-L1749). | Persistence behavior matches a documented secret-handling policy. |
| B05 | [Forge writes](../../src/vanthor/memory/sqlite_forge.py#L3924-L3939) span database and filesystem changes. A crash could leave them inconsistent. | Recovery reconciles the approved bytes and ledger before retry. |
| B06 | [Plugin](../../src/vanthor/plugins/host_process.py#L43-L49) and [coder](../../SECURITY.md#L44) processes share account privileges. | Document the trust boundary and keep unsupported unattended use disabled. |

## 6. Phase 0 exit criteria

- [ ] Every subsystem has an implementation status, evidence source and explicit validation gaps.
- [ ] The dependency, CLI, storage, permission and documentation inventories are complete.
- [ ] Platform results, baseline measurements and recovery outcomes are recorded or explicitly blocked with a reason.
- [ ] Every open defect has a priority, owner, reproduction or risk rationale, and a measurable acceptance check.
- [ ] Reconcile [FOUNDATION](../../FOUNDATION.md), [ROADMAP](../../ROADMAP.md), [architecture](../../ARCHITECTURE.md), [security](../../SECURITY.md), [ADRs](../decisions/) and [changelog](../../CHANGELOG.md) against the capability inventory.
- [ ] Review the baseline with the owner and agree on Phase 1 scope and ordering.

Phase 0 can close with known failures. Its purpose is to establish an honest,
repeatable comparison point. Track repairs and their results against separate
commits so the original baseline stays intact.
