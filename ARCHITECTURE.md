# VANTHOR architecture

> Living document. It describes what **exists** and the boundaries it commits to. The decisions
> behind it are in [docs/decisions/](docs/decisions/). Planned subsystems are marked *(planned)*.

## 1. Shape: a modular monolith

VANTHOR is one Python package (`src/vanthor/`), one process and one deployable (ADR-0002). Its
modules have strict boundaries and a one-way dependency graph, so any of them can later be split
into a service without rewriting its callers. We take the cheap parts of microservices (clear
interfaces) and skip the expensive ones (network calls, distributed failure, deployment overhead)
until a real need justifies them.

```text
                 ┌──────────────┐
                 │   cli/       │  user interface (later: api/, dashboard)
                 └──────┬───┬───┘
                        │   └──────► plugins/  manifest, discovery, loading (section 9)
                 ┌──────▼───────┐
                 │ application/ │  builds one turn from what an interface opened (ADR-0032)
                 └──────┬───────┘
                 ┌──────▼───────┐
                 │  runtime/    │  VANTHOR CORE: execution record, state machine, agent loop
                 └──┬──┬──┬──┬──┘
       ┌────────────┘  │  │  └───────────────┐
┌──────▼─────┐ ┌───────▼┐ ┌▼──────────┐ ┌────▼──────────┐
│ context/   │ │gateway/│ │ tools/    │ │ security/     │   + observability/ (events)
│ what model │ │ model  │ │ registry, │ │ default-deny  │   + memory/ (stored sessions)
│ sees       │ │ calls, │ │ execution │ │ policy, appr. │     and project knowledge)
│            │ │ embeds │ │           │ │               │   + config/ (settings)
└──────┬─────┘ └───┬────┘ └────┬──────┘ └───────┬───────┘
       └───────────┴───────────┴────────────────┘
                        │
                 ┌──────▼───────┐
                 │   core/      │  messages, errors: no internal dependencies
                 └──────────────┘
```

**Rule:** imports only flow downward. `gateway/`, `tools/`, `security/` and `memory/` never import
`runtime/`, and `memory/` imports nothing but `core/`. `gateway/` and `memory/` don't import each
other: the embedder that retrieval uses is defined as a protocol in `memory/`, implemented in
`gateway/` and wired together in `cli/`. `plugins/` sits beside the runtime: it imports only
`tools/` and `core/`, and only `cli/` imports it. `application/` sits between the interfaces and
the runtime: nothing below it imports it, and it imports no interface, setting or SQLite adapter.
An interface never puts a run together by itself: it opens the parts and asks `application/`.
That keeps the loop the *only* place where they meet, and keeps each one testable on its own.

## 2. Modules

| Module | Subsystem (FOUNDATION §5.2) | Responsibility | Key types |
|---|---|---|---|
| `core/` | Core | Provider-independent conversation primitives and the error hierarchy | `Message`, `ToolCall`, `ToolResult`, `Usage`, `VanthorError` |
| `gateway/` | Gateway | The provider interface and its adapters, streaming, model routing, and usage and cost accounting. Only adapters may import provider SDKs | `ModelProvider`, `StreamingModelProvider`, `ModelRequest`, `ModelResponse`, `ToolSpec`, `StreamEvent`, `StreamAccumulator`, `OllamaProvider`, `AnthropicProvider`, `BedrockProvider`, `ArithmeticMockProvider`, `ScriptedMockProvider`, `RoutingProvider`, `Route`, `UsageLedger`, `PriceTable`, `CostReport`, `build_provider`, `OllamaEmbedder` |
| `tools/` | Nexus (initial) | Tool definitions, registration, argument validation, timed execution, result normalization | `Tool`, `ToolRegistry`, `RiskLevel`, `calculator_tool` |
| `security/` | Sentinel (initial) | Permission policy (default deny), the per-workspace policy document and its evaluator, the one policy of a run, and human approval. Pure decisions, no I/O | `PermissionPolicy`, `AllowlistPolicy`, `WorkspacePolicy`, `WorkspacePermissionPolicy`, `ExecutionPolicy`, `PluginGrant`, `ToolRule`, `Approver`, `ApprovalResponse`, `DenyingApprover` |
| `plugins/` | Nexus | The plugin manifest, discovery of available plugins, loading the ones a workspace enabled, and the host process their code runs in (section 9) | `PluginManifest`, `PluginCandidate`, `PluginSetup`, `discover`, `load`, `code_digest`, `host_process.load_hosted` |
| `context/` | Memory (initial) | Assembles each model request: system prompt, history, tools, and retrieved knowledge as untrusted reference data. Keeps all of it within a budget | `ContextBuilder`, `ContextBudget`, `fit_to_budget`, `render_reference` |
| `memory/` | Memory (initial) | Durable conversations and project knowledge, isolated by user and workspace: the storage protocols, their SQLite adapters with schema migrations, deterministic chunking, and retrieval (sections 7 and 8). Also workspace policies and the audit log (section 9), and registered agents with their task queue, run history, schedules, triggers and the stored event log of their runs (section 10), and delegations between agents with proposed knowledge and conflicts (section 11) | `Proposal`, `SQLiteProposalStore`, `find_conflicts`, `Delegations`, `DelegationRecord`, `Authority`, `DelegatedResult`, `SQLiteDelegationStore`, `AgentRegistry`, `TaskQueue`, `AgentConfig`, `TaskRecord`, `Claim`, `RunRecord`, `SQLiteAgentStore`, `ScheduleStore`, `ScheduleSpec`, `ScheduleRecord`, `SQLiteScheduleStore`, `TriggerStore`, `TriggerRecord`, `SQLiteTriggerStore`, `RunLog`, `EventRow`, `StoredEvent`, `stored_data`, `SQLiteRunLog`, `AuditLog`, `AuditEntry`, `AuditRecord`, `PolicyStore`, `SQLiteSecurityStore`, `SessionStore`, `Scope`, `SessionRecord`, `StoredMessage`, `SQLiteSessionStore`, `KnowledgeStore`, `DocumentRecord`, `SQLiteKnowledgeStore`, `chunk_text`, `KnowledgeRetriever`, `RetrievedChunk`, `Embedder` |
| `agents/` | Agents (initial) | What one agent can do with another: the `delegate` tool, built for one claimed task (section 11). Imports `memory`, `tools` and `core`, and only `cli` imports it | `delegate_tool`, `DelegateArguments`, `DelegationRefused` |
| `forge/` | Forge (initial) | Engineering assignments (section 12, ADR-0022). `checkout.py` reads which commit a registered checkout is at, from plain files under `.git`, and never runs git. Since slice 2: `files.py` (one file of a checkout, opened without following a link), `tools.py` (the four file tools, built only by `cli/forge_run.py` for one claimed task of one assignment, and only where `VANTHOR_FORGE_RUNS` is set: **off by default**, decision 7 is open), `diff.py` (a unified diff with `difflib`), `changeset.py` (the rows beside the checkout as it is). From 2026-12-11 to 2026-12-15 there was also `coder_process.py`, a second process exception that ran the Claude Code CLI as the coder (ADR-0026). It was switched off by ADR-0030, because nothing confined the process, and then removed: `cli/forge_run.py` still recognizes the provider word `claude_code` and refuses every task of such an agent. The types, the path rules and the store are in `memory/` (`forge.py`, `sqlite_forge.py`), the commands in `cli/forge.py`. Imports `memory`, `tools` and `core`, and only `cli` imports it | `read_checked_out`, `checkout_root`, `file_tools`, `read_file`, `write_file`, `file_diff`, `patch`, `assemble` |
| `runtime/` | Core | Execution lifecycle, explicit state machine, bounded loop, limits, cancellation | `AgentRuntime`, `Execution`, `ExecutionState`, `ExecutionLimits`, `CancellationToken` |
| `application/` | — | The use cases between an interface and the runtime (ADR-0032). `turn.py` builds the runtime for one turn of `vanthor run`, `vanthor chat` or `vanthor chat eval`, and for the run of a queued task. Since item A6 nothing else does, but for the run that writes a summary, and a test lists both: a `Turn` is what is asked and permitted, `TurnParts` what the interface opened (no field has a default, so a part left out is an error and not a silent loss), `TurnResult` how it ended. It switches off what a turn does not permit and decides nothing about permission: policy, approval, audit and limits stay in the runtime. `assistant_memory.py` is what an open conversation remembers: what a turn is sent, when older turns are summarised, and whether the memory still belongs to the conversation. It names the few store methods it calls as protocols, holds no transaction and prints nothing. Neither opens a file, a setting or a terminal. The claim of a task, its lease and the write of its outcome stay in `cli/worker.py` | `Turn`, `TurnParts`, `TaskContext`, `TurnResult`, `run_turn`, `AssistantMemory`, `MemoryParts`, `RememberedStore`, `Notice` |
| `observability/` | Sentinel / Command | Structured events and pluggable sinks | `Event`, `EventType`, `EventBus`, `ConsoleSink`, `JsonlSink`, `MemorySink` |
| `config/` | — | Validated settings from `VANTHOR_*` environment variables | `Settings` |
| `cli/` | Terminal (initial) | The `vanthor` command and demo scenarios. The only place that reads user files (`knowledge add`), loads plugins, stores a policy and asks a person (`ConsoleApprover`). Also the worker that runs queued tasks and queues what schedules owe (`agents run-due`, `agents work`, section 10) | `main()`, `run_due`, `work`, `LeaseKeeper`, `BackgroundApprover`, `StopRequest`, `RunLogSink` |

