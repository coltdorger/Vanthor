# Start here — independent review and implementation handoff

**First assignment for Claude / Fable** · [Copy the prompt](FABLE.md). Review the six repairs. Report findings
before changing code. This is a development role outside the VANTHOR runtime.
The Claude Code coder bridge in VANTHOR must stay disabled.

## Pick the right tree

| Branch or commit | Contents |
| --- | --- |
| [main at ae10478](https://github.com/coltdorger/Vanthor/tree/ae1047858acbe8d7feb1b75804ff63caf2881fb5) | Phase 0 comparison point. Check for newer upstream changes before starting. |
| [codex/roadmap-handoff](https://github.com/coltdorger/Vanthor/tree/codex/roadmap-handoff) | Roadmap, specs, baseline and decision records. The source on this branch predates the repairs. |
| [codex/phase-1-b06](https://github.com/coltdorger/Vanthor/tree/e74b4773950da4d8cf143a450dabeb1d829f8b25) | B01–B06 review target, ending at `e74b477`. [Compare with the baseline](https://github.com/coltdorger/Vanthor/compare/ae10478...e74b477). |

Read [AGENTS.md](../../AGENTS.md), [CLAUDE.md](../../CLAUDE.md), the
[baseline](../development/phase-0-baseline.md#5-defect-register) and the review
branch's [first four](https://github.com/coltdorger/Vanthor/blob/e74b477/docs/devlogs/2026-12-14.md)
and [last two](https://github.com/coltdorger/Vanthor/blob/e74b477/docs/devlogs/2026-12-15.md)
repair logs. Use the rules and security policy of the tree being reviewed.

On a clean checkout, use a new branch of your own. If this workspace already
contains both histories, check ancestry first and preserve local edits.

```bash
git status --short --branch
git fetch origin refs/heads/codex/phase-1-b06:refs/remotes/origin/codex/phase-1-b06 refs/heads/codex/roadmap-handoff:refs/remotes/origin/codex/roadmap-handoff
git merge-base --is-ancestor e74b477 HEAD
# For an isolated review, start from the published fixes.
git switch -c review/phase-1-fable origin/codex/phase-1-b06
git diff --stat ae10478..e74b477
git log --reverse --oneline ae10478..e74b477
git show origin/codex/roadmap-handoff:ROADMAP.md
```

A clean review needs no merge. If implementing later, branch from the reviewed
revision. The two branches share the baseline. Merge the specs once and keep
the newer security guidance when integrating. Never overwrite an existing
worktree to follow an example command.

## Review checklist

Reproduce each risk with synthetic data. Run tests against the actual code
before relying on test names or devlog claims. Inspect changes to assertions
and mocks as carefully as changes to production code.

| Repair | Review target | Evidence to collect |
| --- | --- | --- |
| B01 `8313253` | Ollama responses and accumulated streaming chunks | A length-limited call with valid JSON still dispatches zero tools. A complete call runs once. Check missing finish signals and normal text too. |
| B02 `8c5e9d8` | [Approved stage revision](../decisions/0027-forge-stage-revisions.md) | Change a queued agent, race a claim and retry an old stage. No changed agent runs. An unrelated task still progresses. |
| B03 `6adfec6` | Chat flags, streaming and evaluation | With tools off, prove zero registration, tool dispatch and hand-off. With memory off, withhold retrieval and pending reports without consuming them. |
| B04 `5b18cbd` | [Credentials](../decisions/0028-credential-handling.md) | A known credential never reaches dispatch. Split a synthetic secret across streamed chunks. Inspect stored text, titles, errors, database and event files. |
| B05 `ff215e3` | [Checkout recovery](../decisions/0029-forge-write-recovery.md) | Kill before writing, after truncation and before commit. Reopen twice. Check all paths, immutable rows, audit counts, mixed batches, cancellation and denied push. |
| B06 `e74b477` | [Process restrictions](../decisions/0030-process-isolation.md) | Test worker and foreground paths with both plugin modes and redirected streams. Verify direct and worker coder refusal with the real guard active. No signed-in CLI. |

### Known red tests to investigate first

Two tests failed on both B04 and B05. Reproduce at the review tip.
`tests/security/test_forge_gate.py` bans SQL outside the Forge store while
`tests/security/test_forge_run_gate.py` expects B02's scoped revision lookup.
`tests/integration/test_cli_forge_review.py` expects a revised reviewer to run.
Preserve both security properties. Reject an edited reviewer before dispatch
and demonstrate separately that an unchanged reviewer receives zero tools.
Keep SQL ownership narrow. Do not drop an assertion simply to obtain green CI.

### Remaining Phase 1 work

| ID | Change | Exit test |
| --- | --- | --- |
| B07 · S | Separate Windows and POSIX symbols in plugin child, host and coder launch modules. | Strict native Windows and Linux mypy pass. Exercise cleanup on both platforms without enabling the bridge or broad ignores. |
| B08 · S | Warn when an event sink failed to deliver. | Point the events path at a directory. Report loss in human and machine output, preserve the task result and never replay a tool. |
| B09 · M | Bind forgetting to the reviewed revision and commit the deletion atomically or recoverably. | Append after preview, force reconfirmation, interrupt deletion and verify both primary data and derived views. |
| B10 · L | Reserve before each paid call. Record external effects across attempts. | Exhaust a budget before a retry. Simulate a timeout after the remote action succeeds. Reconcile or require review before retry. |
| B11 · M | Propagate cancellation through publication and thread timeout handling. | Stop after the first file. Prevent later writes, preserve the B05 intent and account for in-flight work. |
| B12 · S | Replace time-based readiness checks and reconcile the capability matrix. | Repeat cancellation on slow startup. Every shipped capability has dated evidence and an owner for gaps. |

After review, address unsafe findings first. B07 is the next numbered fix.
B09 depends on B04, B11 on B05. Keep B06 restrictions through all phases.
IDs in this document are planning references, not GitHub issue numbers.

## Reproducible checks

Use a disposable database, a temporary checkout, synthetic secrets and mock
providers. Keep the personal vault, household devices and real services out
of tests. Run the repository checks from the intended branch.

```bash
uv sync --locked --all-extras
uv run python -m ruff format --check .
uv run python -m ruff check .
uv run python -m mypy
uv run python -m pytest -q tests/integration/test_forge_recovery.py tests/security/test_process_isolation.py
uv run python -m pytest -q
```

On Windows, `python -m mypy --platform linux` is useful for comparison only.
The last native check reported 12 errors across three process modules.
Record the revision, platform, commands, counts, skips and untested paths.
For each review finding give severity, file and line, reproduction, effect,
smallest safe fix and regression test. Separate observations from hypotheses.
Return the review to the owner before moving to implementation.

## Copyable review prompt

> Read AGENTS.md and docs/specs/00-handoff.md from codex/roadmap-handoff.
> Review ae10478..e74b477 on codex/phase-1-b06 independently. Verify B01–B06
> with disposable fixtures and investigate the known red tests. Report only,
> ordered by risk, with file and line evidence, commands, results and remaining
> uncertainty. Do not run paid services, enable the coder, merge or push.
> Recommend the first implementation slice after review.
