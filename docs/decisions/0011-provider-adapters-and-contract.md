# ADR-0011: Provider adapters and the provider contract

- **Date:** 2026-11-25
- **Status:** Accepted
- **Deciders:** claude, under the founder's delegation for the v0.2 milestone. Merging the pull
  request that introduces this ADR is the founder's confirmation.

## Context

ADR-0004 gave VANTHOR its own conversation types and a `ModelProvider` protocol, and promised that
"adding a provider = one adapter + passing a shared contract test suite". v0.1 shipped only mocks,
so several questions were never forced:

- What exactly must an adapter do, beyond "return a `ModelResponse`"?
- When a call fails, who decides whether it's worth retrying, and on what basis?
- Ollama doesn't give tool calls an ID, but `ToolCall.id` is required and the runtime uses it for
  duplicate protection. Who invents the ID?
- A model can answer with HTTP 200 and still send garbage. Is that the same kind of failure as a
  refused connection?

The first real adapter (Ollama) needs answers, and the answers have to hold for Anthropic and
OpenAI too. If each adapter improvises, the v0.2 release gate ("the same workflow through several
providers with no change to the core runtime") is only true by luck.

Constraints: Pydantic is the only runtime dependency, the gateway must not import the runtime, and
model output is untrusted (AGENTS.md §2).

## Decision

### 1. The contract is executable

The contract is `tests/contract/test_provider_contract.py`. Every test in it runs once for each
provider, and an adapter is finished when it passes the file unchanged. This document explains the
rules. The test file is what enforces them.

A test can't know how to make a given provider *produce* a tool call or a 429. So each provider has
a small **driver** (`tests/contract/drivers.py`) that scripts its backend: the mocks are scripted in
Python, and Ollama is scripted by queueing wire-format JSON on a fake HTTP server bound to
`127.0.0.1`. A driver also declares which failure cases its backend can simulate, and only those
(driver, case) pairs are generated, so nothing is reported as "skipped".

### 2. Mapping: adapters translate at the edge, in both directions

| VANTHOR | Adapter's job |
|---|---|
| `ModelRequest.system` + `messages` | Encode to the provider's message list. One `Role.TOOL` message may become several provider messages (Ollama wants one per result) |
| `ToolSpec` | Encode to the provider's tool/function declaration. `input_schema` is passed through as JSON Schema |
| `ToolCall.arguments` | Always a `dict`. If a provider sends a JSON *string*, the adapter parses it. Anything that isn't an object is a malformed response |
| `StopReason` | Derived from what the response *contains* first, and the provider's label second. Tool calls present means `TOOL_USE`, whatever the label says (Ollama says `stop`) |
| `Usage` | Provider token counts. A missing or nonsensical count becomes `0`, because losing an answer over bookkeeping would be worse |
| `ToolResult.is_error` | Sent if the provider has a field for it. Otherwise the content carries the error (the runtime's error results are already self-describing JSON) |

Nothing provider-shaped crosses the adapter boundary: no SDK objects, no raw dictionaries.

### 3. Two kinds of failure, two exception types

| What happened | Adapter raises | Retryable |
|---|---|---|
| Timeout, connection refused or reset, DNS failure, truncated body | `ProviderError` | yes |
| HTTP 408, 425, 429, 5xx | `ProviderError` | yes |
| Other HTTP 4xx (bad request, auth, unknown model), unexpected 3xx | `ProviderError` | no |
| TLS certificate verification failure | `ProviderError` | no |
| A bug inside the adapter (any unexpected exception) | `ProviderError` | no |
| Success status, but the body isn't JSON, is the wrong shape, is over the size cap, or has an unknown stop reason or a malformed tool call | `InvalidModelResponse` | n/a |

The dividing question for `retryable` is **"could the identical request succeed a moment later?"**
A rate limit or a model still loading: yes. A wrong API key or a model that isn't installed: no,
and retrying would only delay the message the user needs to see.

Adapters **classify** failures. They never retry and never sleep. The retry budget
(`max_provider_retries`) stays in the runtime (ADR-0004), where it's bounded by the execution
timeout and visible as `model.retry` events. Hiding a retry loop inside an adapter would multiply
the two budgets and hide the attempts from the event log.

`is_retryable_status()` in `gateway/adapter_support.py` is the single definition of the status
rule, so adapters can't drift apart on it.

### 4. Adapters never leak raw exceptions

`complete()` may raise only `ProviderError` or `InvalidModelResponse`. Each adapter maps the
failures it knows about precisely and ends with a catch-all that turns anything else into a
non-retryable `ProviderError` naming the exception type.

Error messages are built by the adapter, not copied from the provider. Provider-supplied text (such
as Ollama's `error` string) is included only after `clip_detail()` strips control characters and
bounds its length, because these messages go into events and logs, and a newline in one could
forge a log line.

### 5. Tool-call IDs are generated in the adapter when the provider has none

`ToolCall.id` is required, so an ID has to exist before a `ToolCall` can be constructed at all.
That puts the decision in the adapter. `new_tool_call_id()` returns `call_` plus 24 random hex
characters.

- **Random, not a counter.** The runtime runs each ID at most once per execution. A per-instance
  counter repeats after a restart or when a resumed session (v0.3) meets a fresh adapter, and a
  repeat would be silently rejected as `duplicate_tool_call`.
- **A provider's own ID is kept** when it's a usable string that hasn't already appeared in the
  same response, because providers that have IDs match results to calls by them. A missing, empty,
  oversized or repeated ID is replaced.
- The generator is injectable (`id_factory`), so tests can be deterministic.

### 6. Timeouts and resource bounds

Every adapter takes a per-call timeout (`VANTHOR_PROVIDER_TIMEOUT_SECONDS`, default 60) and never
makes an unbounded network call. This is separate from the execution-wide `timeout_seconds`. The
runtime's timeout cancels the *await*, but Python can't cancel a blocking call in a worker thread,
so the socket's own timeout is the only thing that actually frees the thread.

The Ollama adapter also bounds the total read time (a server trickling one byte at a time can't
hold a thread past the deadline) and the response size (4 MiB by default).

### 7. The Ollama adapter uses only the standard library

`gateway/ollama.py` calls `POST /api/chat` (non-streaming) with `urllib`, inside
`asyncio.to_thread`. It builds its own `OpenerDirector` with only the HTTP and HTTPS handlers:

- **No redirects.** A 3xx is a non-retryable error rather than a silent hop to another host.
- **No proxies.** Prompts go directly to the configured base URL, and a stray `HTTP_PROXY`
  variable can't reroute them.
- **No `file:`, `ftp:` or `data:` handlers**, and the base URL is validated to be `http`/`https`
  with a host and no embedded credentials. `Settings` runs the same validation at startup.

JSON is parsed strictly: `NaN`/`Infinity` are rejected, and a nesting bomb becomes
`InvalidModelResponse` instead of a `RecursionError`.

### 8. Provider selection is configuration, outside the runtime

`gateway/factory.py` maps a `ProviderConfig` to a provider. `Settings` gains `provider`
(`mock` | `ollama`), `model`, `ollama_base_url` and `provider_timeout_seconds`, and the CLI gains
`--provider` and `--model`. The default stays `mock`. A real provider has no default model: a
guessed name would fail later as a confusing "model not found", so the user is asked to choose.

`runtime/agent.py` is not modified by any of this.

## Alternatives considered

| Option | Why not |
|---|---|
| `httpx` or the `ollama` package for the Ollama adapter | A new runtime dependency for one POST request. `urllib` is enough, and writing the error mapping by hand is the part worth understanding. Revisit when streaming needs a real async client |
| Patch `urlopen` in tests instead of running a fake server | A patch can't faithfully produce timeouts, refused connections, redirects or oversized bodies, which are exactly what the adapter must get right |
| Generate missing tool-call IDs in the runtime | The runtime would need to know which providers lack IDs, and `ToolCall` would need an optional ID that every consumer must then handle |
| Deterministic IDs (a counter, or a hash of name and arguments) | A counter repeats across restarts. A hash makes two identical calls collide, and the second would be rejected as a duplicate |
| One `ProviderError` for everything, including malformed responses | "The provider is down" and "the model answered with garbage" need different handling, and the error hierarchy already separates them |
| Retry with backoff inside adapters | Two retry budgets that multiply, invisible to the event log, and not bounded by the execution's limits |
| Follow redirects and honor environment proxies (the `urllib` defaults) | Both let something other than the configured base URL receive the prompt. If a proxy is ever needed it should be an explicit setting |
| Contract tests as a base class each adapter's test file inherits | Works, but the list of providers ends up spread over several files. One `DRIVERS` tuple shows at a glance what is covered |

## Consequences

- Adding Anthropic or OpenAI is: write the adapter, write a driver, append it to `DRIVERS`. The
  SDK-based adapters can point their SDK's base URL at the same fake HTTP server.
- The contract can grow. A new rule (streaming, for instance) is one new test that every provider
  must then pass.
- The fake Ollama server reflects the documented `/api/chat` format. It can't catch a difference
  between the documentation and a real Ollama release, so a manual smoke test against a real
  server is still needed before v0.2 ships.
- `urllib` in a thread means a timed-out call keeps its thread until the socket timeout fires.
  That's acceptable for one call at a time, and it's a reason to move to an async client when
  streaming lands.
- Token counts of `0` from a provider that omits them make `max_total_tokens` lenient for that
  call. Cost tracking (later in v0.2) should treat `0` as "unknown".
- **Known gap, deliberately left for a follow-up.** `runtime/agent.py` catches `ProviderError`
  specifically and everything else generically, so an adapter-raised `InvalidModelResponse` ends
  the run as `failed` (correct) but with the code `provider_error` instead of
  `invalid_model_response` (imprecise). The fix is a three-line `except InvalidModelResponse`
  clause in the runtime. It isn't made here so that this change demonstrates the release gate with
  the runtime byte-for-byte unmodified. The contract test accepts either code.
  *Update, same day:* closed by the follow-up change. The runtime now reports
  `invalid_model_response`, and the contract test requires it.

## Security implications

- Model output stays untrusted through the adapter: tool-call names and arguments are only checked
  for *shape* here. The tool registry and the permission policy still decide what may run.
- A provider-supplied tool-call ID can't cause a tool to be skipped or run twice. Duplicates within
  a response are replaced, and the runtime's per-execution duplicate check is unchanged.
- The base URL is the only place this adapter sends data. Restricting schemes, refusing redirects
  and ignoring proxies keeps a configuration typo or a hostile server from turning a model call
  into a file read or a request to a third host.
- Size and time caps bound the resources a misbehaving server can consume.
- No credentials are involved for local Ollama. Base URLs with embedded credentials are rejected so
  they can't end up in logs.

## Amendments

### 2026-11-25: review hardening

- **Transport.** Section 7 describes `urllib` inside `asyncio.to_thread`. The adapter now uses
  `http.client` directly, in a daemon worker thread, and ends a call from the caller's side by
  shutting the socket down. The properties section 7 lists (no redirects, no proxies, `http` and
  `https` only, size and time caps) are unchanged. The consequence "a timed-out call keeps its
  thread until the socket timeout fires" no longer holds. See ADR-0013 section 9 for the reasons.
- **Error classification has a second flag.** Besides `retryable`, an adapter sets
  `ProviderError(unmetered=True)` when the request went out and the answer was lost (a read
  timeout, a connection cut after sending). The runtime then counts the call as "cost unknown"
  instead of free (ADR-0012 section 3). The contract suite checks both flags, and only for
  drivers that produce real transport failures: a driver that scripts a ready-made
  `ProviderError` chooses the flags itself, so it sets `failures_are_scripted` and is left out of
  the classification test.
- **Token counts.** A missing or nonsensical count still becomes `0`. A count above
  `MAX_TOKEN_COUNT` rejects the response as an `InvalidModelResponse`.
- **Model name.** `ModelResponse.model` is the model the adapter was asked for, not a name from
  the server's reply (ADR-0012 section 1).