*(planned)* `events/` bus and
`scheduler/` packages (v0.5: the first agent code lives in `memory/` and `cli/`, see section
10 and ADR-0020 for why. `agents/` exists since v0.6 and holds only the delegation tool. `forge/` exists since v0.7 slice 1, with the reader of a checkout's `.git`, since slice 2 the file tools, the diff and the change set, and since slice 5 `github.py`, the one module that speaks to GitHub: ADR-0022, sections 15 to 20), `api/` (v0.2). These get created when their first real
code lands, not before.

## 3. One execution, step by step

`AgentRuntime.run(objective)` does the following:

```text
 CREATED ──► RUNNING ──┬─► (model returns text) ─────────────────────────► COMPLETED
                │      │
                │      └─► (model requests tools) ─► AWAITING_TOOL
                │                                     │  for each call:
                │                                     │   1. duplicate call ID?  → error result
                │                                     │   2. tool-call limit?    → BUDGET_EXHAUSTED
                │                                     │   3. name + schema valid? → else error result
                │                                     │   4. policy: DENY        → error result
                │                                     │             REQUIRE_APPROVAL ─► AWAITING_APPROVAL
                │                                     │                                  └─► approver
                │                                     │   5. audit record (if a log is set): can't write → error result
                │                                     │   6. execute with timeout → result / error result
                │      ◄──────────── results appended ┘
                │
   any step ────┴─► FAILED (provider / invalid response) | TIMED_OUT | CANCELLED
                    | BUDGET_EXHAUSTED (iterations / tool calls / tokens / cost)
```

Key design choices:

- **Two kinds of failure.** A bad *tool call* (unknown tool, bad arguments, denied, crashed, timed
  out) becomes an **error result returned to the model**, so it can recover. A bad *execution*
  (provider down, malformed response, exhausted limits) **ends the run** in a terminal state with a
  machine-readable `error_code`.
- **Bounded by construction.** `max_iterations`, `max_tool_calls`, `max_total_tokens` and a
  wall-clock `timeout_seconds` (via `asyncio.timeout`) together guarantee termination. Per-tool
  timeouts sit inside the global one. `max_cost` is an optional money-denominated bound on top
  (section 4.2). A synchronous tool runs in a thread that a timeout or a stop can't end, so
  a tool that changes something is a coroutine that passes its cancellation on to its
  blocking work through `off_loop()` (ADR-0005, amendment of 2026-12-16).
- **Explicit state machine.** Legal transitions live in one table (`runtime/state.py`). An illegal
  transition raises, and every transition emits an event (ADR-0006).
- **Validation before authorization.** Arguments are parsed into the tool's Pydantic model before
  the policy sees them, so policies decide on typed and validated data, never on raw model output.
- **Async core.** The loop is `async`, so timeouts and cancellation are real, a streamed response
  can be stopped between two chunks (section 4.3), and the FastAPI interface (v0.2) fits naturally. Sync tool handlers run in a worker
  thread. Python can't kill threads, so a timed-out sync handler finishes in the background, which
  is why long-running tools must be async.

## 4. The gateway contract (ADR-0004, ADR-0011)

The runtime only ever sees `ModelRequest` → `ModelResponse`. A provider adapter must:

1. Translate `core.messages` types into the provider's wire format, and translate back. Tool-call
   arguments always arrive as a `dict`.
2. Map provider stop reasons onto `StopReason` and token counts onto `Usage`.
3. Raise `ProviderError(retryable=True)` for transient failures (timeouts, refused or dropped
   connections, 408/425/429, 5xx), and `ProviderError(retryable=False)` for the rest (other 4xx,
   TLS failures, adapter bugs). Adapters classify failures. They never retry.
4. Raise `InvalidModelResponse` when the call succeeded but the answer can't be mapped (not JSON,
   wrong shape, over the size cap, malformed tool call).
5. Give every tool call an ID, generating one (`new_tool_call_id()`) when the provider has none.
6. Bound every network call with a timeout, and never leak SDK objects or raw exceptions.

**The contract is executable.** `tests/contract/test_provider_contract.py` runs the same
behavioral tests against every provider through a small per-provider *driver*
(`tests/contract/drivers.py`). It includes the v0.2 release-gate test: the same
model → tool → model workflow through the unmodified runtime, once per provider. A new adapter is
done when it has a driver and passes that file unchanged.

