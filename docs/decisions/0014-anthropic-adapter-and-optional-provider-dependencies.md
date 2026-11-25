# ADR-0014: The Anthropic adapter and optional provider dependencies

- **Date:** 2026-11-25
- **Status:** Accepted
- **Deciders:** the founder approved adding the Anthropic Python SDK as an optional dependency.
  claude made the remaining decisions under the founder's delegation for the v0.2 milestone.
  Merging the pull request that introduces this ADR is the founder's confirmation. The points the
  founder should look at first are listed under "Decisions to confirm".

## Context

v0.2 ("Intelligence gateway") needs a hosted provider. Until now VANTHOR could talk to a mock and
to a local Ollama server, and both adapters use only the standard library. A hosted provider
raises four things neither of them did:

- **A dependency.** Pydantic has been the only runtime dependency. AGENTS.md allows a provider SDK
  inside a `gateway/` adapter, and adding one still needs the founder's approval, which was given
  for this adapter.
- **A credential.** Ollama has none. A hosted API has a key that is worth money to whoever reads
  it, and the harness writes structured events and error messages all day.
- **A second opinion about retries.** The SDK retries failed requests itself, by default. The
  runtime already has a retry budget (ADR-0004, ADR-0012).
- **A richer response.** The Messages API has stop reasons and content blocks that VANTHOR's types
  have no word for yet (a refusal, a paused turn, reasoning blocks).

Constraints: the gateway must not import the runtime, model output is untrusted, adapters classify
failures and never retry (ADR-0011), and no API key is available while this is written, so
everything has to be testable offline.

## Decision

### 1. The SDK is an optional extra, and only one module may import it

`pyproject.toml` declares `[project.optional-dependencies] anthropic = ["anthropic>=2.8.0,<2.9"]`.
`uv sync` for development installs it (the dev group asks for `vanthor[anthropic]`), and a user
who wants the provider runs `uv sync --extra anthropic`.

- **Why optional?** Someone who runs VANTHOR with a local model should not have to install a
  vendor's SDK and the eleven packages it brings. With the next hosted adapter the argument
  doubles. The base install stays "Pydantic and nothing else", which is also the smallest thing to
  audit.
- **Why the SDK at all, when the Ollama adapter uses `urllib`?** Ollama's API is one unversioned
  endpoint on localhost. The Messages API has authentication, versioned request and response
  shapes, typed errors and a server-sent-event stream. The SDK is maintained by the provider and
  tracks those. Writing them by hand would be the larger and riskier amount of code, and CLAUDE.md
  already named the plain SDK as the way to do this.
- **Why that version range?** 2.8.0 was the newest release at least two weeks old on the day this
  was written. Waiting two weeks is a cheap defence against a freshly compromised or simply broken
  release. The range is one minor version wide on purpose: the SDK releases every few days, the
  adapter's tests depend on how the SDK parses things, and an upgrade should arrive as a pull
  request that runs the contract suite (Dependabot opens those monthly) rather than as a side
  effect of `uv lock`.

`gateway/anthropic.py` is the only module that may contain `import anthropic`, and it imports the
SDK inside functions, never at module level. So:

- `import vanthor` and `import vanthor.gateway` work without the extra. The adapter module itself
  is importable too, which is why the factory and the settings can use its constants.
- Selecting the provider without the SDK raises a `ConfigurationError` that says how to install
  it. The CLI turns that into exit code 2 before anything runs.
- `tests/security/` enforces the layering by reading the source: no other module imports the SDK,
  no module imports the SDK's HTTP library directly, and the adapter has no module-level SDK
  import. CI has a `base-install` job that installs VANTHOR without extras, checks the SDK is
  really absent, and runs the demo.

The Claude Agent SDK is a different package and remains forbidden (ADR-0001). VANTHOR uses the
Messages API as a model endpoint. The loop, the tools and the policy stay its own.

### 2. `max_retries=0`: the runtime's retry budget stays the only one

The SDK's client retries connection errors, timeouts, 408, 409, 429 and 5xx twice by default, with
backoff. The adapter constructs it with `max_retries=0`.

