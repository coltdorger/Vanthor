# v0.13–v1.0 — voice, home and reliability

[Roadmap](../../ROADMAP.md) · Use the [control center and workflow services](03-control-and-automation.md).
Prototype on private fixtures. Keep the CLI and local assistant useful with
every device integration turned off.

## v0.13 — voice and mobile

| Item | Deliverable | Acceptance |
| --- | --- | --- |
| V1 · M | Explicit push-to-talk with visible recording state, local transcription and cancel. Discard raw audio by default. | A cancelled or ambiguous utterance creates no task. Offline speech tests use consented or synthetic samples. |
| V2 · M | Local speech output for selected answers with an interrupt control and a private-output preference. | Muting or disconnecting the selected device stops playback. Private text never falls back to a shared speaker. |
| V3 · L | Threat model and prototype for one paired client. Use authenticated, encrypted transport and limited, revocable sessions. | A revoked device, expired session and wrong workspace receive no conversation content. Pairing and recovery require an authenticated owner. |
| V4 · M | Resume a selected conversation at its current revision. Sync only approved data. Handle offline messages and concurrent edits explicitly. | Two devices submit against one revision. Preserve both drafts, resolve the conflict visibly and execute no duplicate tool effect. |

Speech identifies what someone said. It does not establish who authorized
an action. Keep consequential confirmations on the existing authenticated
path. Defer wake words, always-on microphones, internet-facing endpoints,
speaker identification and unattended voice approvals.

The assistant is called Winston. When wake words are taken up, start from
[ADR-0025, section 14.7](../decisions/0025-v09-plan-home-assistant.md#147-wake-words-hey-winston-and-winston):
"Hey Winston" first, and "Winston" alone only after a week's false-wake test.
Before any shared-room microphone, he must tell voices apart or give no
private answers.

## v0.14 — Home Assistant

Use [ADR-0025](../decisions/0025-v09-plan-home-assistant.md) as a source of
scenarios. Home Assistant owns device drivers, availability, automation and
safety limits. VANTHOR interprets a request, checks authorization and presents
the outcome. Never give a model a general-purpose service-call tool.

| Item | Deliverable | Abuse and failure tests |
| --- | --- | --- |
| H1 · S | Simulated household with two rooms, two identities, a private note and a shared display. | Unknown identity sees only explicitly public status. A shared display never reveals personal tasks, expenses or approvals. |
| H2 · M | Read-only adapter for an allowlist of entities, units, timestamps and availability. | Stale readings are labeled. Unknown entities, hostile device names and a disconnected hub never trigger actions. |
| H3 · M | Preview a single reversible light change including room, current state, target, expiry and identity. Require explicit confirmation. | Deny wrong room, changed state, expired authorization and replay. Re-read actual state after a timeout before considering any retry. |
| H4 · S | Provide a global disable switch and a local activity report. | Disable during a pending request and revoke the integration. Manual controls work independently. No command runs when connectivity returns. |

Run the full sequence against a simulator first. A live test needs separate
permission, a selected low-risk device and a person present. Keep entry,
security, life-safety systems and high-impact appliances outside the action
allowlist. Defer shared shopping lists, inventory, appliance reminders, energy
analysis, environmental alerts, personalized routines and room-specific voice
until household privacy and identity tests pass.

## v1.0 — prove useful supervised operation

- **O1 · Recovery.** Restore SQLite, the vault and workflow definitions from a
  consistent backup on a clean machine. Rebuild derived indexes. Reject stale
  approvals and reconcile unfinished effects before resuming. Document the
  recovery time, any data gap and the rollback procedure.
- **O2 · Operations.** Exercise an offline model, unavailable provider,
  expired credentials, full disk, unavailable vault and stopped worker. Each
  produces an actionable status and bounded retries. Track queue age, failed
  effects, latency, cost and missing audit delivery without raw private data.
- **O3 · Evaluations.** Replay the versioned routing, retrieval, permission,
  cancellation and isolation suites on supported platforms. Measure against
  predeclared targets. Publish the tested versions, known limitations and
  independent review, including failures and skipped cases.
- **O4 · Continuity.** Start from a months-old synthetic project, reconstruct
  a decision from retained sources, plan the next task and complete one
  supervised workflow. Verify that a corrected fact stays corrected after
  restart and that a forgotten fact stays absent after re-indexing.
- **O5 · Release.** Exercise upgrade and rollback, document configuration,
  install and uninstall, obtain independent security review and resolve
  release-blocking findings. Name an owner for every residual limitation.

### Improvement loop

A repeated failure may produce a proposed issue with sanitized evidence,
a reproducible test and an estimated impact. A correction may produce a
preference proposal with provenance, expiration and undo. Measure proposed
changes against the previous configuration. Require independent review and
human acceptance before changing tools, code, prompts, permissions or routing.
Keep automatic self-modification and silent permission expansion out of scope.