| Provider | Module | Backend | Notes |
|---|---|---|---|
| `mock` | `gateway/mock.py` | none | Deterministic. The default, used by CI and the demo. Streams in fixed 5-character pieces |
| `ollama` | `gateway/ollama.py` | Ollama `POST /api/chat` | Standard library only (`http.client` in a daemon worker thread, ended from the caller's side when a run stops). Streams the NDJSON reply line by line. No redirects, no proxies, `http`/`https` only, response size capped |
| `anthropic` | `gateway/anthropic.py` | Anthropic Messages API | The first hosted provider, on the plain `anthropic` SDK, which is an **optional extra** (section 4.4). The SDK's retries are off. Streams server-sent events. No redirects, no environment proxies, HTTPS unless the host is local |
| `bedrock` | `gateway/bedrock.py` | Amazon Bedrock Converse API | Standard library only, on the Ollama adapter's transport. Bearer Bedrock API key from `AWS_BEARER_TOKEN_BEDROCK`, no SigV4, no SDK (ADR-0023). No streaming yet. HTTPS unless the host is local |
| `router` | `gateway/routing.py` | other providers | Not an adapter: it chooses one of the configured routes per request (section 4.1). Streams whatever its route streams |

**Selection is configuration.** `gateway/factory.py` turns a `ProviderConfig` (built by
`Settings.provider_config()` from `VANTHOR_PROVIDER`, `VANTHOR_MODEL`, `VANTHOR_OLLAMA_BASE_URL`, `VANTHOR_ANTHROPIC_BASE_URL`,
`ANTHROPIC_API_KEY`, `VANTHOR_PROVIDER_TIMEOUT_SECONDS` and, for the router, `VANTHOR_ROUTES_FILE`, or the CLI's
`--provider` and `--model`) into a provider.
The factory takes its own config type rather than `Settings` because `config/` imports `runtime/`
and `gateway/` must not.

The runtime applies bounded retries (`max_provider_retries`) and treats every response as
untrusted. It checks the role, rejects `tool_use` responses with no calls, and rejects empty answers.
Each retry carries its number in `ModelRequest.attempt`.

### 4.1 Model routing (ADR-0012)

`RoutingProvider` is a `ModelProvider` built from an ordered list of routes
(`name`, `provider`, `model`, `supports_tools`). The runtime can't tell it from an adapter, and it
passes the same contract suite. Its rules are declared, not learned:

1. **Order is preference.** The first route is the default.
2. **Capability.** A request that offers tools only goes to routes with `supports_tools`. If none
   qualifies, the call fails. Tools are never silently dropped.
3. **Fallback follows the runtime's retry.** The router makes one provider call per `complete()`
   and sends attempt *n* to the *n*-th eligible route (wrapping around). Because the runtime only
   retries after a *retryable* `ProviderError`, that is the only thing that causes a fallback, and
   `max_provider_retries` stays the single budget for attempts. The router keeps no state.

The response's `provider` and `model` fields say who answered, and they appear in the
`model.responded` event. A failed route is named in the `model.retry` event.

**Named chains (ADR-0024, section 13 and 16).** A routes file may name several ordered lists
under `"chains"`. Each is the same `RoutingProvider` with a name: the chain `chat` is the
provider `route_chat`, built by the factory from that chain's routes, and usable wherever a
provider is named (`VANTHOR_PROVIDER`, `--provider`, an agent's stored provider, and
`VANTHOR_CHAT_PROVIDER` for the assistant of slice 4). A chain adds two things and no state:

- **A label.** `ModelResponse.route` and `StreamStart.route` say `CHAIN/ROUTE`. The runtime
  hands it to accounting, the usage ledger stores it (`usage_models.route`, migration 21), and
  `vanthor usage --by route` reads it. Nothing that decides reads it. The line's key is still
  provider and model: two routes with the same pair are one line, labelled `chat/*`.
- **A bound on the first event of a stream** (`VANTHOR_FIRST_EVENT_SECONDS`). One timer around
  the router's wait for the route's first event. Past it the route is left with a retryable,
  unmetered `ProviderError`, and the runtime's next attempt is the next route. Not applied to a
  route that can't stream, to the unnamed router, or to a provider called directly.

A chain can't contain a chain, and it is judged hosted as a whole for decision 5 of ADR-0022.

After the review (ADR-0024, section 16.1): the router always writes the label, also when it
is none, and the runtime keeps a label only when the provider it calls is a chain and the label
is that chain's (`AgentRuntime._own_route`), so no provider outside a chain can choose what the
ledger files its answer under. A chain's call that was lost without saying who had been asked
is filed under the route it went to: the runtime asks `RoutingProvider.asked(request)`, which
can answer because selection keeps no state. The routes file is read with repeated keys refused
and with every chain's route names checked. `vanthor usage` reads through `read_report`, which
opens the database for reading only and migrates nothing. Attempts wrap around
(`eligible[(attempt - 1) % len(eligible)]`): a chain of one route has no fallback.

### 4.2 Usage and cost accounting (ADR-0012)

```text
ModelResponse ──► UsageLedger.record(provider, model, usage)      one place, in the runtime
                        │
                        ├─► Execution.usage / model_calls          max_total_tokens reads this
                        └─► PriceTable.cost_of(...) ─► CostReport  max_cost reads this
```

- The runtime records every response it receives, before validating it, keyed by the provider and
  model that answered. `Execution.usage` is derived from the ledger, so the token budget, the
  events and the summary can't disagree.
- A `PriceTable` (per-model input and output price per million tokens, one currency) comes from
  the operator: `VANTHOR_PRICE_TABLE` or `AgentRuntime(prices=...)`. VANTHOR ships no prices.
- **Unknown is `None`, never zero.** A model with no price, or a paid model whose provider didn't
  report token counts, makes the total unknown. Free has to be stated by pricing a model at `0`.
- Money is `Decimal` end to end and a string in JSON.
- `max_cost` is asked **before each model call** (Phase 1, B10; ADR-0012, amendment of
  2026-12-21): what the run has spent plus the most the call can cost must fit it, or the
  call is not made and the run ends as `BUDGET_EXHAUSTED` (`max_cost`). "The most" is the
  bound a lost call was already charged with: every byte of the request as a token, the
  whole output limit, the dearest model that may answer. With no bound (a model without a
  price) the run ends as `cost_unknown`, without the call. The comparison after each
  response is still made, for a provider that reports more than it was asked for. It fails
  closed.

### 4.3 Streaming (ADR-0013)

Streaming is an optional capability. A provider that has it implements `StreamingModelProvider`:
`complete()` plus `stream(request)`, which yields provider-independent events.

```text
provider.stream() ──► StreamStart
                      TextDelta*                              ──► model.delta events (text only)
                      ToolCallStart ArgumentsDelta* ToolCallEnd
                      StreamUsage*
                      StreamStop
                          │
                          ▼
                  StreamAccumulator ──► ModelResponse ──► the same path as complete():
                                                          ledger, checks, budgets, tools
```

- **One accumulator, one code path.** `StreamAccumulator` enforces the event order and builds the
  same `ModelResponse` that `complete()` returns. The contract suite requires the two to be equal
  for every streaming provider. Everything after "the model answered" is therefore unchanged.
- **Opt-in.** `AgentRuntime(stream=True)` (the CLI's `--stream`) uses `stream()` when the provider
  has it and `complete()` otherwise. Without it nothing streams.
- **Partial tool calls are never acted on.** Argument fragments are text until the call's
  `ToolCallEnd`, and no `ToolCall` exists until `StreamStop`. A stream that breaks the order, or
  ends without its stop event, is an `InvalidModelResponse`.
- **Limits still apply mid-stream.** The cancellation token is checked after every event and the
  wall-clock limit can fire on every wait. An abandoned stream is closed so the adapter can
  release its connection.
- **Retry only while silent.** A retryable failure before any text or tool-call event is retried
  as usual (and falls back to the next route). After output has started the run fails instead,
  because a retry would start a second answer behind text that can't be taken back.
- **A cut stream's tokens are counted** toward the token budget but not as a model call, and they
  make that model's cost unknown unless it is free.

### 4.4 Hosted providers and optional dependencies (ADR-0014)

A hosted provider brings two things the local ones don't: a vendor SDK and a credential.

- **The SDK is an optional extra.** `uv sync --extra anthropic` installs it. The base install is
  still Pydantic only. `gateway/anthropic.py` is the only module that may import the SDK, and it
  does so inside functions, so `import vanthor.gateway` works without it. Selecting the provider
  without the SDK is a `ConfigurationError` with installation advice. `tests/security/` checks
  the layering, and CI's `base-install` job checks a real environment without the SDK.
- **One retry budget.** The SDK would retry by itself. It is built with `max_retries=0`, so a 429
  or a 529 goes back to the runtime as a retryable `ProviderError`, shows up as a `model.retry`
  event, and can move to the next route.
- **The key.** `ANTHROPIC_API_KEY`, held as a `SecretStr` from `Settings` to the adapter. It
  leaves only in the `Authorization` header. Provider text is scrubbed of it before being quoted,
  and the adapter's errors don't keep the SDK exception (which references the request) as their
  cause.
- **Stop reasons.** `end_turn` and `stop_sequence` end the turn. `max_tokens` and
  `model_context_window_exceeded` are `MAX_TOKENS`, and a truncated response never passes on a
  tool call. A `refusal` is a non-retryable `ProviderError`, so it does not fall back to another
  route. `pause_turn` and unknown reasons are `InvalidModelResponse`.
- **Cost of lost answers.** A timeout, a connection cut after the request went out, a stream that
  ends early and a refusal are raised as `unmetered`, so the run's cost becomes unknown instead of
  too low. A refused connection and an HTTP error status are not. Usage is reported under the
  requested model, and the non-streaming body is read under a size cap and parsed strictly.
- **Streaming** maps the SDK's raw events onto the stream events of section 4.3 and uses the same
  accumulator as every other provider. Tool-call events are held until the stop reason is known.
- **Not yet:** extended thinking (reasoning blocks are dropped), prompt caching, images.

### 4.5 OpenAI-compatible endpoints (ADR-0024, sections 4 and 17)

`gateway/openai_compat.py` is one adapter for every host that accepts
`POST {base}/chat/completions` in the common shape, and for servers a person runs. It is
written on `http.client`: no SDK, so no dependency, no redirect followed and no proxy
variable read.

- **An endpoint has a name, and the name is the provider.** `VANTHOR_ENDPOINTS_FILE`
  lists them, and the endpoint `openrouter` is the provider `compat_openrouter`: the key
  of its prices and of its ledger lines, and what a route or an agent names. There is no
  default address.
- **The file names the variable of a key, never the key.** `cli/endpoints.py` reads the
  value when the provider is built and hands it over as a `SecretStr`. The worker reads
  the environment only.
- **One request, one deadline** (`gateway/transport.py`). A socket timeout bounds each
  read, so a host that drips bytes never times out. Here every read is given only the
  time that is left, and connecting has a shorter bound of its own.
- **`stream()` is a translator and nothing more.** It turns server-sent events into the
  seven events of 4.3 and parses no tool arguments: the one accumulator joins and parses
  them at the call's end, as for every provider. `StreamStart` comes at the first line of
  the body, so a chain's first-event bound (4.1) asks "is this host alive". `StreamStop`
  comes at `[DONE]`, after the usage. An endpoint with `"stream": false` is a class
  without `stream()`, and the runtime and the router fall back by themselves.
- **Hosted, always, for an engineering assignment** (section 12.2): also an endpoint on
  this machine, until decision 6 of ADR-0024 is confirmed.
- **An endpoint may have its own output cap and deadline** (`max_output_tokens`,
  `timeout_seconds` in the endpoints file), for a model that reasons before it answers.
  The adapter says which cap it sent, and the runtime counts a lost call's worst case
  with that number (`gateway.routing.output_token_cap`).
- **Review fixes that are rules now** (ADR-0024, section 17.1). No tool of an answer cut
  at the output limit runs: the adapter refuses `length` with a tool call, and the
  runtime ends every `MAX_TOKENS` response as `output_truncated`, for all providers.
  Under a spending limit, a call that failed after it was sent is not retried: it may
  have been billed, and the run ends as `cost_unknown` before a second request. An error
  of the adapter chains no other exception, because those keep the text they refused.

## 5. Security model (summary; see [SECURITY.md](SECURITY.md) and ADR-0008)

- **Default deny.** `AllowlistPolicy()` with no arguments grants nothing. The runtime has no default
  policy, so the caller must pass one.
- **Exposure ≠ permission.** A tool must be (a) registered, (b) exposed to this execution, and
  (c) granted by policy. The model only sees exposed tools, and an unexposed tool is reported as
  "unknown".
- **Approval is a separate gate.** It defaults to *declined* when no human channel is configured.
  Destructive tools can't be registered without `requires_approval=True`.
- **Tools get identity, not power.** Handlers receive a `ToolContext` (IDs only), never the
  runtime, policy or registry.
- **Workspaces differ.** Each `(user, workspace)` has its own policy document, its own enabled
  plugins and its own audit log (section 9). A policy denies any request that names another
  workspace.
- **Untrusted content.** The system prompt marks tool results as data, and nothing a model or tool
  emits can change policy, limits or exposed tools during a run. Retrieved project knowledge is
  the same kind of data: it reaches the model as a delimited reference message and reaches nothing
  else (section 8). `tests/security/` enforces these invariants, plus "no
  eval/exec/pickle in src, and subprocess in exactly one file" (the plugin host, ADR-0019. A
  second, Forge's Claude Code coder bridge of ADR-0026, was removed on 2026-12-15, ADR-0030).

## 6. Observability

Each execution emits a strictly ordered `Event` stream (`sequence` 0..n, UTC timestamps, the
execution ID). Rendering is a sink concern. `ConsoleSink` prints the tagged lines you see in the
CLI, `JsonlSink` writes an audit log, and `MemorySink` drives tests. A failing sink can never break
an execution. Later sinks will write to the database and feed Mission Control.

**A sink's failure is swallowed, and it is not silent** (Phase 1, B08). `EventBus` counts each
event a sink did not get, per sink, with the reason of the first, and `undelivered()` says so
after the run. The two commands that write events outside the database report it. `vanthor run`
prints a `warning:` on standard error and puts `events_undelivered` in its `--json` summary, and
**keeps the run's exit code**: a completed run still exits 0, because an exit code that made a
wrapper try again would run the tools a second time for a missing log line. `agents run-due` and
`agents work` add a problem to their summary (exit code 1, as for a stored log they could not
write) and an `events_undelivered` count to the task's entry. The task is recorded as it ended
and is not due again. Both commands **refuse to start** with an `--events-file` that can't be
opened for appending (a directory, a path below a file, no permission): exit code 2, before a
model is asked or a task is claimed. Not covered: `vanthor chat`, whose only sink is the
terminal a person is looking at.

`model.delta` carries a piece of streamed text and only appears when streaming is on (section
4.3). `ConsoleSink` ignores it unless asked to show live text, and strips control characters when
it does. Every console line and the CLI's final answer go through the same sanitizer
(`terminal_safe`), because tool names, results, error messages and answers are all text a model
or a provider chose. `model.responded` carries the per-call tokens and who answered. `usage.reported` is emitted once,
just before the terminal event, with the cumulative totals, the per-model breakdown and the cost.
`approval.resolved` says how an approval was decided (`method`), and `audit.failed` says that a
decision could not be written to the audit log (the call it belonged to did not run). The event
stream is observability: it carries arguments and results and can be switched off. The audit log
of section 9 is a separate, durable record that carries neither.
`knowledge.retrieved` names the chunks a run was shown by document ID, position, rank and score,
and never carries their text. `knowledge.degraded` says why semantic search was skipped.

## 7. Persistent sessions (ADR-0016)

A conversation can outlive the process that had it. It is opt-in: `vanthor run` stores nothing
unless asked (`--save`, `--session ID`, `--resume`, or `VANTHOR_PERSIST_SESSIONS=true`).

```text
AgentRuntime(sessions=store).run(objective, session_id, user_id, workspace_id)

 RUNNING ─► store.load_messages(scope, session_id) ─► session.loaded
              │   stored turns go in front of the new objective (Execution.history_length)
              ▼
            the loop, unchanged ─► ContextBuilder ─► fit_to_budget ─► context.trimmed (if any)
              │                                      whole turns, newest first
              ▼
            final answer ─► store.append_messages(...) ─► session.saved ─► COMPLETED
                             one transaction, only for a run that completes
```

- **A protocol and one adapter.** `memory/store.py` defines `SessionStore` (get, list, load,
  append, rename, rewind, delete) with no SQL in it. `memory/sqlite.py` implements it with the
  standard library's `sqlite3`. PostgreSQL will be a second adapter behind the same protocol.
- **Scope is part of every key.** A `Scope` is `(user_id, workspace_id)`, from `VANTHOR_USER_ID`
  and `VANTHOR_WORKSPACE_ID`. It is the first argument of every store method, part of both
  primary keys and in every `WHERE` clause. Another scope's session is "not found".
- **Whole turns only.** A run's messages are appended in one transaction when it completes. A run
  that fails saves nothing, so stored history never ends in a tool call without its result.
- **Fail closed.** History that can't be loaded ends the run before any model call
  (`storage_error`). A turn that can't be saved ends it as `FAILED` (`storage_error`, or
  `session_conflict` when another process wrote to the session meanwhile), with the answer still
  on the record.
- **Stored content is untrusted.** Rows are validated back into `Message` objects, system messages
  are never stored or loaded, and the CLI prints stored text through `terminal_safe`.
- **Migrations.** An ordered tuple of versioned migrations, tracked with `PRAGMA user_version`,
  each applied in one transaction. A database from a newer VANTHOR is refused.
- **Windows.** One connection per operation, closed before the call returns, and the default
  rollback journal (no `-wal` files), so the file is never left open or locked.
- **Where.** `VANTHOR_DB_PATH`, or `vanthor.db` in `VANTHOR_DATA_DIR`, or the per-user data
  directory (`%LOCALAPPDATA%\vanthor`, `~/Library/Application Support/vanthor`,
  `~/.local/share/vanthor`).
- **Inspect, correct, delete.** `vanthor sessions list | show | rename | rewind | delete`.
- **Context budget.** `ContextBudget` (`max_messages`, `max_chars`) keeps the newest whole turns
  that fit and always sends the current turn. Older turns are dropped, not summarized.

## 8. Project knowledge and retrieval (ADR-0017)

A user stores documents once. A later, independent run is shown the parts relevant to its
objective. Storage, retrieval and context assembly are three separate steps (ADR-0009).

```text
vanthor knowledge add notes/deploy.md            (a person, in one process)
   cli/knowledge.py   read: named files only, .md/.markdown/.txt, UTF-8, size caps, no links
   memory/knowledge   chunk_text(): blank-line blocks packed to 1,200 chars, deterministic
   KnowledgeStore     documents + chunks + FTS5 index, one transaction, replaced if the hash changed
   Embedder (optional)  one vector per chunk, stored as float32 with its model name

vanthor run "Which port does staging use?"       (another process, later)
 RUNNING ─► store.load_messages ─► retriever.retrieve(scope, objective)      in a worker thread
              │     lexical: objective words ─► FTS5 MATCH, ranked by BM25           always
              │     semantic: embed(objective) · stored vectors, cosine              if configured
              │     merged by reciprocal rank fusion ─► top 5 chunks
              ▼
            ContextBuilder.fit_knowledge ─► knowledge.retrieved (IDs, ranks, scores: no text)
              ▼
            every model call:  system │ history │ REFERENCE DATA (untrusted) │ the objective
```

- **Two protocols, two adapters, one file.** `KnowledgeStore` sits beside `SessionStore`.
  `SQLiteKnowledgeStore` uses the same database, scope and migration runner (migration 2), and
  builds on `SQLiteDatabase` in `memory/sqlite.py`, which stays the only module importing `sqlite3`.
- **Scope everywhere.** `(user_id, workspace_id)` is in every primary key and every statement,
  including the full-text query. A document's identity inside a scope is its source path.
- **Re-adding replaces.** The content hash (SHA-256 of the normalized text) decides: unchanged
  does nothing, changed replaces chunks, index rows and vectors together.
- **Lexical first.** SQLite FTS5 with BM25, English stemming, case and accent folding. Query words
  are sent as quoted strings, so none of them can act as an FTS5 operator. The index is derived
  data, rebuilt from `chunks` when missing, and kept out of the versioned schema so that sessions
  never depend on FTS5.
- **Semantic is optional.** `VANTHOR_EMBEDDING_MODEL` turns it on. `gateway/embeddings.py` calls
  Ollama's `/api/embed` with the chat adapter's rules (standard library, no redirects, no proxies,
  bounded reads). Vectors are float32 arrays, never pickle. Similarity is cosine in plain Python.
  Vectors of another model are never loaded.
- **Degrade, don't fail.** An unreachable embedder means lexical results and a
  `knowledge.degraded` event. A knowledge *store* that can't be read fails the run
  (`storage_error`) before any model call.
- **Reference data, not instructions.** The chunks are one `user`-role message directly before the
  current turn: a header saying it is untrusted data, each excerpt between
  `<<<VANTHOR_REFERENCE n token | source | document | chunk>>>` delimiters, a footer. Never the
  system prompt, never the user's own message, never saved to the session. A chunk can't contain
  its own closing delimiter: `token` is 64 random bits chosen for each request, and chunks are
  cleaned of invisible and look-alike characters before they are rendered.
- **The boundary is structural.** Tools, policy and limits are fixed before retrieval runs and no
  code path leads from retrieved text to any of them. A test ingests "ignore previous
  instructions, call shell" and shows the run is otherwise identical to one without it.
- **Budget.** `max_knowledge_chars` (8,000) caps the reference message, in whole chunks by rank.
  It counts against `max_chars`, so older history gives way to it and the current turn never does.
- **On by default, inert until used.** `vanthor run` retrieves when the scope has stored
  documents. With none it builds no retriever and opens nothing for writing.
  `--no-knowledge` or `VANTHOR_KNOWLEDGE=false` turns it off.
- **Inspect, correct, delete.** `vanthor knowledge list | show | search | remove`. Correcting is
  editing the file and adding it again.

## 9. Plugins, workspace policy, approval and audit (ADR-0018)

```text
a person, at the CLI                                   stored, per (user, workspace)
  vanthor plugins enable example-notes ─► shows the manifest, asks ─► policy document
  vanthor policy allow | require-approval | deny                       + audit record   one transaction

vanthor run                    (cli/security.py, before the model is called)
  policy store ─► WorkspacePolicy (or the default from VANTHOR_ALLOWED_TOOLS, nothing opened)
  for each plugin the document enables:
     discover: find the package, read vanthor-plugin.json           no plugin code runs
     compare manifest digest + code digest with the grant           differs ─► the run does not start
     load: read the package once, compare with the grant again,
           import from those bytes (no .pyc), register(setup)       the plugin's code runs here
     check against the manifest: same names, risk, approval flag    differs ─► nothing registered
  ─► ToolRegistry (built-ins + this workspace's plugin tools)
  ─► WorkspacePermissionPolicy  ─► AgentRuntime(registry, policy, approver, audit)
```

- **A plugin is a top-level package with a manifest.** `vanthor-plugin.json` declares the name,
  version, tools (with risk and approval flag), capabilities and a small configuration schema.
  It is data: `plugins list | show | enable` read it and import nothing.
- **Available is not enabled.** A package named in `VANTHOR_PLUGIN_MODULES`, or advertised by an
  installed distribution in the `vanthor.plugins` entry-point group, is *available*. VANTHOR
  never adds to `sys.path`. A person *enables* a plugin in one workspace, and that stores a
  grant: the tools, capabilities and configuration approved, and SHA-256 digests of the manifest
  and of every file in the package.
- **The loader enforces the declaration.** Exactly the declared tools, with the declared risk
  and approval flag, each named with the plugin's prefix (`example-notes` owns
  `example_notes_*`), stamped with `Tool.plugin`. One mismatch rejects the whole plugin.
  `register` is given a `PluginSetup` (name and configuration) and nothing else.