ADR-0011 rejected retry loops inside adapters, and ADR-0012 tied the router's fallback to the
runtime's attempt number, both for the same reason: two budgets multiply. With the SDK default,
`VANTHOR_MAX_PROVIDER_RETRIES=1` would mean up to six requests instead of two. The extra four
would not appear as `model.retry` events, would not move to the next route, and would each wait
out their own timeout, so the event log would under-report what happened and what it cost.

With retries off, a 429 or a 529 comes back to the runtime after one request, classified as
retryable, and the runtime decides. A test queues a good reply behind a failure and checks that
the server saw exactly one request.

The cost is that the SDK's backoff and its handling of the `retry-after` header are not used. The
runtime retries immediately. A backoff belongs in the runtime, where it would apply to every
provider, and is noted as a follow-up.

### 3. The API key: one variable, held as a secret, never repeated

- **Where it comes from.** `ANTHROPIC_API_KEY`, and only that. There is no `VANTHOR_`-prefixed
  alias. It is the name the provider's own tools and documentation use, `.env.example` already
  reserved it, and one name means one place to set and one place to rotate. The adapter passes the
  key to the SDK explicitly, which also stops the SDK from searching the environment for other
  credentials (auth tokens, stored profiles). What VANTHOR authenticates with is exactly what its
  configuration says.
- **How it is held.** As a Pydantic `SecretStr` in `Settings`, in `ProviderConfig` and inside the
  provider. Printing or serializing any of them shows asterisks. It has no default.
- **Where it may appear.** In the `Authorization` header of requests to the configured base URL.
  Nowhere else: not in an event, an error message, a log line or a `repr`.
- **Two ways it could leak anyway, and what is done about them.**
  1. *The API echoes it.* Error messages quote a clipped piece of what the provider said. Every
     piece of provider text is first passed through a scrubber that replaces the key with
     `[redacted]`. Scrubbing happens before clipping, so a cut can't leave half a key behind.
  2. *The exception chain.* An SDK exception references the request, and the request has the
     header. `raise ProviderError(...) from sdk_error` would attach that to every provider error,
     where a traceback with locals or an error reporter could print it. So the adapter builds its
     own error and raises it *after* the `except` block has ended. The result has no `__cause__`
     and no `__context__`. The price is a shorter traceback, and the message names the status,
     the error type or the exception class instead.
- **The base URL.** `VANTHOR_ANTHROPIC_BASE_URL` exists for tests and gateways. It must be
  `https://`, except for a loopback host, because every request carries the key and plain HTTP
  to anywhere else would send it in the clear.

`tests/security/test_provider_credentials.py` runs the runtime against a fake API that sends the
key back in every place it could (an error body, a stream error, a stop reason, a block type, an
event name) and searches every event, the execution record and every `repr` for the key *or any
12-character piece of it*.

### 4. Requests go to the configured URL only

As for Ollama (ADR-0011): no redirects and no proxy from the environment. A 3xx is a
non-retryable error rather than a hop that carries the key to another host.

This needed more than the obvious setting. The SDK's HTTP client reads the proxy environment
variables itself, even with `trust_env=False`, so the adapter also maps every scheme to "no
proxy". The test that sets `HTTPS_PROXY`, `ANTHROPIC_BASE_URL` and `ANTHROPIC_AUTH_TOKEN` to
decoys failed before that was added.

Other choices in the client:

- **One SDK client per call**, closed when the call ends. An async HTTP client belongs to the
  event loop it was created on, and `run_sync` starts a new loop per run, so a cached client would
  fail on the second run. A model call takes seconds. One more TLS handshake is not what it waits
  on.
- **The timeout bounds the whole call**, not just each read. `VANTHOR_PROVIDER_TIMEOUT_SECONDS`
  is given to the SDK (per read) and also enforced by the adapter around `complete()` and across a
  whole stream, so a server that trickles bytes can't hold a call open (ADR-0011 section 6,
  ADR-0013).
