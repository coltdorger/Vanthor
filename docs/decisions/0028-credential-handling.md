# ADR-0028 — Credentials in prompts, sessions and event files

Accepted by the founder for Phase 1, B04, on 2026-12-14.
This updates ADR-0013 on streaming, ADR-0016 on sessions and ADR-0020
on retained events.

## Why

The Phase 0 probe found a synthetic credential in both the session title
and the first message. Cleaning individual stream fragments also left a
credential recoverable by joining consecutive events.

## Decision

Reject a prompt containing a known credential before dispatch. Rejecting
the input lets the person choose what to send. Silently editing it could
change the requested action. Apply the check with saving on or off and
before chat retrieval or embedding. For a directly queued, scheduled or
triggered objective, check before accepting it and check the queued task
again in the worker. Credentials can become known while work waits.

Use the existing workspace credential sources and `security.secrets.redactor`.
These include mapped plugin values, reserved provider variables, harness
tokens and endpoint keys available to that command. The existing minimum
length is eight characters. Only a run that resolved a provider key from
`.env` has that key for redaction. A session listing does not load arbitrary
provider credentials from disk.

Clean copies of messages before saving and before reuse. Clean nested tool
arguments and results as well as assistant text. Mask retrieved excerpts
before fitting them to the context budget. Clean titles before shortening
them. Mask known values in session reads and memory exports, including
values recognized only after the original write. Old files and database
rows are left intact. These checks protect the CLI paths. An embedded
caller must provide the cleaning function to the runtime and store.

Keep the live text stream for the person at the terminal. JSONL files
keep delta event order and iteration metadata and omit the text entirely.
Per-fragment matching cannot recognize an arbitrary split. Buffering the
whole stream would add memory cost and leave interrupted streams ambiguous.
The cleaned completion event records the answer when a run succeeds.
The background database log continues to omit deltas altogether.

## Limits

This is exact-value matching with the encodings supported by the existing
redactor. It cannot identify an unknown credential, reconstruct fragments
across unrelated records, or erase prior copies. The terminal, process
arguments, shell history, redirected output, backups and original knowledge
documents remain sensitive. Rotate exposed credentials. The operator must
still decide which existing copies to remove.

## Amendment, 2026-12-21 (review finding S3): a Forge requirement is typed text too

The decision names the objective that is queued, scheduled or triggered. A
Forge assignment's title and requirement are the same kind of text: a
person types them, they are stored, and a stage's task sends them to a
model. They were left out, so a requirement was stored, printed for
approval and approved before the worker's second look refused it.
`forge assign create` now checks both before anything is stored, with the
same sources and the same limits. The worker's look stays, for the reason
above: credentials can become known while work waits.