- **What is hashed is what runs.** `load` takes one snapshot of the package (every file's hash,
  the bytes of every `.py`), checks its digest against the grant, and puts a finder first on
  `sys.meta_path` that serves the package and its submodules from the snapshot. Python's own
  file finder, which trusts `__pycache__`, never sees an approved plugin. Links, pipes and
  devices inside a package are refused before anything is opened.
- **Plugin execution requires a foreground terminal** (ADR-0030). Both
  standard input and standard error must be terminals. Only `run`, `chat`
  and `tools` can load approved plugins. The default uses a host process
  (ADR-0019, below). With
  `VANTHOR_PLUGIN_ISOLATION=in_process` it runs inside VANTHOR instead, for debugging.
- **Both plugin modes require trusted code.** Nothing above confines what an imported package does.
  The guarantees are about the model: a plugin's tool exists only in a workspace that enabled
  the plugin, and every call goes through validation, policy, approval, limits and the audit
  log. Process isolation is a founder decision in ADR-0018.
- **The policy document.** `tools` maps a tool to `allow` or `approval`. No rule is a denial.
  `plugins` maps a plugin to its grant. `WorkspacePermissionPolicy` denies, in order: a request
  from another user or workspace, a built-in tool that is not in
  `VANTHOR_ALLOWED_TOOLS`, a plugin tool whose plugin is not enabled here or that the grant does
  not list, and a tool with no rule. Evaluation is pure.
- **One policy per run** (ADR-0033). `security/execution.py:ExecutionPolicy` is what the runtime
  asks. It holds the workspace's policy, the agent's tools, what the run denies (`--deny-tool`,
  `--no-tools`) and what the interface can do (its own tools, and whether a person is there). The
  strictest answer wins, and only the workspace can say "allow". A tool that the agent, the run or
  the interface takes away is not offered **and** is denied. One that the workspace does not grant
  is offered and refused, so the model is told why and the refusal is audited. Where no person is
  there, the only yes that counts is one given before the run. It is built new for each run, and a
  retry is a run. The turn service builds it, for a queued task too.
- **One writer.** `cli/security.py:change_policy` is the only caller of `put_policy`, and only
  the `plugins` and `policy` commands call it. A widening change is confirmed by a person
  (typed, or `--yes`). `tests/security/` asserts the call graph.
- **Capabilities** (`network`, `filesystem.read`, `filesystem.write`, `secrets`) are a closed
  list. Today they are shown at enable time, pinned by the manifest digest, required for
  consistency (an `external` tool needs `network`) and handed to the tool in
  `ToolContext.capabilities` from the policy decision. They are not a sandbox.
- **Approval.** `ConsoleApprover` asks on the terminal (input and error stream both terminals),
  through `terminal_safe`, and only `y`/`yes` approves. Without a terminal it declines unless
  `--approve TOOL` named the tool. The answer is read on a daemon thread so a timed-out run
  exits. It returns `ApprovalResponse(approved, method)`.
- **The audit log.** `audit_log` rows are keyed by user, workspace and a per-scope sequence.
  Each stores the previous record's hash and its own SHA-256 over every field as stored. The
  store has no update or delete, and triggers abort both (and an insert over an existing
  record, which is what `INSERT OR REPLACE` is). A policy change and its record are one
  transaction. The runtime records `policy.allowed`, `policy.denied`, `approval.granted`,
  `approval.declined` and `tool.rejected` (unknown tool) before acting, and a call whose record
  can't be written returns `audit_unavailable` instead of running. Records carry tool names and
  an HMAC-SHA256 of the arguments (key in `<database>.audit-key`, handed to the runtime by the
  CLI), never arguments or results, and no free text the model chose. Policy-changing records
  carry the SHA-256 of the policy they produced, which `audit verify` compares with the stored one.
- **What the chain is worth.** It detects an edited, removed or reordered record and records
  copied from another workspace. It has no secret, so it does not detect a full rewrite by
  someone who can write the file, or a cut-off end unless the head hash was kept elsewhere
  (`audit verify --expect-head`).
- **When a run is audited.** When its workspace has a stored policy, or always with
  `VANTHOR_AUDIT=true`. A plain run in a workspace nobody configured still writes nothing.
- **Authentication.** None beyond the OS account. `VANTHOR_USER_ID` and `VANTHOR_WORKSPACE_ID`
  are claims that partition data. The audit log's actor is `os:<account>` or `runtime`, recorded
  and not verified.

### The plugin host process (ADR-0019)

```text
 VANTHOR (parent)                                      plugin host (child, one per plugin)
 ───────────────────────────────────────────           ─────────────────────────────────────
 cli/security.build_registry                            python -I -S -B -X utf8 host_child.py
   snapshot the package, compare with the grant         cwd: a private temp dir
   Popen (the one place in src/) ───────────────────►   env: an allowlist, no API key
   hello {import path}  ────────────────────────────►   sys.path := what the parent sent
   load  {files, sources, approved digest} ─────────►   recompute the digest, import from the
                                                        bytes, register(), check the tools
   proxy Tools: name, risk, approval from the   ◄────   ready {description, schema, timeout}
   manifest. Only the rest from the child
 runtime: validate ─► policy ─► approval ─► audit
   Tool.handler = send the call, wait  ─────────────►   validate with the plugin's own model
   (timeout, Ctrl-C, stop file: kill the group) ◄────   run the handler, result as JSON
   redact, events, result to the model
 end of the command: exit, grace, kill the group, reap, remove the directory
```

- **The runtime does not know.** It is handed a registry of `Tool` objects. A hosted plugin's
  tools are proxies whose handler writes the call to the child's pipe. Policy, approval, audit,
  limits and redaction are the same code paths as for a built-in.
- **`plugins/host_process.py` is the only file in `src/` that may start a process**
  (the second, `forge/coder_process.py` of ADR-0026, was removed on 2026-12-15). One
  `Popen`, an argument list of constants, no shell. `tests/security/test_security_invariants.py`
  pins the exception.
- **Length-prefixed JSON, both ways.** Four bytes of length, then one JSON object. Every frame
  from the child is refused on its length before it is read (1 MiB) and parsed strictly. stderr
  is capped at 64 KiB and otherwise drained.
- **The parent trusts the manifest, not the child.** What decides a call's fate (name, risk,
  approval) comes from what a person approved.