- **`open_telemetry=False`.** The SDK can trace calls. Nothing asked for that, and a tracing
  channel is one more place for prompts to go.
- **No worker thread.** The SDK is async, so cancellation and the execution timeout interrupt a
  call at once. This is the improvement ADR-0013 expected from hosted adapters.

### 5. Mapping

| VANTHOR | Messages API |
|---|---|
| `ModelRequest.system`, and any `Role.SYSTEM` message | The top-level `system` string, joined with blank lines |
| `Role.USER` | A `user` message with string content |
| `Role.ASSISTANT` | An `assistant` message of `text` and `tool_use` blocks. An empty one is skipped (the API rejects it) |
| `Role.TOOL` | One `user` message holding a `tool_result` block per result, with `is_error` |
| `ToolSpec` | `{name, description, input_schema}` |
| `max_output_tokens` | `max_tokens` |
| `Usage.input_tokens` | `input_tokens` plus the cache read and cache creation counts, if present |

Only what is asked for is sent: no sampling parameters, no `tool_choice`, no thinking or caching
options. A test compares the whole request body.

**Stop reasons.** `StopReason` has three values and the API has seven:

| API `stop_reason` | Becomes | Why |
|---|---|---|
| `end_turn` | `END_TURN` | |
| `stop_sequence` | `END_TURN` | VANTHOR sends no stop sequences. If one ever matched, the model stopped where it was told to |
| `tool_use` | `TOOL_USE` | |
| any label, with `tool_use` blocks present | `TOOL_USE` | ADR-0011: what the response contains decides, except for the truncated case below |
| `max_tokens` | `MAX_TOKENS`, **tool calls dropped** | The response was cut off. A call in it may end part way through its arguments |
| `model_context_window_exceeded` | `MAX_TOKENS`, tool calls dropped | Also a cut-off answer. The runtime ends the run as `output_truncated` |
| `refusal` | `ProviderError`, not retryable | See below |
| `pause_turn` | `InvalidModelResponse` | Only happens with server-side tools, which VANTHOR doesn't send |
| missing or unknown | `InvalidModelResponse` | ADR-0011 |

Two of these are real decisions:

- **A truncated response never passes on a tool call.** This is the one place the adapter departs
  from "tool calls present means `TOOL_USE`". The runtime runs the calls of any response that has
  them, including a `MAX_TOKENS` one, and a call whose arguments were cut off is not something the
  model asked for. The same rule holds when streaming: the adapter holds tool-call events back
  until it knows the stop reason, and discards them if the response was truncated. Holding them
  costs nothing, because tool-call fragments are not shown to anyone (ADR-0013 section 4).
- **A refusal is a non-retryable `ProviderError`.** The model declined, with HTTP 200. It isn't
  malformed, so `InvalidModelResponse` would be the wrong word. It isn't transient, so it is not
  retried. And being non-retryable means the router does **not** fall back: a request one model
  declined should not be sent to the next one without anyone deciding that. The run ends as
  `failed` with "anthropic declined the request" and the category, if the API gave one. A proper
  `StopReason.REFUSAL`, which the runtime could report as its own outcome, is a change to the
  core interface and is left for its own decision.

**Content blocks.** `text` blocks are joined. `tool_use` blocks become `ToolCall`s, keeping the
API's ID unless it is unusable or repeated (ADR-0011 section 5). `thinking` and
`redacted_thinking` blocks are dropped (section 7). Any other block type is an
`InvalidModelResponse`: the adapter asked for nothing that would produce one, and failing loudly
is better than silently losing part of an answer.

The SDK builds its response objects without validating them, so a 200 with the wrong shape
arrives as an object with missing fields rather than as an exception. The adapter checks every
field it reads.

**Errors** (ADR-0011 section 3), from the SDK's exception types:

