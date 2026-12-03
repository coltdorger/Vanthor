# Project review: code, structure and progress (2026-12-01)

**Reviewer:** Claude Code · **Scope:** `main` at `c7e13ec` (v0.1 to v0.6), plus a read of
`milestone/v0.7` at `ac6d3ce` (draft PR #90). Nothing in either branch was changed.

**Method:** ran the full check suite on `main`, reproduced the oldest open bugs, measured the
code and docs, read the ADRs' decision lists and the open issues, and ran two independent
code reviews: one of the provider adapters against the real Anthropic and Ollama wire formats,
and one of the persistent-agent layer. Every claim below either comes with a command that
was run or is marked as read from the code.

> **Since this review (checked 2026-12-03 against `main` at `f5dae52`):** v0.7 has merged
> into `main` through slice 5 (#90, #94, #96, #99, #101), so recommendation 2 is overtaken.
> #92's test fix is on `main`, and the Linux CI limit is now 25 minutes, so recommendation
> 5 is done. Founder decisions 5 and 7 of ADR-0022 are recorded. **Still true:** issues
> #35 to #39 are open, bugs 1a to 1c are unchanged on `main`, and the real-model trial
> (ADR-0022 decision 6) has not happened. The rest of this document describes `c7e13ec`.

## Summary

The engineering is careful and the security design is strong. The project has outrun its
own verification, though. In four days (Nov 24 to 27) it built the plan for twelve months:
six milestones on `main` and four slices of v0.7. Yet **no line of it has ever talked to a
real model.** Every layer above the gateway stands on scripted mock responses. The first
real run will hit several bugs that are already visible in the code (below). In parallel,
about 220 founder decisions and about 130 deferred review findings have piled up, and one
person can't review that many.

The recommendation is to **stop building new slices** and spend the next session on the
real-model trial that ADR-0021 (decisions 16, 26, 42, 58) and ADR-0022 (decision 6) already
call for. After that, fix the small set of bugs it will expose, and cut the decision backlog
down to the few decisions that matter.

## Checks, as they ran on `main`

```text
$ uv run ruff format --check .   → 258 files already formatted
$ uv run ruff check .            → All checks passed!
$ uv run mypy                    → Success: no issues found in 103 source files
$ uv run pytest --cov            → 1 failed, 3755 passed in 325.12s; TOTAL 98% (branch)
$ uv run vanthor run "Calculate 25 multiplied by 17"   → VANTHOR: The result is 425.
```

The one failure is `test_cli_budget.py::test_release_names_a_recorded_run_and_asks`
(`assert 797.0 == 797.0 + 500`). It fails during the first two hours of every month,
because "two hours ago" is in the previous month then. The fix is #92, but #92 targets
`milestone/v0.7`, so `main` keeps the flaky test until v0.7 merges.

## Progress against the roadmap

| Version | Plan target | Built | Release gate |
|---|---|---|---|
| v0.1 Genesis | Nov 24 – Dec 6 | Everything except the board (VAN-003) and the API (VAN-029) | Met with the mock. **Not closed:** VAN-030 (#32) is open, and no `v0.1.0` tag exists |
| v0.2 Gateway | Dec 2026 | Ollama, Anthropic, the contract suite, streaming, cost, routing | **Not met.** The gate is "the same workflows through multiple providers". Neither adapter has been run against a live endpoint. No API, no Docker, no OpenAI |
| v0.3 Memory | Jan 2027 | Sessions, migrations, FTS5 and optional embeddings | Met with the mock across processes. Retrieval with a real embedding model is untested. Postgres was deferred by the founder |
| v0.4 Security | Feb 2027 | Slices 1 to 3 (plugins, policy, audit, budgets, stop, secrets, plugin host process) | Met with the mock and the example plugin. Authentication waits for the API |
| v0.5 Agents | Mar 2027 | Slices 1 to 4 (registry, queue, worker, schedules, triggers, prune) | Met with the mock. No real model, no real cron |
| v0.6 Multi-agent | Apr 2027 | Slices 1 to 4 (delegation, parallel children, verification, shared context) | Only the machinery is shown. The gate is about agents *collaborating*, which is model behaviour, and the mock can't show it (ADR-0021 says the same) |
| v0.7 Forge | May 2027 | Slices 1 to 4 on `milestone/v0.7`, switched off. Slices 5 to 7 are blocked on founder decisions 2 to 6 | Not met: no assignment has produced a PR |

**Scale:** `main` has 103 commits, 36,347 lines in `src/vanthor` (95 files), and 51,319
lines of tests. v0.7 adds 17 commits, about 9,600 lines of source and 26,000 lines in all.

The roadmap marks v0.1 to v0.6 as 🟡, which is honest. But "built on the plan's schedule"
and "past its release gate" have come apart. On the plan's own terms, only v0.1, v0.3, v0.4
and v0.5 have gates that the mock can satisfy.

## What is strong

- **Discipline:** `mypy --strict` and Ruff (with bandit rules) are clean, branch coverage
  is 98%, and there are about 3,750 tests, including separate-process end-to-end tests for
  each release gate.
- **Security as structure:** default deny, a hash-chained audit log, plugin code in its own
  process, secrets kept out of events and context, and spending by reservation. The rules
  are enforced by `tests/security/` and not only written down. The agent-layer review
  checked 12 dependency rules and found all 12 holding, 11 of them under a test.
- **Concurrency is correct:** claims, heartbeats and finishes each run in one
  `BEGIN IMMEDIATE`. In a race of 6 processes × 20 trials, exactly one claim won every
  time, and a stale lease's finish was refused after a re-claim. All 14 migrations are
  additive, and migrations 7 to 14 each have an upgrade test.
- **The adapters are faithful to the wire formats.** Realistic Anthropic SSE through the
  real SDK 2.8, and newer Ollama bodies, decode correctly. Stop reasons and the
  retryable-error classification are right.
- **Honesty:** the README, ROADMAP and ADRs say plainly that nothing was tried with a real
  model. The problem below is one the project already sees. It just hasn't acted on it.

## Findings

### 1. The first real run will hit bugs that are already in the code (high)

These were found by the adapter review and confirmed by reading the code again:

| # | Where | What happens with a real provider |
|---|---|---|
| a | `runtime/agent.py:914` | A retryable error (429, 529 overloaded, 503) is retried **immediately**, with no backoff and no `retry-after` (measured gap: 0.03 ms). With the default of one retry, the retry nearly always fails too. |
| b | `context/builder.py:341` | The output cap is **1,024 tokens**, and no setting changes it. A longer answer ends `FAILED: output_truncated` and is thrown away. Thinking models on Ollama use up this budget on reasoning. |
| c | `config/settings.py:87,91` | Both the run timeout and the per-call timeout are **60 s**. A slow first call (a cold Ollama model on CPU) ends the whole run, so its retry can never start. |
| d | `gateway/anthropic.py:581,634` | An **unknown stream event type** fails the run. Anthropic's versioning policy expects clients to ignore new event types. |
| e | `runtime/agent.py:486` | An **empty `end_turn` reply**, which the API documents for the turn after tool results, ends the run as failed. |
| f | `gateway/ollama.py:310` | **No `num_ctx` is sent.** Ollama's default window is a few thousand tokens and silently drops older messages, the objective included. (Plausible. Needs a live check.) |
| g | `gateway/ollama.py` | Tool schemas keep their `$ref`, so on Ollama the calculator's `operation` reaches the model with no type or enum. (Plausible.) |

The contract suite checks what the fake servers *send*, never what the adapter *sends* them.
That is why none of these show up in the tests.

### 2. Bugs filed on Nov 25 are still open and still reproduce (medium)

All were found by the v0.1 review (PR #34). None has been worked since.

- **#39:** the result cap is not a bound. `normalize_output("😀" * 20000)` is 18,585
  characters against a 16,000 cap, and a quote- or backslash-heavy value reaches 31,825.
- **#36:** arguments are validated in lax mode. `{"n": "5", "extra": "x"}` passes as `n=5`,
  and the extra field is silently dropped.
- **#35:** reproduced, and worse than filed. After a cut mid-batch, *none* of the batch's
  calls has a result, including the two that ran. **Impact today is low:**
  `_save_session` runs only for a completed run, so the broken history is never stored or
  replayed.
- **#38:** `config/settings.py` imports `runtime`, and also `gateway`, `memory` and
  `context`. The layer test allows this explicitly (`_LAYERS_ABOVE["config"]`), so the rule
  and the test disagree about where `config/` sits.

### 3. Decisions and review findings arrive faster than they can be resolved (high, process)

- **Founder decisions:** the "Decisions for the founder" lists in ADRs 0018 to 0022 hold
  about **220 numbered items** (13 + 5 + 44 + 64 + 93). A handful have been decided. The
  pattern is "built the recommended way, listed for the founder". That reverses the
  AGENTS.md §2 rule to ask *before* a decision that needs an ADR. It also means a "no"
  now costs a rewrite.
- **Review leftovers:** 21 open issues hold about **130 deferred findings**, one issue per
  slice. **No issue has been closed since Nov 25.** Work after sprint 1 is tracked only in
  ADRs and milestone PRs, and VAN-003 (the board, P0) is still open.
- **The trial the plan itself recommends keeps being skipped.** ADR-0021 recommended a
  real-model trial before slice 2, before slice 3, before slice 4 and before calling v0.6
  done (decisions 16, 26, 42, 58). Each time, the next slice was built instead, and then
  v0.7. v0.7 builds a coding agent on a delegation layer no model has used.

### 4. CI is about to time out (medium, near-term)

On #90 the Linux jobs took **9m10s and 9m33s against `timeout-minutes: 10`**. The Windows
job's limit went from 25 to 40 to 60 minutes in two days. Locally the suite takes 5m25s.
The next slice's tests will push Linux over the limit. Raise the limit now, and look at the
slowest tests (many end-to-end tests start real processes).

### 5. Structure: the shape that grew is not the shape on paper (medium)

- **`memory/` has become the domain layer.** It has 28 modules and 13,871 lines: sessions,
  knowledge, audit, the usage ledger, agents, the queue, schedules, triggers, the run log,
  retention, delegation, verification, proposals and conflicts. The orchestration logic is
  in `cli/worker.py` (2,087 lines). `agents/` has a single file. The documented layers no
  longer say where business logic lives.
- **Very large units:** `memory/sqlite_agents.py` has 3,002 lines. Its private helpers
  (`_held`, `_stamp`, `_get_task`, …) are imported by four other stores, so in practice it
  is their shared core. The largest functions are `_work` (283 lines, about 51 branches),
  `_view` (254 lines, about 82 branches) and `finish` (229 lines, about seven concerns in one
  transaction). `AgentRuntime.__init__` takes 17 parameters.
- **Duplication:** `finish` and `recover_expired` repeat the same end-of-claim sequence,
  including 13- and 15-element positional SQL tuples and a magic `link[8]`. "May X delegate
  to Y" is decided in four places, and the four don't agree (only the store checks the
  stored ceiling). The set of unfinished statuses is written out by hand in about eight
  places, while `FINAL_STATUSES` already exists.
- **Dead branches for old schema versions:** the writing store always runs at
  `LATEST_VERSION`, but its write paths still branch on versions 11 and 12. Only seven
  monkeypatched tests reach those branches, and every migration adds more.
- **Rule tests can be bypassed with a relative import.** Most of the import-rule tests see
  only absolute imports. There are no relative imports today, but Ruff doesn't ban them
  (no `TID252`).
- **A lease that runs out stops counting only when recovery runs.** `heartbeat` checks
  only the hard deadline, and `finish` checks neither. Fencing still prevents a double
  finish, so this is a "decide it on purpose" item, not a bug.

### 6. Documentation outweighs what it documents (medium)

- **Volume:** `main` holds about **180,000 words of Markdown** and about 176,000 words of
  Python. ADR-0020 has 27,751 words, ADR-0021 33,064, and ADR-0022 (v0.7) 37,046. An ADR is
  meant to be a page or two.
- **AGENTS.md** grew from about 800 to 2,420 words in two days. §5 alone has 1,633 words of
  prose invariants. Each new agent session reads all of it first, and the review just
  described is what keeps those invariants true, not the prose.
- **Stale status:** the README's status line still says "`v0.1.0`, Sprint 001 Genesis".
  The last devlog is dated Nov 26 (the v0.7 branch adds Nov 27).

## Recommendations, in order

1. **Run the real-model trial before anything else** (ADR-0022, decision 6). Use Ollama on
   the laptop (`ollama pull qwen3:8b`, `VANTHOR_PROVIDER=ollama`), then Anthropic under a
   `vanthor budget` of a few dollars. Start with `vanthor run` and the calculator, then one
   delegated tree. Fix 1a to 1c first, or the trial will mostly measure them. Each is a
   small change.
2. **Hold PR #90 (v0.7) as a draft until the trial is done.** Merging it is the founder's
   call. Still, merging a coding agent before its foundation has met a model makes every
   later fix touch more code.
3. **Fix the five sprint-1 bugs** (#35, #36, #38, #39, plus 1d and 1e). Each is small and
   has a stated acceptance test.
4. **Cut the decision backlog.** Take the bolded decisions across ADRs 0020 to 0022 (about
   15), decide them in one sitting, and mark everything else "accepted as built" in bulk.
   From then on, a slice that needs a new founder decision waits for it.
5. **Keep CI green:** raise the Linux timeout, and land the month-boundary test fix on
   `main` too.
6. **Refactor where the risk is, smallest first:** turn on Ruff `TID252`; name the shared
   status sets and one `may_delegate`; extract one `_end_claim` that `finish` and
   `recover_expired` both use; drop the write-path version branches; break up `finish` and
   `_work`. Moving orchestration out of `cli/worker.py` into `agents/` needs an ADR.
7. **Put the docs on a diet:** cap new ADRs at about 2,000 words, keep one decision tracker
   (a table: number, question, status, date) instead of lists inside each ADR, move §5's
   invariants into test docstrings with a one-line index in AGENTS.md, and update the
   README status.
8. **Close out v0.1:** finish VAN-030 (#32), tag `v0.1.0`, and decide whether VAN-003 (the
   board) is still wanted.