- **Arguments are validated in the child, after the policy decision.** The argument model is
  plugin code. No plugin code sees a model's arguments for a call that was denied.
- **A tool can be ended.** The registry's timeout, an interrupt and the stop check (now asked
  while a tool runs) cancel the handler, which kills the child's process group (terminate,
  one second, kill) and reaps it. The next call starts a new child from the same snapshot.
- **A process boundary, not a sandbox.** Same OS account: files and network are not confined.
  SECURITY.md has the list, and `tests/security/evaluation/` demonstrates each item.

### Limits, stopping and secrets (ADR-0018, slice 2)

```text
a person, at the CLI                                  stored, per (user, workspace)
  vanthor budget set day|month|run AMOUNT ─► asks ─► workspace_budgets + audit record   one transaction
  vanthor secrets map PLUGIN NAME VARIABLE ─► asks ─► policy document  + audit record   one transaction
  vanthor stop                             ─► creates <data dir>/STOP  (any workspace, no database)

vanthor run
  stop file there?            ─► not started
  workspace has a budget?     ─► a price for every model it may use, or not started
  ─► AgentRuntime(spending=ledger, stop_check=..., secrets=broker)
       reserve (BEGIN IMMEDIATE): min(max_cost, run budget, left today, left this month)
           ─► that is this run's max_cost            refused ─► budget_exhausted, no model call
       before each model call and each tool call: cancelled? stop file?
       before each model call: spent + the most this call can cost > max_cost?
           ─► budget_exhausted, the call is not made   (a first call that does not fit what a
              day or an agent had left: the code of "not admitted", and a queued task waits)
       before a plugin tool runs: broker reads the mapped variables ─► ToolContext.secrets
       every tool result: the values handed out in this run are replaced by "[secret removed]"
       finally: settle (the reservation becomes what the run cost), audit run.cancelled if it was
  Ctrl-C ─► token.interrupt() ─► the run's task is cancelled ─► ends as cancelled, exit 130
  Ctrl-C again ─► the process exits now
```

- **Budgets are reservations.** A run takes its share of the budget under the database's write
  lock before it calls a model, is held to it by the `max_cost` check before each model call,
  and reports what it cost when it ends. Runs admitted together can't hold more than the budget between
  them. An unknown cost counts as the whole reservation, and so does a run that never reported
  back, until a person runs `vanthor budget release`. Days and months are UTC.
  `memory/usage.py` has the protocols (`SpendingLedger` for a run, `BudgetStore` for the CLI),
  `memory/sqlite_usage.py` the adapter (migration 6).
- **The runtime can reserve and settle, and nothing else.** `set_budget`, `clear_budget` and
  `release` are called only from `cli/budget.py`. Budget changes use the audit log's own
  `append_record`, inside the same transaction.
- **Stopping.** `CancellationToken.cancel()` is seen between steps. `interrupt()` also cancels
  the task the run is waiting in, and the runtime turns the cancellation it asked for into a
  normal return (`cli/interrupt.py` wires SIGINT, SIGTERM and Ctrl-Break to it). `stop_check` is
  a function the CLI builds over the stop file (`cli/stop.py`), and a check that fails counts as
  a stop. A cancelled run publishes its events, settles its usage, records `run.cancelled` and
  saves no session. A synchronous tool's thread can't be killed: its result is discarded.
- **Secrets are handed over, never fetched.** A manifest names secrets (only with the `secrets`
  capability), a person maps each name to an environment variable in one workspace
  (`WorkspacePolicy.secrets`, changed through `change_policy` like every grant), and
  `security/secrets.py:EnvironmentSecretBroker` resolves them at each call into
  `ToolContext.secrets`. `tools/base.py:SecretValue` masks itself everywhere but `reveal()`.
  `os.environ` is named in `config/` and `cli/` only, and handed to the broker in one place.
  Values are in no event, audit record, session or model context. An in-process plugin can
  still read the environment itself: this is the supported road, not a wall.
- **A plain run still writes nothing.** The ledger is opened only when the workspace has a
  budget or `VANTHOR_RECORD_USAGE=true`.

## 10. Agents, the task queue and background runs (ADR-0020)

```text
a person, at the CLI                                  stored, per (user, workspace)
  vanthor agents create reporter --tool ... ─► asks ─► agents       + audit record   one transaction
  vanthor agents enqueue reporter "..."             ─► agent_tasks  + audit record   one transaction

vanthor agents run-due         (cli/worker.py: started by cron, Task Scheduler or a person. Exits)
  stop file there?                    ─► claim nothing, exit 1
  recover_expired                     ─► tasks whose lease ran out: run = abandoned,
                                         task = queued (attempts left) or failed      + audit record
  fire_due (BEGIN IMMEDIATE)          ─► each enabled schedule whose moment came: one task for
                                         the latest due firing, next moment moved on   + audit record
                                         (not while its previous task is unfinished)
                                         each schedule a savepoint: one that can't be fired is
                                         reported, the rest go on. Also here: a schedule whose
                                         last 5 tasks failed is switched off, and one a wrong
                                         clock stranded is realigned                  + audit record
  next_due                            ─► the oldest due task of an enabled agent, nothing changed
  build the run as `vanthor run` does ─► provider, policy, plugins, budget, audit (always on)
                                         can't be built ─► nothing claimed, exit 1
  claim (BEGIN IMMEDIATE)             ─► running, lease end, lease token, agent_runs row + audit record
  LeaseKeeper (a thread): heartbeat every third of the lease, naming the token
        refused ─► the claim is lost ─► interrupt the run
  AgentRuntime.run(objective, agent_id, tools = the agent's, limits = the agent's,
                   approver = BackgroundApprover(the agent's pre-approved tools))
        every event ─► RunLogSink ─► cleaned of secrets, then cut ─► agent_run_events
                                         (naming the token: no audit record, not the audit log)
  finish, naming the token            ─► completed | queued again | failed, the answer
                                         (cleaned of secrets), the run's usage        + audit record
        token no longer the task's ─► nothing is written
        the task ended (completed | failed) ─► each enabled trigger of its agent, a savepoint
                                         each: one task for the trigger's agent with the
                                         trigger's fixed objective                    + audit record
                                         or, past a bound, nothing                    + audit record
```

- **An agent is a row, not a process.** `agents` holds a status and one JSON document
  (`AgentConfig`): the tools a run is shown (none unless named), the tools approved beforehand,
  provider and model, instructions appended after the harness's system prompt, the limits of
  each run, and how many attempts a task gets. It is validated when read, changed only by
  `cli/agents.py` after a person confirmed, and every change is audited with the SHA-256 of the
  document. An ID is never reused and there is no delete.
- **Background means a later process.** Nothing stays up. `run-due` runs the due tasks one
  after the other and exits, and the operating system's scheduler is what starts it. It opens
  no listener and starts no process at all. ADR-0030 also excludes
  in-process plugins from the worker. Only foreground `tools`, `run` and `chat`
  with interactive input and error streams may register trusted plugin tools.
- **A claim, a lease and a token.** A task is claimed in one write transaction, so two workers
  can't both get it. The claim has an end time that a living worker keeps moving and a random
  token that every later write names. A worker that died stops moving it, and the next start
  takes the task back. A worker that was only slow holds a stale token, so its heartbeat is
  refused (which ends its run) and so is its report. A claim can't be extended past the agent's
  time limit plus a minute, so a hung worker loses the task too.
- **One attempt unless a person said more.** Nobody knows how far a dead run got, so a task
  whose attempts are used up is `failed`, visibly, until `agents retry`. A run that ended
  before its first model call because of the budget, the stop file or a cancellation did
  nothing and is handed back without using an attempt, at most 8 times, waiting twice as long
  each time. Any other early end is a counted attempt.
- **Attempts left are not enough when a tool call has no known outcome** (ADR-0031). The
  runtime hands every call of a tool that is not read-only to an `EffectLog` before the
  handler starts and closes it after. The worker's log writes to `agent_task_effects`
  (`memory/sqlite_effects.py`), bound to its claim like every other write to a task. The
  queue reads those rows inside the write that ends a run (`finish`) or takes a task back
  (`recover_expired`): a row that is open, or closed as `tool_timeout` or `tool_crashed`, of a
  tool that is not `repeat_safe`, makes the task `failed (effect_unknown)` instead of queued.
  `retry_task` refuses such a task until a person said they looked. The rows belong to the
  queue and not to the run log because they decide something: the log is evidence that may be
  cut and pruned on its own terms. The runtime keeps the same rule inside one run with no
  store at all: after such a call, the tool needs an approval whose method is `interactive`.
- **The runtime is unchanged.** It already took `agent_id`, `tools`, `limits` and an approver.
  A background run is built by `cli/main.py` from the functions `vanthor run` uses, so there is
  one wiring of policy, plugins, budget and stop check, not two.
- **Nobody is asked.** `BackgroundApprover` approves a tool in the agent's pre-approved list
  and declines everything else, on a terminal or not. `run-due` has no flag that approves.
- **History.** `agent_runs` has one row per claim (worker, outcome, whether it counted,
  iterations, tool calls, model calls, tokens, cost). `agents metrics` adds them up per agent
  in Python: costs are decimals, per currency, and an unknown cost is counted as unknown.
- **A schedule is a row too** (slice 2). `agent_schedules` holds an agent, an objective, a
  timing and the next moment a task is owed. The timing is one of two forms, `every 15m` or
  `daily 06:30` (UTC), and both are "a period and an offset" (`ScheduleSpec`), so there is no
  calendar arithmetic anywhere. Nothing wakes up at a moment: every start of the worker calls
  `fire_due`, which, in one write transaction, inserts the task, appends its audit record and
  moves the moment past now. Two workers can't both do it, and a unique index on
  (schedule, moment) refuses a second task regardless. Each schedule is a savepoint in that
  transaction, so one that can't be fired (a row that does not parse, a refused write) is
  reported and does not stop the others, and the same look switches off a schedule after five
  failed tasks in a row and realigns one whose next moment a wrong clock left too far away
  (ADR-0020, section 10.10). However many firings went by, one task
  is queued (`once`, stored per schedule). A scheduled task is inserted by the function that
  inserts every task, and from there is a task like any other.
- **A run's events are stored, as a log and not as a record** (slice 3). `RunLogSink` is
  one more sink on a background run's bus. It keeps every event but the pieces of streamed
  text, and hands each to `memory.runlog.stored_data`, which first cleans every string, key
  and number with a function it is given and only then cuts to size, so a cut can't leave
  half a secret. The function is the broker's redaction over every secret of the workspace
  and the harness's credentials. `memory` does not import `security`: `cli/runlog.py` brings
  them together. Writes name the lease token, are batched at the steps that matter (before a
  model call or a tool call, after a tool result, at the end), and never fail a run. The log
  has no hash chain and can be pruned: what was *decided* is in the audit log, and the log's
  first event carries the `execution_id` that ties the two.