| SDK raises | Becomes | Unmetered? |
|---|---|---|
| `APITimeoutError`, or the adapter's own deadline | `ProviderError`, retryable | yes |
| the connection was never made (refused, DNS, a timeout while connecting) | `ProviderError`, retryable | no |
| the connection broke after the request went out, including the HTTP library's errors while reading a stream, and a stream that ends before `message_stop` | `ProviderError`, retryable | yes |
| ...caused by a TLS certificate failure | `ProviderError`, not retryable | no |
| `APIStatusError` 408, 425, 429, 5xx (including 529 "overloaded") | `ProviderError`, retryable | no |
| `APIStatusError` 400, 401, 403, 404, other 4xx, an unfollowed 3xx | `ProviderError`, not retryable | no |
| any status with the header `x-should-retry: false` | `ProviderError`, not retryable | no |
| an `error` event inside a stream | `ProviderError`, retryable for `overloaded_error`, `api_error`, `rate_limit_error`, `timeout_error` | yes |
| a `refusal` stop reason | `ProviderError`, not retryable | yes |
| `APIResponseValidationError`, a 200 that isn't strict JSON or isn't a stream, a body over the size cap, a token count above `MAX_TOKEN_COUNT` | `InvalidModelResponse` | (the runtime records these itself) |
| anything else | `ProviderError`, not retryable, naming the exception type | no |

**Unmetered** (added when this branch met the review fixes, see the ADR-0012 amendments) answers
one question: may the provider have done billable work whose token counts VANTHOR never received?
The adapter says yes when the request can have gone out and the answer was lost, and no when the
API never got the request or answered with an error status, which is the API saying it did not do
the work. The runtime turns a yes into an unmetered ledger entry, which makes the cost unknown
instead of too low. This matters more here than for a local model, because these calls are paid.
A connection that was never made is told apart by the HTTP library's error type (`ConnectError`,
`ConnectTimeout`, `PoolTimeout`). Anything the adapter cannot place is counted as sent, because
an unknown cost is the safe mistake and an understated one is not.

**The model that is reported is the one that was requested.** `ModelResponse.model` and
`StreamStart.model` carry `request.model`, not the `model` field of the response. Prices are
looked up by that name, so a response that could choose it could choose its own price
(ADR-0012 amendments).

