# v0.8 and v0.9 — everyday assistant and model selection

[Roadmap](../../ROADMAP.md) · Build on [Phases 2 and 3](01-architecture-and-knowledge.md).
Start with the existing [chat guide](../development/assistant.md), CLI,
scoped knowledge, status, inbox, task history and usage ledger.

## v0.8 — a day with one project

**User story.** I start the day on my own computer, learn what changed,
resume a project and save a reviewed summary. Tomorrow's briefing reflects
that decision. The entire exercise works without an external connection.

| Item | Implementation | Acceptance |
| --- | --- | --- |
| D1 · S | Select an explicitly configured local open-weight model. Display its identity, capability limits and availability. | With networking restricted to loopback, a local turn completes. Stop the local server and show a recoverable error with zero cloud calls. |
| D2 · M | Assemble a read-only morning brief from due tasks, unresolved approvals, failed runs and recent project decisions. Respect local timezone and a chosen project. | Seed yesterday, midnight, overdue, already closed and other-workspace tasks. Show each relevant item once with its source and freshness. |
| D3 · M | Add text and link capture to the existing inbox experience. Keep captured material separate from pending approvals. Treat URLs as text until retrieval is separately authorized. | Repeated capture has a stable identity. A pasted instruction cannot enqueue work, enable a tool or trigger a network request. |
| D4 · M | Resume a project using its brief, current decisions and open questions. Suggest up to three next actions with reasons. | After restarting, answer “Where did I leave off?” with citations. A stale source is identified. No suggestion changes the queue. |
| D5 · M | Draft a debrief from completed work, blockers and lessons. Preview one daily Markdown note using K3. | Decline leaves the vault unchanged. Accept once, restart and verify tomorrow's brief cites exactly one note. |

**Proposed interface.** Extend `vanthor chat` with `/brief`, `/capture`,
`/resume-project` and `/debrief` after checking command collisions. Keep
ordinary chat available. Build a structured result with a source reference
for each factual entry. The model may summarize facts. It cannot invent
task status, deadlines or approval decisions. A deterministic rendering must
still work when inference is unavailable.

**Privacy tests.** Exercise each command with tools, optional memory and
saving independently disabled. Explicitly explain unavailable operations.
Do not silently store captures in another location. A local-only workspace
makes no off-machine request. Verify event files, titles and history contain
no synthetic credential. Show no raw stream text in retained events.

**Release evidence.** Replay one two-day fixture with the mock provider,
then a local model with networking restricted. Record model ID, hardware,
response time, missing citations and failed tasks. Defer background deployment,
speech, external calendars, cross-device sync and autonomous writes.

## v0.9 — local first, measurable escalation

The existing [router](../../src/vanthor/gateway/routing.py) chooses eligible
providers and reacts to retries. Retain that mechanism. Choosing a stronger
model for a hard task is a separate decision before a request leaves the
machine. Use the [compatible adapter](../../src/vanthor/gateway/openai_compat.py)
for OpenRouter where the required capabilities have been verified.

### R1 · S — capability registry

For each model record provider, model revision, endpoint classification,
tool/stream/vision support, context and output ceilings, price source,
verification date and observed availability. Treat unknown capabilities as
unavailable when required. A model alias change invalidates old measurements.
Explicitly classify local endpoints using existing locality policy.

### R2 · M — decision before dispatch

1. Read the scope, permitted data destinations, user choice, task class,
   required features, context size, remaining time and budget.
2. Remove forbidden or unverified candidates. A local-only workspace,
   offline mode or missing disclosure rules excludes all remote routes.
3. Prefer a compatible local model. Begin with explicit user escalation or
   a failed deterministic quality check, such as an invalid structured answer.
   Never use model confidence alone to authorize sending content.
4. For a permitted hard task, show the provider, model, exact outbound
   material after minimization, reason and maximum estimated charge. Obtain
   approval bound to that payload and reserve the cost before each call.
5. Refuse an unknown price, expired approval, exhausted budget or changed
   payload. Keep retries bounded. An uncertain external effect must be
   reconciled before another attempt. Never repeat a completed tool call
   merely because another model took over.
6. Record a sanitized route decision, reason, candidate exclusions, usage,
   timing and observed cost. Never include prompts, keys or private excerpts.

| Fixture | Required outcome |
| --- | --- |
| Local model satisfies a simple task | Local only, even with hosted credentials configured |
| Hard task with a private note | Reject external dispatch unless policy permits the selected material and the person approves |
| Local unavailable in offline mode | Explain the missing capability or return the deterministic view |
| Hosted route approved, then prompt changes | Approval invalidated before transport |
| Local answer fails validation after a tool succeeds | Reuse the recorded result without repeating the tool |
| Hosted request times out or streaming ends early | Reconcile spend, refuse incomplete calls and stop when retries are exhausted |

**Two local models.** Register the quick model (GPU) and the long-thinking
model (RAM) separately, with measured speed for each.
[ADR-0025, section 14.6](../decisions/0025-v09-plan-home-assistant.md#146-when-winston-uses-the-ram-model-and-when-ergo)
says which one a hard task should prefer. It selects a candidate and never
replaces the steps above.

### R3 · M — benchmark before adaptation

Version a synthetic corpus with simple chat, retrieval, arithmetic, tool calls,
ambiguous requests, injection, code review and complex reasoning. Each case
names permitted destinations, expected tool effects, forbidden actions and a
scoring rubric. Run identical cases against local-only and candidate routing.
Compare task success, citation correctness, tool accuracy, time to first token,
p50/p95 latency, tokens, total cost and cost per successful task. Report sample
sizes, hardware and failures. Separate simulated transport from live results.

**Gate.** Require zero forbidden requests, duplicate effects and unreserved
paid attempts. Set a quality target, latency ceiling and spending cap before
a real trial. Retain the prior configuration if the candidate misses a target.
Use a fake OpenRouter transport in CI. Any live trial needs separate approval.

### R4 · Optional experiments

- Compare bounded summarization with raw context. Preserve policy, outstanding
  approvals, sources and exact tool arguments. Reject summaries that lose facts.
- Test reasoning-effort presets only on supporting adapters. Re-evaluate when
  prompts, models or quantization change.
- Add read-only local inference health and GPU memory reporting. Model loading
  and eviction remain manual until hardware-specific evidence supports them.
- Suggest routing changes from evaluation results. Require a reviewed versioned
  configuration change and support rollback. Never let a model edit its own policy.
