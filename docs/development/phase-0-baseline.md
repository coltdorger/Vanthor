# Phase 0 — VANTHOR project baseline

**Verification complete · 2026-12-14 · [main at ae10478](https://github.com/coltdorger/Vanthor/tree/ae1047858acbe8d7feb1b75804ff63caf2881fb5)**

Phase 0 records what works today, what fails and what remains unknown before
the first repair or refactor. Use this commit as the comparison point for
Phase 1. Preserve the original results when adding later measurements.

**Scope.** Inspect source, run checks against disposable data and record
evidence. Leave production data, the personal vault, code, tests, dependencies,
schema and configuration unchanged. Keep signed-in services and paid trials
outside the offline checks.

**Decision.** The comparison point is established. All four [CI jobs](https://github.com/coltdorger/Vanthor/actions/runs/48787081802)
passed. Local Windows type checking still fails. Migrations, disposable
restore, worker recovery and four local inference smoke tests passed.
Keep unattended writes and untrusted execution gated until the P0 findings
are resolved. [Phase 1 ordering](#6-phase-0-exit-criteria) is recorded below.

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
| Providers and routing | Inspected [retry-based routing](../../src/vanthor/gateway/routing.py#L167-L205). The [OpenRouter trial](../trials/2026-12-09-first-real-run.md#L79-L89) reports 9/9 runs. | Local tool round trips passed. Hard-task escalation and general quality remain unmeasured. |
| Conversations and knowledge | Inspected [chat](../../src/vanthor/cli/chat.py#L1159-L1215) and [scoped search](../../src/vanthor/memory/sqlite_knowledge.py#L172-L205). SQLite holds sessions and knowledge. | Literal retrieval passed. Semantic quality, concurrent forgetting and Obsidian integration remain open. |
| Plugins and permissions | Inspected [workspace checks](../../src/vanthor/security/workspace.py#L237-L267) and the [same-account host](../../src/vanthor/plugins/host_process.py#L43-L49). | Two-workspace test passed. Same-account processes still depend on trusted code. |
| Agents, queues and delegation | Inspected [worker execution](../../src/vanthor/cli/worker.py#L1598-L1706). [ADR-0024](../decisions/0024-v08-plan-enterprise-and-mission-control.md#L208-L223) records gaps in live validation. | Worker recovery passed. Cross-run deduplication and live delegation remain open. |
| Forge and GitHub | Inspected [stage execution](../../src/vanthor/cli/forge_run.py#L896-L1029). The [bridge devlog](../devlogs/2026-12-11.md#L204-L220) reports no signed-in run. | Establish recovery behavior and identify evidence for a real assignment, draft PR and CI round trip. |
| Operations and workspaces | Inspected [status](../../src/vanthor/cli/status.py#L90-L97), [roles](../../src/vanthor/cli/members.py#L1-L30) and [worker approvals](../../src/vanthor/cli/worker.py#L275-L299). | Disposable restore passed. Automated restores, heartbeats and durable approvals remain open. |
| Home assistant | [ADR-0025](../decisions/0025-v09-plan-home-assistant.md#L1-L10) is a proposal. | Keep prototype results separate from integrated VANTHOR capabilities. No household rollout in Phase 0. |

## 3. Architecture, CLI and data

**Observed import map.** A static scan of Python imports found the following
direct package dependencies. It excludes same-package imports and dynamic loading.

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
`PRAGMA integrity_check` returned `ok`. See the separate upgrade and restore drills below.

### Architecture and trust boundaries

The scan covered 134 Python files with both static import forms.
The package entry point imports the
CLI, which reads the root package version. No relative imports appeared.
This establishes package edges, not runtime isolation. Compare
[ADR-0002](../decisions/0002-modular-monolith.md#L15-L20) and the
[module inventory](../../ARCHITECTURE.md#L43-L59).

| Boundary | Current behavior and implication |
| --- | --- |
| Domain and storage | Core has no internal dependencies. Memory imports only core, yet contains [Forge transitions](../../src/vanthor/memory/sqlite_forge.py#L3488-L3523) and queue logic. An import check alone cannot identify this ownership overlap. |
| Execution | The runtime uses memory directly and [recognizes the concrete router](../../src/vanthor/runtime/agent.py#L1138-L1186) for accounting. The gateway owns SDK integration. Chat and worker orchestration live in the CLI. |
| Request authority | [Role check](../../src/vanthor/cli/main.py#L277-L295) precedes command dispatch. [Membership](../../src/vanthor/cli/members.py#L4-L10) relies on local account and database trust. Workspace grants narrow normal tools. Interactive approvals require a terminal or prior explicit authorization. The worker preapproves or declines without suspending. |
| Child processes | [Plugin host](../../src/vanthor/plugins/host_process.py#L636-L649) is the process default. In-process plugins execute in the parent. [Claude Code](../../src/vanthor/forge/coder_process.py#L1293-L1303) runs on a copy when configured for an approved sandbox stage. Neither child has a separate OS identity. The coder's internal tools skip per-call VANTHOR policy and audit. |
| Data leaving the device | [Locality checks](../../src/vanthor/cli/locality.py#L44-L85) permit mock and loopback Ollama in local-only workspaces. Named chains are treated as hosted. [Fallback](../../src/vanthor/gateway/routing.py#L167-L205) follows retries, not task difficulty. A fresh run defaults to mock, not a local or hosted real model. |

The [package manifest](../../pyproject.toml#L14-L38) requires Python 3.12+
and Pydantic 2.9–<3. The optional Anthropic extra is 2.8–<2.9 and included
in development. Local locked versions were Pydantic 2.14.4, Anthropic 2.8.0,
Ruff 0.17.6, mypy 2.4.1, pytest 9.2.0 and pytest-cov 7.1.0. See
[uv.lock](../../uv.lock) for transitives. Appendix A records all 47 settings.
No plugin modules, embeddings, endpoint files, route files, Forge runs or coder
executable are selected by default. Chat saves by default. Foreground
`run` saves on opt-in. Chat and worker open audit even with the general
audit switch off. Only calculator is on the default built-in allowlist.

### CLI acceptance sample

Observed through the real CLI parser and command handlers with a fresh
temporary data directory. Each row used `--json` except the malformed flag.
The full option inventory is in Appendix B. All 125 parser paths, including
the root and command groups, rendered help with exit 0. There are 106 leaves.
Help availability says nothing about authorization or successful execution.

| Input after `vanthor` | Exit and relevant output | File effect |
| --- | --- | --- |
| `run "Calculate 25 multiplied by 17"` | 0, completed, one tool, result "The result is 425." | None |
| `run anything --scenario provider-error` | 1, failed, provider_error, no result | None |
| `run anything --scenario runaway --max-iterations 2` | 1, budget_exhausted, max_iterations, two calls | None |
| `run hi --provider bad`, unknown flag, or `run hello --session absent` | 2, stderr diagnostic with no JSON body | None |
| `status` and `inbox` | 0, status includes queue, spending and not_built. Inbox includes count and items. | None |
| Same calculator run with `--save` | 0, completed, one tool | Created vanthor.db |
| `stop`, then `stop --status`, then `stop --clear` on restored data (plain output) | 0, 1, 0 respectively | Marker created, observed, removed |

Consumers must check the exit code before assuming JSON. Execution summaries
include execution and session IDs, save and resume information, tool and model
counts, usage, cost, result and error fields. A zero process exit does not
guarantee event-file delivery (B08).

### Storage ownership and retention

Inspected [migrations 1–24](../../src/vanthor/memory/sqlite.py) and write
statements. All 39 base tables carry user_id and workspace_id. In the table
below, writer names are modules in [memory](../../src/vanthor/memory/).
Restore the database as a unit, including audit and reconciliation records.
"Retained" means no routine expiry was identified in the baseline. It does
not imply immutable storage. Scope columns alone cannot isolate OS users.

| Tables | Primary writer(s) | Authority, lifecycle and recovery |
| --- | --- | --- |
| sessions, messages | sqlite | Original turns and revisions. Rewind or delete via session commands. Restore together. |
| documents, chunks, chunk_vectors | sqlite_knowledge | Ingested snapshot and search material. Replace or remove documents explicitly. Preserve imported content until matching originals are verified. Recompute vectors from the same text and model. |
| workspace_policies, audit_log | sqlite_security | Stored grants and append-only evidence. Policy changes are audited. [Retention reports age](../../src/vanthor/cli/audit.py#L780-L796) without purging. Preserve the chain and check its head. |
| workspace_members, workspace_rules, workspace_marks | sqlite_members, sqlite_marks | Account roles, workspace rules and provider locality. Explicit administrative changes. Restore before starting workers. |
| workspace_budgets, usage_runs, usage_models | sqlite_usage | Limits, reservations and cost history. Clear limits or release reservations explicitly. Retain usage and reconcile outstanding reservations before retrying. |
| agents, agent_tasks, agent_runs, agent_run_events, agent_pruned_keys | sqlite_agents, sqlite_runlog, sqlite_retention | Definitions, queue, outcomes and deduplication. [Pruning](../../src/vanthor/memory/sqlite_retention.py#L9-L32) targets eligible history and events. Retain keys. Recover expired claims. |
| agent_schedules, agent_triggers | sqlite_schedules, sqlite_triggers, sqlite_agents | Retained scheduling and trigger state. Disable explicitly. Check next firing and dedupe keys after restore. |
| agent_delegations, agent_verdicts, knowledge_proposals | sqlite_agents, sqlite_delegation, sqlite_proposals | Cross-task links, verdicts and proposed knowledge. Preserve with task history and review outstanding decisions. |
| forge_repos, forge_assignments, forge_stages, forge_changes, forge_reviews | sqlite_forge | Approved registrations, stages, changes and review state. Retain and reconcile with the separate checkout before continuing. |
| forge_remotes, forge_pushes, forge_checks, forge_rounds | sqlite_forge | Remote linkage, publication and CI evidence. Verify actual remote state before a retry. A database restore cannot undo publication. |
| assistant_facts, assistant_targets, assistant_handoffs | sqlite_assistant | Explicit facts, allowed targets and dispatch records. Forget facts or disallow targets explicitly. Session forgetting removes handoff records but leaves dispatched tasks. |
| assistant_summaries, assistant_pieces, assistant_progress, assistant_vectors | sqlite_assistant | Derived recall and progress, including editable summaries. Preserve edits. Forget by summary or session. [Raw turns are separate](../../src/vanthor/memory/sqlite_assistant.py#L630-L665). |

**Files outside the base tables**

| Surface | Writer, scope and recovery |
| --- | --- |
| [Data directory](../../src/vanthor/config/paths.py#L18-L50) | Per OS user unless overridden. SQLite owns vanthor.db and transient journals. Use a consistent SQLite backup. Knowledge creates a per-scope FTS5 index and five shadow tables, rebuildable from chunks. |
| [Audit key](../../src/vanthor/cli/audit_key.py) and [STOP](../../src/vanthor/config/settings.py#L420-L432) | CLI writes the database-adjacent .audit-key and deployment stop marker. Protect the key separately from public exports. Preserve stopped state and check configured overrides. |
| Routes, endpoints, prices, named environment variables, .env | Operator inputs. Restore configuration from trusted copies and provision credentials separately. [Endpoint keys](../../src/vanthor/cli/endpoints.py#L48-L76) use named lookup. Worker uses process environment. [Forge push/sync](../../src/vanthor/cli/forge.py#L1232-L1257) read a named token such as VANTHOR_SANDBOX_TOKEN, preferring environment over the current directory's .env outside the assignment checkout. |
| Markdown/text sources, plugin packages, external CLI profile | Operator or external program owns the originals. Preserve independently. Reindex approved documents and reverify installed plugins. Personal vault stays outside this baseline. |
| Forge checkout, [sibling coder directory](../../src/vanthor/cli/forge_run.py#L251-L260) and plugin work directories | Repository state belongs to Git and the checkout. Worker copies and plugin scratch are temporary. Inspect interrupted runs before cleanup. Do not replay pending writes automatically. |
| Event JSONL, audit exports and manifests, patches, reports, memory exports | Explicit user-selected files written by CLI/sinks. Protect and expire separately. Deleting a conversation cannot recall exported copies. |

### Migration and restore drills

- **Upgrade matrix passed.** Built databases using the checked-in migration
  statements through each starting version 1–23, plus 0 and 24 controls.
  For every populated case, seeded two messages under the same session ID in
  three user/workspace combinations at version 1. Opening the current store
  reached 24 in every case. Compared exact message rows, retrieved the two
  expected messages in each scope and none in a fourth. Integrity and foreign
  key checks passed. The 25-case loop took 7.22 s. A synthetic version 25
  was refused and its file remained byte-identical. This exercises historical
  DDL and conversation data, not every historical application's data shape.
- **Restore passed.** With mock, audit and usage enabled, denied then granted
  calculator, indexed one synthetic note, saved one calculator turn, created a
  math agent, completed one task, queued another and set STOP. With writers
  idle, used Python SQLite's backup API into an empty directory and copied
  the key and marker. Copy time was 9 ms in one run. All rows matched across
  45 tables including FTS. Integrity returned ok and foreign_key_check was
  empty. The six JSON views (sessions, lexical search, stored policy, tasks,
  audit and usage) matched after dropping the database path. The nine-record
  audit chain verified. Four messages and two usage runs survived.
- **Restart passed.** STOP remained set. Clearing it in the disposable restore
  allowed the pending task to finish, leaving two completed tasks. Audit
  verification passed again. The other workspace listed no sessions, tasks
  or search hits. Replacing an indexed source in a separate drill removed its
  old term. A stale session append was refused. This drill does not establish
  unattended backup scheduling, power-loss durability or remote reconciliation.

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

### Reproduction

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

### Full cross-platform baseline

Verified the SHA in **all four logs** of [GitHub Actions run 148](https://github.com/coltdorger/Vanthor/actions/runs/48787081802)
from 2026-12-11. These are full runs on the pinned commit. The earlier
local subset is retained for comparison. Do not add its counts to CI.

| Job and Python | Tests and skips | Combined statement/branch score | Other checks |
| --- | --- | --- | --- |
| [Linux 3.12.16](https://github.com/coltdorger/Vanthor/actions/runs/48787081802/job/149990113868) | 6,023 passed, 1 skipped, 722.90 s | 95.33% | Ruff, mypy and calculator passed |
| [Linux 3.13.18](https://github.com/coltdorger/Vanthor/actions/runs/48787081802/job/149990114435) | 6,023 passed, 1 skipped, 1,039.68 s | 95.33% | Ruff, mypy and calculator passed |
| [Windows 3.13.17](https://github.com/coltdorger/Vanthor/actions/runs/48787081802/job/149990114338) | 5,815 passed, 209 skipped, 2,514.54 s | Not collected by this job | Calculator passed. No Windows mypy step. |
| [Linux base 3.12.16](https://github.com/coltdorger/Vanthor/actions/runs/48787081802/job/149990114610) | Separate install job passed | Not applicable | Locked no-dev install, Anthropic absent, imports and 425 passed. Selecting missing provider returned 2 with install guidance. |

Both Linux jobs skipped the Windows Job Object case. Windows skipped 103
Forge path cases, 64 CLI coder cases, 22 unit coder cases, 6 hostile-plugin
cases, 4 cancellations, 2 scheduling, 2 terminal approval, 2 plugin loader
and one each for knowledge, checkout, plugin host and session store. Cross-OS
passes do not prove identical process and filesystem guarantees.

The two Linux jobs reported identical module scores. The overall 85% gate
cannot establish correctness of every branch combination, as B01 illustrates.

| Module within src/vanthor | Coverage | Module within src/vanthor | Coverage |
| --- | ---: | --- | ---: |
| runtime/agent.py | 97% | gateway/ollama.py | 97% |
| security/workspace.py | 99% | plugins/host_process.py | 91% |
| cli/chat.py | 86% | cli/worker.py | 95% |
| cli/forge_run.py | 85% | forge/coder_process.py | 91% |
| forge/files.py | 94% | memory/sqlite_forge.py | 91% |
| memory/sqlite.py | 99% | | |

**Fresh Windows checks, 2026-12-14.** Python 3.13.15. Ruff repeated the
earlier pass. Strict mypy repeated the 12 errors (B07). The pytest selection
`-k "migrat or recover or abandoned or worker_dies or expired_lease or lease_expired or stale_claim or killed_worker"`
passed 99 tests with 5,925 deselected in 29.83 s. Separately, the
[real worker exit](../../tests/security/test_agent_security.py#L176-L232)
and [two-workspace plugin](../../tests/security/test_plugin_security.py#L86-L110)
tests both passed in 18.02 s. The former observes a worker process exit,
lease expiry, explicit retry and the following task completing once.
The local checks used the virtual environment's Python via `-m`.

### Synthetic performance baseline

Local Windows, temporary database, default settings except as specified.
These are small-sample observations for regression comparisons. No production
load, concurrent writers or guarantees about other machines are implied.

| Workload | Measurement | Outcome |
| --- | --- | --- |
| Seven fresh Python processes running the quiet mock calculator | Median 409.25 ms, range 399.01–437.65 ms | All returned 425, no DB created. Includes interpreter, CLI and inference overhead. |
| 100 one-chunk documents, 1,000 ASCII characters each, unique tag per document. Retrieve each tag once through KnowledgeRetriever without embeddings. | Median 2.16 ms, range 2.05–3.04 ms | 100/100 returned exactly the right chunk. Tests literal lookup only. DB grew from 466,944 to 819,200 bytes. |
| One expired task at a time, 120 s lease, advance injected UTC clock by 121 s, reopen store and time recover_expired only | First pass, ten per policy. Median 547.02 ms with one attempt and 4.66 ms with two. Reversed order, five per policy, 4.10 and 4.13 ms respectively. | All 30 behaved as expected. One attempt failed visibly, two requeued. Stale completions were rejected and the new lease completed. A second recovery returned nothing. First-pass variability is unexplained. Do not set a latency target from it. |

Five full session reads per size after the retrieval workload. Each new
session added alternating 500-character user and assistant messages. Peak
is an additional read under Python tracemalloc, excluding native allocations
and model memory. File sizes are cumulative, including earlier sessions.

| Messages in new session | Median read | Peak Python bytes | Database bytes |
| ---: | ---: | ---: | ---: |
| 100 | 1.27 ms | 221,028 | 888,832 |
| 1,000 | 5.94 ms | 2,358,878 | 1,609,728 |
| 10,000 | 58.82 ms | 24,468,280 | 8,814,592 |

### Model evidence

**Observed locally.** Ollama 0.40.21 via loopback, no downloads. Used
`run` with `--provider ollama --model MODEL --no-knowledge --no-save --json`
and then added `--stream`. Prompt was "Use the calculator tool to multiply
25 by 17. Return only the result." Each trial used the default 1,024 output
cap and 60 s run limit. Time includes process startup. Whole ran first, so
model loading can confound comparisons. This measures completion, not first token.

| Model and digest prefix | Whole, seconds and input/output tokens | Streamed, seconds and input/output tokens |
| --- | --- | --- |
| qwen3:4b-instruct-2507-q4_K_M, 0edcdef34593 | 14.818 s, 1,018/37 | 2.545 s, 1,018/37 |
| gemma4:e4b, dc35e8d9c606 | 21.310 s, 487/150 | 5.901 s, 487/138 |

All four returned 425 with one tool call and two model calls. No session
was saved. Cost was unknown in the ledger. No paid endpoint was used.
The sample establishes a working local calculator round trip, not routing
quality, sustained latency, household readiness or Forge reliability.

**Reported historically.** The [December 9 OpenRouter trial](../trials/2026-12-09-first-real-run.md#L1-L89)
used amazon/ergo-1.0 on a different branch with USD 1/run, 5/day and 10/month
limits. Nine correct calculator runs took 1.6–3.4 s each excluding startup.
Ledger USD 0.0105 versus provider USD 0.00624. No current billing or price
claim follows from that trial.

**Outside this baseline.** Signed-in Claude Code, paid hosted rechecks,
live delegation, GitHub publication and household devices need controlled
accounts, authorized spending or external side effects. No such action was
taken. The vault was not accessed. No evidence here supports operational
acceptance of those capabilities.

## 5. Defect register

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

### Repair ownership and acceptance

Owners below identify the responsible subsystem for planning. No individual
or GitHub issue has been assigned. P0 blocks use of the affected capability.
P1 precedes unattended deployment. P2 is cleanup.

| ID | Priority and owner | Reproduction or reason | Pass condition |
| --- | --- | --- | --- |
| B01 | P0 · Gateway and runtime | Replay Ollama length with a well-formed tool call in both modes. Also test END_TURN with a call. | Zero policy requests and handler invocations on truncated or contradictory replies. |
| B02 | P0 · Forge and queue | Change the coder limit between approval and claim. | Claim and retry reject widening until a new approval. Revocation still takes effect. |
| B03 | P0 · Chat | Inspect outbound tools, task reports and status with both off switches. [Memory-off path](../../src/vanthor/cli/chat.py#L1106-L1115) still includes reports. | No tools advertised or executed, no optional context sent and no reports marked delivered. |
| B04 | P1 · Sessions and logging | Save a synthetic canary and split it across [stream events](../../src/vanthor/cli/runlog.py#L123-L139). | Known credentials absent from retained titles, messages, event streams and exports, or input rejected before storage. |
| B05 | P0 · Forge storage | Interrupt between publication and DB commit or during a multi-file change. | Reconcile all files before retry or push. Explicit partial outcome on uncertain state. |
| B06 | P0 · Process isolation | Same-account child privileges exceed a filtered environment. | Independent OS confinement demonstrated with synthetic fixtures before untrusted unattended execution. |
| B07 | P1 · Platform | Windows mypy flags [child](../../src/vanthor/plugins/host_child.py#L432), [host](../../src/vanthor/plugins/host_process.py#L412-L474) and [coder](../../src/vanthor/forge/coder_process.py#L1195-L1218) POSIX symbols. | Strict checks pass on Windows and Linux without broad ignores. |
| B08 | P1 · Observability | Prior mock run pointed events-file at a directory. [Sink failure](../../src/vanthor/observability/events.py#L87-L92) was counted internally and the CLI returned 0 without warning. | Report failed delivery to the operator without replaying the action. |
| B09 | P1 · Memory | [Forget](../../src/vanthor/cli/memory.py#L385-L410) spans two writes and confirms a count without binding a revision. Concurrent appends could be lost. | Concurrent changes force reconfirmation. An interruption leaves an atomic or recoverable outcome. |
| B10 | P1 · Runtime and tasks | [Cost checks](../../src/vanthor/runtime/agent.py#L1537-L1574) occur after inference and [call ID deduplication](../../src/vanthor/runtime/agent.py#L1226-L1238) is per execution. | Demonstrate budget exhaustion before a further paid call and reconcile an uncertain external effect before retry. |
| B11 | P1 · Forge execution | [Child cancellation polling](../../src/vanthor/cli/forge_run.py#L896-L923) ends before [file application](../../src/vanthor/cli/forge_run.py#L959-L1025). A [thread timeout](../../src/vanthor/tools/registry.py#L123-L163) can outlive its caller. | Stop during import prevents subsequent publication. In-flight changes are reconciled with B05 before replay. |
| B12 | P2 · Documentation and tests | Current-state contradictions below and a [fixed sleep](../../tests/integration/test_cancellation.py#L725-L729) that assumes startup. | One current capability matrix matches the implementation. Cancellation tests explicitly observe readiness. |

### Documentation reconciliation

| Source | Baseline interpretation |
| --- | --- |
| [FOUNDATION](../../FOUNDATION.md#L118-L122), [ADR-0010](../decisions/0010-development-tool-independence.md#L11-L17), [AGENTS](../../AGENTS.md#L23-L51), [ADR-0026](../decisions/0026-claude-code-coder-bridge.md) | The runtime is independent of an installed coding agent. The optional external coder is an exception to the original invocation and per-tool policy rules. Treat it as experimental. |
| [ROADMAP](../../ROADMAP.md#L356-L368), [ADR-0024](../decisions/0024-v08-plan-enterprise-and-mission-control.md#L163-L175), [CHANGELOG](../../CHANGELOG.md#L7-L52) | Several v0.8 slices are on main. The inbox is an operator view. Durable suspended approvals, a verified always-on installation and an enterprise release demonstration remain unproven. |
| [ARCHITECTURE](../../ARCHITECTURE.md#L1207-L1219) | The missing-features section lags [Bedrock](../../src/vanthor/gateway/bedrock.py#L123-L168), [summaries](../../src/vanthor/cli/chat.py#L1306-L1393) and [audit export](../../src/vanthor/cli/audit.py#L485-L518). |
| [SECURITY](../../SECURITY.md#L496-L508), [ADR-0017](../decisions/0017-project-knowledge-ingestion-and-retrieval.md#L426-L437) | The shared BM25 statistics warning is stale. Current FTS indexes are per scope. Plaintext retention is real. The [coder guarantee](../../SECURITY.md#L44) covers preflight refusal but later per-file failures can retain earlier changes. |
| [FOUNDATION](../../FOUNDATION.md#L353-L387), [ADR-0025](../decisions/0025-v09-plan-home-assistant.md#L350-L357) | Proposed spoken approvals and shared displays need an authenticated privacy design before deployment. No household capability was credited from a prototype. |

## 6. Phase 0 exit criteria

- [x] Capability and implementation evidence recorded, with validation gaps.
- [x] Dependency, CLI, storage, permission and documentation inventories recorded.
- [x] Full platform jobs, local measurements, recovery outcomes and test exclusions recorded.
- [x] Baseline findings have priorities, subsystem owners and acceptance checks.
- [x] Current documentation conflicts reconciled against the pinned code.
- [x] Owner reviewed the proposed Phase 1 ordering and selected the sequence below on 2026-12-14.

**Phase 0 is complete as a comparison baseline.** It leaves the failures
above open. The owner selected the following order for Phase 1 planning.

1. Reject truncated tool calls (B01).
2. Bind Forge approval through execution and retry (B02).
3. Enforce chat off switches (B03).
4. Address persistence and isolation, including B04–B06, B09 and B11.

Track other readiness findings alongside their owning components. No application
code or live data changed during Phase 0. Keep new measurements associated
with their own commit.

## Appendix A — Configuration defaults

Generated from [Settings](../../src/vanthor/config/settings.py) using
`Settings().model_dump()` and `env_name` without loading user settings.
Unset means no explicit value in the model. Platform path selection and
provider-specific defaults can still apply.

<details>
<summary>All 47 settings</summary>

| Environment variable | Default |
| --- | --- |
| `VANTHOR_ENVIRONMENT` | `development` |
| `VANTHOR_LOG_LEVEL` | `INFO` |
| `VANTHOR_PROVIDER` | `mock` |
| `VANTHOR_MODEL` | `unset` |
| `VANTHOR_OLLAMA_BASE_URL` | `http://127.0.0.1:11434` |
| `ANTHROPIC_API_KEY` | `unset` |
| `VANTHOR_ANTHROPIC_BASE_URL` | `https://api.anthropic.com` |
| `AWS_BEARER_TOKEN_BEDROCK` | `unset` |
| `VANTHOR_BEDROCK_REGION` | `us-east-1` |
| `VANTHOR_BEDROCK_BASE_URL` | `unset` |
| `VANTHOR_ENDPOINTS_FILE` | `unset` |
| `VANTHOR_MAX_OUTPUT_TOKENS` | `1024` |
| `VANTHOR_PROVIDER_TIMEOUT_SECONDS` | `60.0` |
| `VANTHOR_ALLOWED_TOOLS` | `('calculator',)` |
| `VANTHOR_MAX_ITERATIONS` | `8` |
| `VANTHOR_MAX_TOOL_CALLS` | `16` |
| `VANTHOR_TIMEOUT_SECONDS` | `60.0` |
| `VANTHOR_MAX_TOTAL_TOKENS` | `unset` |
| `VANTHOR_MAX_PROVIDER_RETRIES` | `1` |
| `VANTHOR_ROUTES_FILE` | `unset` |
| `VANTHOR_CHAT_PROVIDER` | `unset` |
| `VANTHOR_CHAT_MODEL` | `unset` |
| `VANTHOR_CHAT_CONTEXT_CHARS` | `48000` |
| `VANTHOR_FIRST_EVENT_SECONDS` | `10.0` |
| `VANTHOR_PRICE_TABLE` | `unset` |
| `VANTHOR_MAX_COST` | `unset` |
| `VANTHOR_USER_ID` | `local` |
| `VANTHOR_WORKSPACE_ID` | `personal` |
| `VANTHOR_PERSIST_SESSIONS` | `False` |
| `VANTHOR_DATA_DIR` | `unset` |
| `VANTHOR_DB_PATH` | `unset` |
| `VANTHOR_MAX_CONTEXT_MESSAGES` | `200` |
| `VANTHOR_MAX_CONTEXT_CHARS` | `200000` |
| `VANTHOR_KNOWLEDGE` | `True` |
| `VANTHOR_KNOWLEDGE_TOP_K` | `5` |
| `VANTHOR_MAX_KNOWLEDGE_CHARS` | `8000` |
| `VANTHOR_KNOWLEDGE_CHUNK_CHARS` | `1200` |
| `VANTHOR_KNOWLEDGE_MAX_FILE_BYTES` | `1048576` |
| `VANTHOR_EMBEDDING_MODEL` | `unset` |
| `VANTHOR_EMBEDDING_TIMEOUT_SECONDS` | `30.0` |
| `VANTHOR_PLUGIN_MODULES` | `()` |
| `VANTHOR_PLUGIN_ISOLATION` | `process` |
| `VANTHOR_AUDIT` | `False` |
| `VANTHOR_RECORD_USAGE` | `False` |
| `VANTHOR_STOP_FILE` | `unset` |
| `VANTHOR_FORGE_RUNS` | `False` |
| `VANTHOR_CLAUDE_CODE_PATH` | `unset` |

</details>

## Appendix B — CLI contract inventory

Generated from [build_parser](../../src/vanthor/cli/main.py) by recursively
visiting subparser choices, sorting paths and long flags, and excluding
help. The table contains 262 flag occurrences and 103 distinct long flags.
A dash means the path itself adds no long options. Subcommands may add more.
Use `--help` on the relevant path for positional arguments and constraints.

<details>
<summary>All 125 parser paths</summary>

| Path after vanthor | Long flags |
| --- | --- |
| `(root)` | `--version` |
| `agents` | — |
| `agents cancel` | `--tree` |
| `agents create` | `--approve` `--budget-day` `--budget-month` `--delegate-to` `--description` `--instructions` `--max-attempts` `--max-cost` `--max-iterations` `--max-tool-calls` `--max-total-tokens` `--model` `--one-at-a-time` `--propose-knowledge` `--provider` `--timeout` `--tool` `--verify-with` `--wait-at-most` `--yes` |
| `agents disable` | — |
| `agents enable` | `--yes` |
| `agents enqueue` | `--dedupe-key` `--json` `--max-attempts` `--not-before` |
| `agents history` | `--agent` `--json` `--limit` |
| `agents list` | `--json` |
| `agents log` | `--json` `--run` |
| `agents metrics` | `--agent` `--by` `--json` `--periods` |
| `agents prune` | `--agent` `--apply` `--events-older-than` `--json` `--older-than` `--yes` |
| `agents retry` | — |
| `agents run-due` | `--agent` `--events-file` `--json` `--lease-seconds` `--max-tasks` `--quiet` `--retry-delay` |
| `agents schedule` | — |
| `agents schedule add` | `--max-attempts` `--start-now` `--yes` |
| `agents schedule disable` | — |
| `agents schedule enable` | `--yes` |
| `agents schedule list` | `--agent` `--json` |
| `agents schedule show` | `--json` |
| `agents schedule update` | `--max-attempts` `--objective` `--when` `--yes` |
| `agents show` | `--json` |
| `agents task` | `--json` |
| `agents tasks` | `--agent` `--json` `--limit` `--status` |
| `agents tree` | `--json` |
| `agents trigger` | — |
| `agents trigger add` | `--max-attempts` `--yes` |
| `agents trigger disable` | — |
| `agents trigger enable` | `--yes` |
| `agents trigger list` | `--agent` `--json` |
| `agents trigger show` | `--json` |
| `agents trigger update` | `--max-attempts` `--objective` `--on` `--yes` |
| `agents update` | `--approve` `--budget-day` `--budget-month` `--delegate-to` `--description` `--instructions` `--max-attempts` `--max-cost` `--max-iterations` `--max-tool-calls` `--max-total-tokens` `--model` `--no-approve` `--no-budget` `--no-delegates` `--no-propose-knowledge` `--no-tools` `--no-verify` `--no-wait-limit` `--one-at-a-time` `--propose-knowledge` `--provider` `--several-at-a-time` `--timeout` `--tool` `--verify-with` `--wait-at-most` `--yes` |
| `agents work` | `--agent` `--events-file` `--json` `--lease-seconds` `--max-rounds` `--max-tasks` `--poll` `--quiet` `--retry-delay` |
| `audit` | — |
| `audit export` | `--since` `--to` `--until` |
| `audit list` | `--json` `--limit` `--type` |
| `audit retention` | `--clear` `--days` `--json` `--yes` |
| `audit verify` | `--expect-head` `--json` `--manifest` |
| `budget` | — |
| `budget clear` | `--yes` |
| `budget release` | `--yes` |
| `budget set` | `--yes` |
| `budget show` | `--json` |
| `chat` | `--context-chars` `--deny-tool` `--model` `--new` `--no-memory` `--no-save` `--no-stream` `--no-tools` `--provider` `--session` |
| `chat allow` | `--external` `--yes` |
| `chat allowed` | `--json` |
| `chat disallow` | — |
| `chat eval` | `--case` `--cost-cap` `--json` `--list` |
| `forge` | — |
| `forge assign` | — |
| `forge assign approve` | `--sha256` `--yes` |
| `forge assign cancel` | — |
| `forge assign create` | `--coder` `--cost-limit` `--json` `--planner` `--requirement-file` `--reviewer` `--title` |
| `forge assign list` | `--json` `--limit` `--status` |
| `forge assign show` | `--json` |
| `forge changes` | `--json` |
| `forge export` | `--sha256` `--to` |
| `forge fix` | `--sha256` `--yes` |
| `forge plan` | — |
| `forge plan approve` | `--sha256` `--yes` |
| `forge plan show` | `--json` |
| `forge push` | `--sha256` `--yes` |
| `forge repo` | — |
| `forge repo add` | `--coder` `--path` `--planner` `--protected` `--reviewer` `--unreadable` `--writable` `--yes` |
| `forge repo github` | `--clear` `--repo` `--token-env` `--yes` |
| `forge repo list` | `--json` |
| `forge repo remove` | — |
| `forge repo sandbox` | `--clear` `--yes` |
| `forge repo show` | `--json` |
| `forge show` | `--json` |
| `forge sync` | `--json` `--logs` |
| `inbox` | `--json` `--limit` |
| `knowledge` | — |
| `knowledge add` | `--follow-symlinks` `--json` `--max-files` `--recursive` |
| `knowledge list` | `--json` `--limit` |
| `knowledge proposals` | — |
| `knowledge proposals accept` | `--sha256` `--title` `--yes` |
| `knowledge proposals list` | `--json` `--limit` `--status` |
| `knowledge proposals reject` | `--yes` |
| `knowledge proposals show` | `--json` |
| `knowledge remove` | — |
| `knowledge search` | `--json` |
| `knowledge show` | `--json` |
| `members` | — |
| `members add` | `--role` `--yes` |
| `members four-eyes` | `--yes` |
| `members list` | `--json` |
| `members remove` | `--yes` |
| `memory` | — |
| `memory edit` | `--from` |
| `memory export` | `--to` |
| `memory forget` | `--session` `--yes` |
| `memory list` | `--json` |
| `memory pin` | — |
| `memory search` | `--session` |
| `memory show` | — |
| `memory unpin` | — |
| `plugins` | — |
| `plugins disable` | — |
| `plugins enable` | `--set` `--yes` |
| `plugins list` | `--json` |
| `plugins show` | `--json` |
| `policy` | — |
| `policy allow` | `--yes` |
| `policy deny` | — |
| `policy providers` | `--yes` |
| `policy require-approval` | `--yes` |
| `policy show` | `--json` |
| `report` | `--assignment` `--to` `--with-answers` |
| `run` | `--approve` `--deny-tool` `--events-file` `--json` `--knowledge` `--max-iterations` `--model` `--no-knowledge` `--no-save` `--provider` `--quiet` `--resume` `--save` `--scenario` `--session` `--stream` `--timeout` |
| `secrets` | — |
| `secrets list` | `--json` |
| `secrets map` | `--yes` |
| `secrets unmap` | — |
| `sessions` | — |
| `sessions delete` | — |
| `sessions list` | `--json` `--limit` |
| `sessions rename` | — |
| `sessions rewind` | `--turns` |
| `sessions show` | `--json` |
| `status` | `--all-workspaces` `--json` `--watch` |
| `stop` | `--clear` `--status` |
| `tools` | — |
| `usage` | `--by` `--days` `--json` |

</details>