**The non-streaming body is read and parsed by the adapter.** `complete()` asks the SDK for the
raw reply (`with_streaming_response`), reads it under a size cap (4 MiB by default, the same as
Ollama's, checked against `Content-Length` first and then while reading) and parses it with the
strict JSON parser every adapter uses, which rejects `NaN`, `Infinity` and nesting bombs. The SDK
still builds and signs the request, applies the timeout and turns error statuses into its
exception types. Only the 200 body is taken out of its hands, because the SDK would read a body
of any size into memory and its parser accepts `NaN`.

### 6. Streaming uses the SDK's raw events and VANTHOR's accumulator

`stream()` calls `messages.create(stream=True)` and maps each event:

| API event | VANTHOR event |
|---|---|
| `message_start` | `StreamStart(model)`, `StreamUsage(input, output)` |
| `content_block_start` (text) / `text_delta` | `TextDelta` |
| `content_block_start` (tool_use) | `ToolCallStart` (held) |
| `input_json_delta` | `ToolCallArgumentsDelta` (held) |
| `content_block_stop` of a tool call | `ToolCallEnd` (held) |
| `message_delta` | `StreamUsage`, and the stop reason is remembered |
| `message_stop` | the held tool-call events, then `StreamStop` |
| `ping`, thinking and signature deltas | nothing |

The SDK also offers a higher-level streaming helper that assembles the final message itself. It
isn't used. ADR-0013's central rule is that exactly one piece of code, `StreamAccumulator`, turns
a stream into a `ModelResponse`, so that the streamed and the completed response can't drift
apart. A second assembler inside the SDK would be a second opinion about the same bytes. The
contract suite checks that the accumulated stream equals `complete()` for this adapter too.

"Eager" tool-input streaming is left off. It would deliver argument text sooner in exchange for
the API no longer validating it, and nothing in VANTHOR shows argument text before the call is
complete.

A stream that ends without `message_stop` is a cut connection (`ProviderError`, retryable). A
body with no events in it at all is not a stream (`InvalidModelResponse`).

### 7. Not supported yet

| Feature | Today | What it would take |
|---|---|---|
| Extended thinking | Never requested. Reasoning blocks a model returns anyway are dropped, from the response and therefore from the history sent back | `Message` would need to carry opaque provider blocks. On models that reason by default, dropping them costs the model its earlier reasoning on each turn of a tool loop |
| Prompt caching | No `cache_control` is sent. Cache token counts are added to input tokens if they appear | A place in the context builder to mark stable prefixes, and price-table columns for cached input |
| Images and documents | `Message` is text only | Content parts in `core/messages` |
| Server-side tools, citations | Not sent. `pause_turn` and their block types are rejected | A decision about tools VANTHOR doesn't execute itself |
| Refusal as its own outcome | A non-retryable `ProviderError` | `StopReason.REFUSAL` and a runtime state for it |
| Model fallback on refusal | Not requested | Would be a routing decision, see section 5 |
| Other platforms (cloud marketplaces) | Not supported | Their own client classes and credentials |

### 8. No default model

`VANTHOR_MODEL` (or `--model`, or a route's `model`) is required, as for Ollama (ADR-0011 section
8). No model name appears in the source or the tests, which use `test-model`. A hardcoded default
goes stale, and which model to pay for is the operator's decision.

## Alternatives considered

| Option | Why not |
|---|---|
| Make the SDK a required dependency | Every user installs a vendor SDK, including those who only use local models. The base install stops being "Pydantic only" |
| Call the Messages API with `urllib`, like Ollama | Reimplements authentication, the error envelope, API versioning and an SSE parser, and takes on tracking the API's changes by hand |
| An HTTP library of our own choice (`httpx`) plus hand-written API code | Still a new dependency, without the provider maintaining the API layer |
| Keep the SDK's retries and set `max_provider_retries=0` for this provider | A per-provider exception to a global rule. Attempts would vanish from the event log, and the router could no longer fall back between them |
| A wide version range (`>=2.8,<3`) | `uv lock` would pick up any new minor release. The adapter depends on details of SDK parsing that only its tests check |
| An exact pin (`==2.8.0`) | Blocks patch releases, including security fixes, until someone edits the file |
| Read the key in the factory or adapter straight from `os.environ` | `gateway/` would read the environment behind `Settings`' back, and tests would need to patch the environment |
| Accept `VANTHOR_ANTHROPIC_API_KEY` as well | Two names for one secret. Which one wins, and which one did the rotation update? |
| Let the SDK find credentials itself (no explicit key) | It would also accept auth tokens and stored profiles, so what VANTHOR authenticates with would depend on the machine, not the configuration |
| `raise ... from sdk_error` | Keeps the request, and its `Authorization` header, attached to every provider error |
| Honor proxy environment variables | The key and the prompts would go wherever a stray variable points. If a proxy is needed it should be an explicit setting, as ADR-0011 said |
| One long-lived SDK client per provider | Tied to one event loop. Breaks on the second `run_sync` |
| The SDK's streaming helper, or its tool runner | The helper is a second accumulator. The tool runner is an agent loop, which is the thing VANTHOR exists to own (ADR-0001) |
| Map `refusal` to `END_TURN` with the refusal text | A declined request would be reported as a completed run |
| Map `refusal` to a retryable error so the router falls back | Sends content one model declined to another, automatically |
| Run the tool calls of a `max_tokens` response | The last one may be cut off, and its arguments would be whatever was parsed from the fragment |
| Mock the SDK client object in tests | Tests the mock. Request building, error classes and SSE parsing, which are what can break on an SDK upgrade, would not be exercised |

## Consequences

- VANTHOR has its first hosted provider and its first optional dependency. The pattern for the
  next one is set: an extra, one adapter module with lazy imports, a driver in the contract suite,
  an entry in `SDK_OWNERS` in the security test.
- The dev environment and CI now install the SDK and its dependencies (twelve packages). The base
  install is unchanged, and CI proves that on every push.
- The SDK's transitive dependencies were locked at their current versions. Only the SDK itself was
  held to the two-week rule.
- Nothing here has been run against the real API. The fake follows the public API reference and
  the real SDK parses it, so the SDK side is real, but a difference between the reference and the
  service would not be caught. A manual smoke test with a real key is needed before v0.2 ships,
  including a tool call and `--stream`.
- Runs with this provider cost money. `VANTHOR_MAX_COST` and a price table (ADR-0012) are the
  guard, and VANTHOR still ships no prices. A model that isn't in the table makes the cost
  unknown, which with `VANTHOR_MAX_COST` set stops the run.
- A provider may answer with a more specific model name than the one requested. VANTHOR ignores
  it: usage and prices are keyed by the requested name, so the price table needs the name in
  `VANTHOR_MODEL`. If a requested alias is billed as a different model, the table entry for the
  alias is the operator's to keep right.
- Token counts of a refused request, a cut stream or a lost answer are not known. They are
  recorded as unmetered calls, so the run's cost is reported as unknown rather than as a number
  that leaves them out, and a run with `VANTHOR_MAX_COST` set stops there.
- `complete()` reads the 200 body itself instead of letting the SDK parse it. That is a little
  more adapter code and one more SDK interface to depend on (`with_streaming_response`), in
  exchange for a size cap and strict JSON. Streams are bounded by the accumulator and by the
  adapter's cap on held tool-call text.
- Retries happen immediately, without backoff, and ignore `retry-after`. Against a rate limit the
  single default retry will often fail too. A runtime-level backoff would fix this for every
  provider.
- The SDK sends its own headers (its version, the Python version, the operating system and
  architecture) and reads a few environment variables of its own (`ANTHROPIC_LOG` for debug
  logging, `ANTHROPIC_CUSTOM_HEADERS`). VANTHOR sets none of them.

## Decisions to confirm

1. **`ANTHROPIC_API_KEY` is the only name for the key** (section 3), with no `VANTHOR_` alias.
2. **A refusal fails the run and does not fall back to another route** (section 5).
3. **A response cut off by the token limit never runs a tool call** (section 5), even one that
   looks complete.
4. **No environment proxies** (section 4). If the laptop ever needs a proxy to reach the API, that
   becomes an explicit setting.
5. **The version range is one minor wide** (`>=2.8.0,<2.9`), so SDK upgrades arrive as reviewed
   pull requests (section 1).
6. **The SDK is installed in the dev group**, so a plain `uv sync` gives a working development
   environment, and the base install is checked by its own CI job.
7. **Reasoning blocks are dropped** until `Message` can carry them (section 7). On models that
   reason by default this costs quality and tokens in long tool loops, and it should be looked at
   before VANTHOR is used for real work with such a model.

## Security implications

- The API key is the first secret VANTHOR handles. It lives in a `SecretStr`, leaves only in the
  `Authorization` header, is scrubbed from provider text, and is not reachable from the errors the
  adapter raises. `tests/security/` holds all of that in place, with a fake API that echoes the
  key.
- Prompts, tool results and the system prompt leave the machine when this provider is selected.
  That is what a hosted model means, and it is a change from v0.1, where nothing did. The default
  provider is still the mock, and selecting this one takes an explicit setting plus a key.
- Requests go to one host. Redirects are refused, environment proxies are ignored, and a
  non-loopback base URL must be HTTPS, so a typo or a hostile variable can't send the key or the
  prompts elsewhere.
- The model can't influence any of this. The base URL, the key and the timeout are fixed when the
  provider is built, and nothing in a request is read for them.
- Model output stays untrusted through the adapter. Tool calls are checked for shape only, the
  registry and the policy still decide what runs, and a truncated or unfinished call never reaches
  them. Stop reasons, block types and error text from the API are cleaned and bounded before they
  are quoted.
- A new dependency is new supply-chain surface: the SDK and its transitive packages now run in
  the same process as the key when the extra is installed. The lock file pins exact versions and
  hashes, the SDK version was aged two weeks, the range is narrow, and the base install does not
  include any of it.