- **A trigger is a rule the queue applies when a task ends** (slice 3). `agent_triggers`
  holds a source agent, an ending (`completed`, `failed`, `any`), a target agent and a fixed
  objective. `finish` and `recover_expired` call `fire_triggers` inside their write
  transaction, so an ending and its follow-up are one write and nothing has to catch up.
  The follow-up is inserted by the function that inserts every task, with the trigger's own
  objective: nothing of the task that ended goes into it, so model output can't choose the
  next agent or write its request. Every task carries its chain's root and depth. A chain
  ends at 3 follow-ups deep and 10 tasks, a unique index allows one task per trigger and
  source task, and an agent can't trigger itself. A bound that is reached is an audit record
  and an error of that start.
- **A prune is its own store, and the only code that deletes a task** (slice 4).
  `memory/retention.py` says what a prune is asked and answers, and
  `memory/sqlite_retention.py` holds every `DELETE` for tasks, runs and stored events. Each
  repeats `status IN ('completed', 'failed', 'cancelled')` in its own `WHERE`, so a wrong
  list of IDs still can't remove unfinished work. No statement names the audit log or the
  usage ledger. A write removes at most 500 tasks, each in a savepoint, and appends one
  `retention.pruned` record before it commits. Between two writes `cli/prune.py` waits with
  the database closed: SQLite's lock is not handed out in turn, and writes that follow each
  other at once keep a waiting worker out (ADR-0020, section 12.9). Only the look and the
  first write count what would go, and the first write refuses a prune that grew since it
  was shown. A pruned task's dedupe key moves to
  `agent_pruned_keys`, which `enqueue_once` reads: a key is never free again. Only
  `cli/prune.py` opens this store, read-only unless `--apply`, and it computes the cut-off
  moment once for the count and the delete. The worker does not import it.
- **Trends are the totals, cut by period** (slice 4). `trends()` reads the runs since the
  first period's start once and hands each period's runs to the function that computes the
  totals, so a line of a trend and the total can't disagree about what a completed run or
  an unknown cost is. `bucket_start` is a pure function of a moment: a UTC day, or a UTC
  week from Monday.
- **An agent's budget is the workspace's reservation with one more comparison** (slice 4).
  Every ledger row of a background run names its agent. `SQLiteUsageStore.for_agent`
  returns the same store bound to an `AgentAllowance`, and its `reserve` adds up that
  agent's day and month inside the transaction that checks the workspace's budgets. The
  run's cap is the smallest of the three. The runtime is unchanged: it still only calls
  `reserve` and `settle` on the ledger it was handed. The worker looks at the agent's
  budget *before* a claim, and before a run is built for it (`_look_at_budget`, then
  `_for_agent` with the run's own provider), and passes over an agent with nothing left, so its tasks wait
  instead of being handed back until they fail. The look is a courtesy: the reservation,
  under the write lock, is what decides (`AgentBudgetExceeded`, code `agent_budget`).
- **`agents work` is `run-due` in a loop.** Each look is a whole start, so nothing is cached
  between tasks that a person could have changed. It waits in half-second pieces, asking the
  stop file before each, and ends on the stop file (exit 1) or Ctrl-C (exit 130). It holds no
  lock, connection or claim while it waits, opens no listener and starts no process.
- **Three smaller rules of the queue** (slice 2): the wait before a further attempt doubles
  each time (backoff, no jitter), an agent can be set to run one task at a time (checked in
  the claim, under the write lock), and an enqueue can carry a key that makes it happen once
  (a lookup and an insert in one transaction, backed by a unique index).
- **Why the code is in `memory/` and `cli/`.** Storage must be where SQL is allowed, and the
  worker needs the policy, the plugin loader, the budget and the stop file, which are wired in
  `cli/` and nowhere else. Nothing below `cli/` imports the registry or the queue
  (`tests/security/test_agent_security.py`).

## 11. Delegation between agents (ADR-0021)

```text
a person, at the CLI
  vanthor agents create lead --tool delegate --delegate-to math ─► asks ─► agents + audit record

vanthor agents run-due                                  (cli/worker.py)
  claim lead's task T, run 1
    the worker builds a `delegate` tool that holds T and its lease token   (agents/delegation.py)
    the model calls delegate(agent="math", task="...")
      registry: registered, exposed, granted by the policy, as for any tool
      memory/sqlite_delegation.py, one write transaction:
        T still claimed with this token?  math in lead's stored list?  enabled?  not above T?
        depth, per run, per task, per tree, per chain within bounds?  math without a budget?
          no  ─► delegation.refused audit record, and the model is told why
          yes ─► agent_tasks (child C) + agent_delegations (parent, run, root, payer, ceiling)
                 + task.enqueued audit record, actor `delegation`
    the run ends ─► finish: the run row is completed, T goes back to `queued`
  T is not due while C is queued or running
  claim C: math's configuration narrowed by the stored ceiling and by what lead may do now,
           paid by the tree's first agent
  claim T, run 2: a fresh run, shown C's objective and answer as delimited data ─► T completed
```

- **The model chooses a name, and nothing else.** Which agents exist for it is a list a
  person stored. What the child may do is computed, not asked for: the tools and
  pre-approvals both agents have, and the smaller of every limit (`memory.delegation.narrowed`).
  The ceiling is stored on the delegation and applied when the child runs, so a child of a
  child can only be narrower still.
- **The store decides, not the tool.** The tool is a thin adapter: it validates two
  arguments and calls `Delegations.delegate`. Every check is in one `BEGIN IMMEDIATE`
  transaction with the insert and the audit record, so two runs can't both take the last
  place in a tree. The child is inserted by `insert_task`, the queue's one insertion point.
- **Waiting is a property of the queue, not of a run.** The runtime can't suspend an
  execution, so the parent's run ends and its task is queued again without using up an
  attempt. "Not due while a child is unfinished" is a condition in the query that finds due
  tasks, and is checked again in `claim`. The cost: the second run starts from the
  beginning and remembers nothing of the first except what it delegated and what came back.
  ADR-0021, section 8 compares this with a child inside the tool call, a separate
  continuation task, and waiting for a runtime that can suspend.
- **One chain for triggers and delegations.** A delegated task carries its parent's
  `chain_root` and `chain_depth` (`insert_task(delegated_by=...)`), and a delegation into a
  chain of `MAX_CHAIN_TASKS` tasks is refused. Without this a trigger that answers a
  delegated task with a task that delegates again starts a new tree and a new chain each
  time round, and neither bound is ever reached (ADR-0021, section 14).
- **The ceiling is a snapshot, so it is not used alone.** The worker reads the delegations
  above a task (`lineage`) and narrows the run by the stored ceiling and by the current
  configuration of every agent above (`narrowed_by_tree`). An agent above that is switched
  off makes the task wait. A delegation that was withdrawn fails it. A row that can't be
  read fails it too, and is shown as `unreadable` by the views.
- **A task held by its tree is passed over as a task.** `next_due(skip_tasks=...)`: the
  worker keeps agents it can't set up and single tasks it can't start apart, so one
  delegated task that waits for its payer does not hold its agent's other work.
- **An answer from another agent is untrusted data.** It is cleaned of the workspace's
  secrets and then cut (`memory.delegated.prepared`), and rendered by the context builder in
  a frame with a per-request nonce that says what it is (`render_delegated`), the request
  and the answer each between delimiters of their own. It is a
  message, never part of the system prompt, and the tools, policy and limits of the run that
  reads it were fixed before it was read.
- **Budget.** `agent_delegations.payer_agent_id` is the agent the tree began with. The
  worker binds the ledger to it for every run in the tree.
- **Histories.** `agents tree` reads `agent_delegations` by its root. A row holds IDs, a
  keyed digest of the objective and the ceiling: no objective and no answer, so it can
  outlive a pruned task (shown as `removed`).
- **Schema.** Migration 11 adds the one table. A read-only store reads a version 10
  database as it is: the due query without the child condition, and no delegations.
- **Several children, and waiting (slice 2, ADR-0021 section 15).** One run may queue up to
  3 children (`MAX_DELEGATIONS_PER_RUN`). The bounds per task, tree and chain are unchanged.
  A delegation's row can carry `wait_until`: the store works it out from the asking agent's
  `wait_at_most_seconds` when the child is queued, and nothing updates the row afterwards.
  The due query and the claim hold a parent only for a child that is unfinished *and* still
  waited for. Nothing wakes a parent: the question returns it once the moment has passed.
  Past the deadline the look (`next_due`) still hands out a queued task below the parent
  first if it could start it: a deadline is for work that is stuck or running, not for
  work that stands behind its parent in the queue (section 16, M2). That is an order of
  the look, not a rule of the claim.
- **Cancelling down a tree.** `cancel_queued_below` (`memory/sqlite_agents.py`) walks
  `agent_delegations` from a task and cancels queued tasks, each with its audit record. A
  running task can't be stopped: it is marked (`_SQL_MARK_RUNNING` writes the reason into
  its `error_code` for as long as the run lasts), and nothing below it is touched yet.
  Two callers, both in that module. `cancel_tree` (a person's `agents cancel --tree`)
  walks everything, through tasks that are over. `_end_below`, called by `finish` and
  `recover_expired`, is narrow: for a task that completed, only the tasks it delegated
  itself whose deadline has passed and that nobody wrote to since its run was claimed,
  and never through a task that is over. A task that failed leaves its children
  (decision 12).
- **Not queued again for nobody.** When `finish` or `recover_expired` would put a
  delegated task back in the queue, it is cancelled instead, in the same write and with a
  `task.cancelled` record, if it carries a mark or if the task that delegated it has
  completed and its deadline has passed. What it delegated is cancelled with it (section
  16, M1).
- **Two names on a ledger row.** A delegated run's row has the paying agent in `agent_id`
  and the agent that ran it in `also_agent_id` (migration 12). An agent's budget is the sum
  of the rows that name it in either column, and the reservation admits a run against both
  in its one transaction (`for_agent(payer, also=runner)`, bound only by `cli/worker.py`).
- **Schema, again.** Migration 12 adds the two columns. A read-only store reads a version
  11 database as it is, with the statements of before the columns.
- **Verification (slice 3, ADR-0021 section 17).** `AgentConfig.verify_with` names the
  agent that checks what an agent delegates. In `finish` (`memory/sqlite_agents.py`), the
  write that completes a delegated task also inserts a task for that agent
  (`queue_verification`: a savepoint, so the ending is recorded whatever becomes of it)
  and a row in `agent_delegations` under the same parent, tree, payer and deadline, with
  `verifies` naming the work. Because it is such a row, everything of slice 2 applies to
  it unchanged: the parent is not due while it is unfinished and waited for, the cancel
  walks reach it, the worker finds its payer and its ceiling. Two counts leave it out
  (per run, per task: what a *model* may ask for) and two include it (tree, chain).
  `memory/verification.py` has the rules without SQL: the fixed objective, `parse_verdict`
  (the last line, with the token stored for this check, one of three words, no other
  mention of a verdict, else `unsure`),
  `checking_ceiling` and `for_checking` (no tool, no approval, no delegates). When the
  checking task completes, `finish` reads the verdict once and inserts it into
  `agent_verdicts` with a `verification.verdict` record. Nothing updates that table, and
  no statement that decides anything (due, claim, cancel, triggers) reads it. A checking
  task fires no trigger.
- **What a check and its parent are shown.** The worker hands the runtime the same
  `delegated=` it always did. For a check it holds the one task to check
  (`DelegatedResult.to_check`, from `subject_of`), and the context builder puts it under
  the header "WORK TO CHECK". For the parent, a child carries its `verification`, and the
  builder adds a `VERDICT` delimiter line with the harness's word and, between the
  lines, the checker's reason. The runtime did not change beyond two keys of an event.
- **Schema, a third time.** Migration 13 adds the column and the table. A read-only store
  reads a version 12 database as it is (`'' AS verifies`, no verdicts).
- **Proposed knowledge (slice 4, ADR-0021 section 18).** `AgentConfig.propose_knowledge`
  says that what an agent delegates is proposed. In `finish`, after the verification step,
  the write that completes delegated work calls `propose_answer`: a savepoint that inserts
  one row into `knowledge_proposals` (migration 14) with a `knowledge.proposed` record, or
  leaves a `knowledge.proposal_skipped` record with a reason (`empty`, `too_long`,
  `not_text`, `not_canonical`, `duplicate`, `queue_full`, `nobody_waits`, `asker_disabled`,
  `invalid`, `failed`). `memory/proposals.py` has the
  rules without SQL (the text's form, the bounds, the title, `shown_as_stored`). The text
  is prepared by the worker (`TaskOutcome.proposable`: a document's form first, secrets
  removed after that, section 18.10) and the store changes no character of it. The row is not a task: no
  statement of the queue names the table and no retrieval reads it.
  `memory/sqlite_proposals.py` has the reads and the two decisions. `accept` is one
  transaction: re-read under the lock, compare hashes, `store_document` (the one function
  that writes a document's rows, shared with `knowledge add`), mark the row decided and
  empty its text, append the record. Only `cli/proposals.py` calls it.
- **Conflicts (slice 4).** `memory/conflicts.py` is a pure function over the results a
  parent is shown: completed work children with the same request in canonical form (lenient)
  whose answers differ (`answers`, compared strictly: line endings and trailing white space
  aside), or whose equal answers were accepted and rejected
  (`verdicts`). `results_for` passes its results through `marked`, which puts the members
  of a group next to each other and numbers the group, and `tree` numbers groups across
  the tree. The context builder writes the mark on the result's first delimiter line.
  Nothing is stored, so nothing was migrated for it, and nothing that decides reads it.
- **Schema, a fourth time.** Migration 14 adds the one table. A read-only store reads a
  version 13 database as it is, and finds no proposals.
- **Why a package.** The tool needs `tools` (to be a tool) and `memory` (to reach the
  queue). `memory` may not import `tools`, and `cli` is wiring. `agents/` sits beside
  `runtime` and `plugins`, imports neither, and only `cli` imports it
  (`tests/security/test_security_invariants.py`, `tests/security/test_delegation_gate.py`).

## 12. Forge: assignments and the requirement gate (ADR-0022, slice 1)

v0.7 "Forge" is about engineering assignments: a person approves a requirement, agents
write code, a person reviews a pull request. **Slice 1 builds the first gate and nothing
behind it.** An approval is stored. No task is queued, no agent runs, nothing is written.

```text
vanthor forge repo add NAME --path DIR --writable 'src/**'     a person, once     GATE 0
        forge_repos                + forge.repo.registered
vanthor forge assign create NAME --title ... --requirement-file FILE
        forge_assignments (draft)  + forge.assignment.created
vanthor forge assign approve ID                                a person           GATE 1
        cli/forge.py   reads the rows with a store that can't write
                       reads the commit from DIR/.git      (forge/checkout.py)
                       prints the requirement as data, the repository, the commit,
                       the agents, the bounds. Asks a person at a terminal
                       (--yes is refused: ADR-0026, decision 13)
                       reads the commit again
        memory/sqlite_forge.py, one write transaction:
                       compares the text's hash, the registration's revision,
                       the agents, the checkout's holder
                       status = approved   + forge.assignment.approved
                       or: the step is undone + forge.refused (reason)
```

- **Three packages, one caller.** The types are in `memory/forge.py`, the store in
  `memory/sqlite_forge.py` (only `memory/sqlite.py` may import `sqlite3`), the `.git`
  reader in `forge/`. `cli/forge.py` and, since slice 3, `cli/forge_run.py` (12.2) are the only modules
  that import the store or the `forge` package, and the runtime and every tool know nothing
  of either.
- **States:** `draft → approved` (slice 3 adds the stages, 12.2), and any state `→ cancelled`. Every move is a person's
  command, and each statement names the state it sets and the state it leaves. The later
  slices add states (`planning`, `working`, ...), which is why the column has no `CHECK`.
- **A requirement is written once**, held to what a terminal draws, and printed between
  token-carrying delimiters behind a gutter, in rows the command breaks itself at 72
  columns. An approval is bound to the SHA-256 of the text that was printed, to the
  registration's revision and to each agent's revision.
- **One assignment per checkout**, by the store's check and by a unique index SQLite
  itself holds, across workspaces. A checkout inside another counts as the same one.
- **Patterns are matched two ways** (`path_matches` in `memory/forge.py`, called by
  nothing until slice 2): a writable pattern in exact case, with `*` never matching a
  hidden name, and a protected or unreadable pattern in any case, hidden names included.
- **Text is read as bytes.** Every statement of the store selects text columns as
  `CAST(... AS BLOB)` and decodes row by row, so one cell that is not UTF-8 is one row
  that is not valid.
- **No git.** Which commit is checked out is read from `HEAD`, a ref file or `packed-refs`,
  through plain directories only.

### 12.1 The change set and the file tools (slice 2)

```text
forge/tools.py   file_tools(changes, assignment, ...)   only cli/forge_run.py calls it (12.2)
    repo_list | repo_read | repo_search | repo_write
        |  memory/forge.py (pure):  why_not_path -> .git -> unreadable
        |                           -> all_protected() -> writable (default-deny)
        v
forge/files.py   checkout -> part -> part -> file: each opened from the one before,
                 O_NOFOLLOW, then fstat: a regular file with one name
        |
        v
memory/sqlite_forge.py   record_write, one step under the write lock:
                 the checks again -> forge_changes row + forge.file.written -> the file
                 or: the step is undone + forge.refused (a word, never the path)

vanthor forge changes ID | show ID | export ID --to FILE [--sha256 HASH]
        cli/forge.py -> forge/changeset.py assemble(): rows + the files as they are now
                     -> forge/diff.py: one patch, and its SHA-256
```

- **Dark.** The four tools are in no registry and no agent can be given one. The founder
  decides whether a model gets file tools at all (ADR-0022, decision 7).
- **A tool holds a protocol, not the store.** `Changes` (in `memory/forge.py`) can record
  one write and one refusal. It can't read a row, approve or name a state, so "only
  `cli/forge.py` imports the store" still holds with tools in `forge/`.
- **Three layers of confinement**, each a refusal and none a repair: how a path is
  spelled, which lists it is on, and what the file system really has there.
- **In place, not by rename.** An existing file is opened once, compared with the bytes
  the caller read, and replaced through the same descriptor. Nothing in `forge/` renames,
  removes or moves.
- **The change set** is rows that are inserted and never changed: both hashes of every
  write, and the text a file had before the assignment, once. The diff is that text
  against the file now, and only if the file still has the last row's hash.
- **What was shown is what is exported.** `show` and `export` build the patch with the
  same function. `show` prints its SHA-256 with it, and `export --sha256` writes nothing
  else. A file that changed outside VANTHOR is a named problem and nothing is exported.
- **A diff is untrusted text**, printed as a requirement is: made safe, a gutter on every
  row, a fresh token in the delimiter lines.

### 12.2 The dry run: stages, the plan gate and the worker (slice 3, off by default)

Everything here does nothing unless `VANTHOR_FORGE_RUNS` is set (`Settings.forge_runs`,
`False` by default), because whether a model gets file tools at all is the founder's
decision 7 (ADR-0022, section 17.1). And with it set, a stage runs only with the mock
provider or Ollama on this machine (decision 64), unless its repository is the one a
person marked as the sandbox: the founder decided decision 5 (repository text sent to a
model provider) on 2026-12-01 as "yes, sandbox repo only". `forge_run.provider_refusal`
asks `memory.forge.hosted_allowed` at both gates and before every run: marked now,
approved while marked, and the approval is of this registration (ADR-0022, section 19).
The mark is a boolean in the registration's document, written only by `forge repo
sandbox` with a `forge.repo.sandbox` record.

```text
vanthor forge assign approve ID          a person                       GATE 1
    planner's and coder's model on this machine? no -> refused before the question
    store.approve(start=True), one write:
        draft -> planning + a task for the planner + forge_stages(planning)
vanthor agents run-due                   the worker, like every task
    forge_run.prepare(claim, registry)
        forge_stages names this task? (a store that only reads)
                                       no -> an ordinary task, no file tool, nothing opened
        switch on? still in this stage? registration unchanged? model on this machine?
        no plugin tool of that name?
        store.check_base: the checkout's commit, read again (as below)
        -> repo_list | repo_read | repo_search into THIS run's registry, and no other tool,
           bound to this task and its lease token
        any "no": forge.refused + the assignment fails + the task ends, attempts or not
    the planner's answer is stored with its task (cleaned of secrets, as always)
    forge_run.settle_stages -> store.settle_stage(ID): reads its own rows
        planning -> plan_ready (the answer, unchanged, is the plan)  | failed
vanthor forge plan show ID               the plan as data, with its sha256
vanthor forge plan approve ID            a person                       GATE 2
    store.approve_plan, one write: the plan's hash, the registration, the coder AS SHOWN
                                   (its revision), the commit
        plan_ready -> working + a task for the coder + forge_stages(working)
vanthor agents run-due
    forge_run.prepare: as above, and BEFORE THE RUN the checkout's commit is read again
        store.check_base: not the approved commit -> checkout_moved, no run, and the
                          assignment fails in that transaction
                          else forge_stages.checked_at (once) + forge.base.checked,
                          and checked_run = the number of this run
        -> the four file tools; store.record_write refuses unless the task is the
           stage's, the lease token is the queue's current one, and checked_run is
           this run. The tools that read ask store.why_not_open before each call
    settle_stage: working -> ready (at least one row was written) | failed
vanthor forge show ID | export ID --to FILE --sha256 HASH      as in 12.1
```

- **A task is a stage's task because a row says so.** `forge_stages` (migration 17) holds
  one row per stage with the ID of the task the approval queued. Nothing else is asked.
- **The worker knows two functions.** `prepare` and `settle_stages` in `cli/forge_run.py`.
  The queue (`memory/sqlite_agents.py`) knows nothing of Forge: an assignment is moved by
  the forge store after the task ended, from stored rows, never by `finish` and never by a
  value a caller passes.
- **A tool needs a stored rule.** The four file tools are in no workspace's default
  policy (`cli/security.load_policy`): `VANTHOR_ALLOWED_TOOLS` is needed and is not
  enough, and a person stores each rule with `vanthor policy allow`.
- **A stage's run has the file tools and nothing else**, and the working stage is one task
  for the coder: no lead and no delegation yet.
- **Final states.** `failed` only takes a cancel. `ready` takes a cancel or, since slice
  5, a push (12.3). After `pushed` come the states of what a person's `forge sync`
  read (12.4). A failed assignment keeps its
  checkout until a person cancels it.

### 12.3 The push: one command, ten calls (slice 5)

```
vanthor forge repo github NAME --repo OWNER/REPO --token-env VARIABLE   a person, once
        forge_remotes (the variable's NAME)   + forge.repo.github
vanthor forge push ID                                                   a person    GATE 3
        cli/forge.py   checks, sending nothing: ready, the change set is what is in the
                       checkout, the repository is registered as approved, marked as the
                       sandbox and linked
                       reads the token: environment, else one line of ./.env
                                                            (config/envfile.py)
                       prints where to, the branch, the texts, the diff     -> asks
        memory/sqlite_forge.py   start_push: compares again under the write lock
                       forge_pushes (started)   + forge.push.started
        forge/github.py   push(): GET repository, base branch, base commit, base tree
                          compare with the change set: nothing is written if they differ
                          POST blobs, tree, commit (parent = approved base), ref vanthor/ID
                          POST pulls (draft: true)
        memory/sqlite_forge.py   finish_push: status = pushed
                       + forge.pushed + forge.pr.opened
                       or fail_push: + forge.push.failed (one word); the same command goes on
```

- **One module, one caller.** `forge/github.py` is the only code that opens a connection
  to GitHub, and `cli/forge.py` the only module that imports it. The worker, the runtime,
  the tools and the agents name nothing of it: no model can cause a request.
- **A list instead of a client library.** `CALLS` is a literal tuple of method and
  path templates, and `_call` refuses anything else. There is no PUT or DELETE on
  it, and since slice 6 one PATCH that is always sent with `force: false` (12.4), so
  "can VANTHOR merge or force-push?" is answered by reading fourteen lines.
- **`http.client`, not `urllib`**: one host constant, verified TLS, no redirect followed,
  no proxy read from the environment. The transport is a protocol (`send`), and the tests
  put an in-process fake GitHub in its place: no test opens a socket.
- **The intent is recorded before the first request**, and the outcome after the last.
  A push is several requests and not a transaction, so the design is "safe to run
  again": blobs and trees are named by content, a branch that exists is used only if it
  is exactly this commit, and a pull request that exists is recorded, never duplicated.
- **The token crosses one layer.** `cli/forge.py` reads it and hands it to the client it
  builds; the store's methods have no parameter for it and the tables no column.

### 12.4 CI results and fix rounds: read, never run (slice 6)

```
vanthor forge sync ID [--logs]                              a person, each time
        cli/forge.py   checks, nothing contacted: pushed, the sandbox, linked, a token
        forge/github.py   find_pushed(): a push that was started, found by reading only
                          read_checks(): GET branch, pull request, workflow runs, failed jobs
        forge/github_logs.py   only with --logs: GET the signed address, WITHOUT the token
        forge/ci.py   plain ASCII, credential shapes removed, cut to 8,000 characters
        memory/sqlite_forge.py   record_checks: forge_checks + the state
                       + forge.checks.read   (or fail_sync: + forge.sync.failed, one word)

vanthor forge fix ID                                        a person: gate 3b
        cli/forge.py   shows the stored failure text, asks at a terminal (--yes refused)
        memory/sqlite_forge.py   start_fix: checks_failed -> working, forge_rounds,
                       the coder's task (fix_objective)   + forge.fix.queued
vanthor agents run-due      the coder, then the reviewer: 12.2, unchanged
vanthor forge push ID       12.3, with one more commit: parent = the commit pushed before,
                            PATCH the ref with force: false, no new pull request
```

- **The dependency direction did not change.** `forge/ci.py` and `forge/github_logs.py`
  sit beside `forge/github.py` and are called by `cli/forge.py` only. The worker and the
  runtime learn of a fix round as they learn of any stage: a task in the queue.
- **Reading and writing are apart.** A sync calls functions that only make GET calls,
  and a test checks that by walking them. The one new write is in `push`, behind the
  same question as before.
- **The token and the log never meet.** The client holds the token and speaks to
  `api.github.com`. The log fetcher holds a signed address and speaks to GitHub's log
  storage. Neither module can do the other's job.
- **Untrusted text has one path, in one order**: whole names and whole logs into
  `ci.failure_text`, which makes them plain (`ci.log_text`), takes out the known
  secrets, then the credential shapes (`ci.scrub`), and only then cuts. Nothing is cut
  before the clean and nothing changed after it. Then the store's own check, and then
  either `_print_data` (a person) or `fix_objective` (the coder). Counts and words of fixed sets go everywhere else.
- **A fix round is the same machinery walked again**: the coder's stage, the review,
  the push. Their rows are written again, not added (ADR-0022, decision 134), which
  is why migration 20 only adds `forge_checks` and `forge_rounds`.

### 12.5 The operator view (ADR-0024, sections 7 and 18)

```text
vanthor status | vanthor inbox          cli/status.py: constructs no store, writes nothing
  ├─ cli/worker.read_store ─► SQLiteAgentStore(read_only).overview / list_agents / list_tasks
  ├─ memory/sqlite_usage    ─► read_status, read_report, read_chain_use, read_agent_periods
  ├─ memory/sqlite_overview ─► read_schema_version, read_workspaces (--all-workspaces)
  └─ handed in by cli/main.py:  cli/forge.waiting, cli/proposals.waiting
                                (each opens its own store for reading only),
                                and the stop command's question (one lstat)
```

Every arrow is a database opened with `read_only=True`: SQLite opens the file itself for
reading only (`mode=ro` in a URI, with `PRAGMA query_only` on top, and no `prepare`;
decision 63). Nothing is created or migrated, an older file is read at its version, and
tests compare the file's bytes before and after for each schema version, beside a
journal a crashed writer left and beside a write-ahead log. After a writer stopped
mid-write a look fails and says so: `recover` in `memory/sqlite.py` repairs, and the
worker calls it before its first look. The view decides
nothing: the inbox names the command that shows a thing and the commands that answer it.
It prints counts, IDs and what a person typed, never a model's text. Nothing listens
(decision 7), and `--json` is what a later reader would read. The "routes used" line
counts runs that have usage lines of more than one route of a chain: a count of runs, and
a lower bound (decisions 56 and 67).

### 12.6 Workspaces as tenants (ADR-0024, sections 9 and 9.5)

**A role is a recorded rule for honest use, not a security boundary.** There is no
authentication: the account is what the environment reports, and the database is a file.

```text
vanthor <any command>
  cli/main.main
    └─ cli/members.check(args)           once, before _dispatch
         ├─ NEEDS[command]               what the command needs: one word (unclassified: admin)
         ├─ memory/sqlite_members.read_membership     read-only, no migration
         │     no list ─────────────────► the command runs, as before lists existed
         ├─ memory/members.may(role, need)             the table MAY, nothing configurable
         │     no  ─► error, a `role.refused` record, exit 1
         └─ yes ─► set_role_in_force(actor, scope, role)
                      └─ memory/sqlite_security.append_record adds `actor_role`
                         to every record this person causes in this workspace

a gate (forge assign approve | plan approve | push | fix, proposals accept)
  the store, under its write lock: four_eyes(connection, scope) and
  same_account(actor, who created or queued it) ─► refused, recorded

vanthor audit export --to FILE     SQLiteSecurityStore.export_records: rows read under the
                                   write lock, memory/audit_export.render (bytes, "\n"),
                                   cli/outfile.write_new (O_EXCL), FILE.manifest.json,
                                   then the `audit.exported` record: one write
vanthor audit verify FILE          memory/audit_export.parse + verify_run. No database
vanthor audit retention            a number in workspace_rules. Reported. Deletes nothing
vanthor report TASK | --assignment ID --to FILE
                                   cli/report.py: read-only stores, the audit rows that
                                   name it, cli/forge.report_facts handed in by main.py.
                                   No provider, no runtime: no model writes a report
```

Migration 24 adds `workspace_members`, `workspace_rules` and one column,
`agent_tasks.queued_by`. No table of this slice is read by a tool, the runtime or
anything outside `cli/` and `memory/`.

## 13. Deliberately not built yet

What *is* built, with dated evidence and the owner of each gap, is in the
[capability matrix](docs/development/capability-matrix.md). This list was checked against the
code on 2026-12-16 (Phase 1, B12): Bedrock, the assistant's summaries, audit export, per-agent
budgets and the retention of tasks and their events had been built and were still listed here.

More hosted providers (Anthropic, Bedrock and OpenAI-compatible endpoints exist), extended thinking, prompt caching and image input for the Anthropic
adapter (ADR-0014 section 7), retry backoff, an async HTTP client for Ollama streaming, a PostgreSQL store for sessions and knowledge, a vector index (retrieval scans every stored vector), ingestion of PDF, HTML or code, retrieval that uses the conversation as well as the objective, a knowledge tool the model can call, summarizing or
compacting the history of a plain run (the assistant summarizes the older turns of `vanthor chat`: ADR-0024), session and knowledge retention and encryption at rest,
an HTTP API, sandboxed code execution, spending limits
per user across workspaces, routing with health memory. From the v0.4 plan
(ADR-0018, ADR-0019): a file and network sandbox for the plugin host, resource limits for it, ending a plugin's process tree on Windows, a secret store other than environment variables
(keyring), authentication, killing a built-in tool that is running, plugin event handlers and integrations, policy rules per agent or
per argument, and anchoring the audit log outside the machine that writes it (`vanthor audit export` exists). From the v0.5 plan (ADR-0020): schedules in
local time or with cron syntax, an end date or a maximum number of firings for a schedule,
passing a task's result to the task a trigger queues, a rate limit for triggers, per-agent policy
rules, an agent's own memory across tasks, an approval that waits for a person across runs
(`vanthor inbox` shows what waits and decides nothing), and a check of stored agents against
the audit log. From the v0.6 plan
(ADR-0021): a share of the budget per child or a cost limit per tree, cancelling the
children of a parent that failed, stopping a child that is running when its parent stops
waiting, checking the final answer of the task a person queued, a verifier with tools, a
rule that a task does not go on without a verdict, an agent's own tool for proposing
knowledge, proposing the answer of the task a person queued, retention of decided
proposals, a comparison of answers by meaning, the harness or a model resolving a conflict,
agent templates, agent-to-agent messages, and delegation from `vanthor run`. From the v0.7 plan
(ADR-0022): the reviewer's run, a lead that delegates coding steps, a second plan, a retry
of a failed assignment, reading checks that are not GitHub Actions workflows, a push
to any repository but the sandbox, a push from behind a proxy, and `forge repo update`.
(The planner's and the coder's runs, the plan gate and the review are built and off by
default: 12.2. The push and the draft pull request are built: 12.3. Reading CI results
and fix rounds are built: 12.4.) Each has a home in the
roadmap, and none of them requires changing the loop's contract.
