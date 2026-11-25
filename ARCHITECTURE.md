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
                 └──────┬───────┘
                        │
                 ┌──────▼───────┐
                 │  runtime/    │  VANTHOR CORE: execution record, state machine, agent loop
                 └──┬──┬──┬──┬──┘
       ┌────────────┘  │  │  └───────────────┐
┌──────▼─────┐ ┌───────▼┐ ┌▼──────────┐ ┌────▼──────────┐
│ context/   │ │gateway/│ │ tools/    │ │ security/     │   + observability/ (events)
│ what model │ │ model  │ │ registry, │ │ default-deny  │   + config/ (settings)
│ sees       │ │ calls  │ │ execution │ │ policy, appr. │
└──────┬─────┘ └───┬────┘ └────┬──────┘ └───────┬───────┘
       └───────────┴───────────┴────────────────┘
                        │
                 ┌──────▼───────┐
                 │   core/      │  messages, errors: no internal dependencies
                 └──────────────┘
```

**Rule:** imports only flow downward. `gateway/`, `tools/` and `security/` never import `runtime/`.
That keeps the loop the *only* place where they meet, and keeps each one testable on its own.

## 2. Modules

| Module | Subsystem (FOUNDATION §5.2) | Responsibility | Key types |
|---|---|---|---|
| `core/` | Core | Provider-independent conversation primitives and the error hierarchy | `Message`, `ToolCall`, `ToolResult`, `Usage`, `VanthorError` |
| `gateway/` | Gateway | The provider interface and its adapters. Only adapters may import provider SDKs | `ModelProvider`, `ModelRequest`, `ModelResponse`, `ToolSpec`, `OllamaProvider`, `ArithmeticMockProvider`, `ScriptedMockProvider`, `build_provider` |
| `tools/` | Nexus (initial) | Tool definitions, registration, argument validation, timed execution, result normalization | `Tool`, `ToolRegistry`, `RiskLevel`, `calculator_tool` |
| `security/` | Sentinel (initial) | Permission policy (default deny) and human approval | `PermissionPolicy`, `AllowlistPolicy`, `Approver`, `DenyingApprover` |
| `context/` | Memory (initial) | Assembles each model request: system prompt, history, tools | `ContextBuilder` |
| `runtime/` | Core | Execution lifecycle, explicit state machine, bounded loop, limits, cancellation | `AgentRuntime`, `Execution`, `ExecutionState`, `ExecutionLimits`, `CancellationToken` |
| `observability/` | Sentinel / Command | Structured events and pluggable sinks | `Event`, `EventType`, `EventBus`, `ConsoleSink`, `JsonlSink`, `MemorySink` |
| `config/` | — | Validated settings from `VANTHOR_*` environment variables | `Settings` |
| `cli/` | Terminal (initial) | The `vanthor` command and demo scenarios | `main()` |

*(planned)* `sessions/` and `memory/` (v0.3), `plugins/` (v0.4), `agents/`, `events/` bus and
`scheduler/` (v0.5), `forge/` (v0.7), `api/` (v0.2). These get created when their first real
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
                │                                     │   5. execute with timeout → result / error result
                │      ◄──────────── results appended ┘
                │
   any step ────┴─► FAILED (provider / invalid response) | TIMED_OUT | CANCELLED
                    | BUDGET_EXHAUSTED (iterations / tool calls / tokens)
```

Key design choices:

- **Two kinds of failure.** A bad *tool call* (unknown tool, bad arguments, denied, crashed, timed
  out) becomes an **error result returned to the model**, so it can recover. A bad *execution*
  (provider down, malformed response, exhausted limits) **ends the run** in a terminal state with a
  machine-readable `error_code`.
- **Bounded by construction.** `max_iterations`, `max_tool_calls`, `max_total_tokens` and a
  wall-clock `timeout_seconds` (via `asyncio.timeout`) together guarantee termination. Per-tool
  timeouts sit inside the global one.
- **Explicit state machine.** Legal transitions live in one table (`runtime/state.py`). An illegal
  transition raises, and every transition emits an event (ADR-0006).
- **Validation before authorization.** Arguments are parsed into the tool's Pydantic model before
  the policy sees them, so policies decide on typed and validated data, never on raw model output.
- **Async core.** The loop is `async`, so timeouts and cancellation are real and streaming
  providers and the FastAPI interface (v0.2) fit naturally. Sync tool handlers run in a worker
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
| `mock` | `gateway/mock.py` | none | Deterministic. The default, used by CI and the demo |
| `ollama` | `gateway/ollama.py` | Ollama `POST /api/chat` | Standard library only (`urllib` in a worker thread). Non-streaming. No redirects, no proxies, `http`/`https` only, response size capped |

**Selection is configuration.** `gateway/factory.py` turns a `ProviderConfig` (built by
`Settings.provider_config()` from `VANTHOR_PROVIDER`, `VANTHOR_MODEL`, `VANTHOR_OLLAMA_BASE_URL`
and `VANTHOR_PROVIDER_TIMEOUT_SECONDS`, or the CLI's `--provider` and `--model`) into a provider.
The factory takes its own config type rather than `Settings` because `config/` imports `runtime/`
and `gateway/` must not.

The runtime applies bounded retries (`max_provider_retries`) and treats every response as
untrusted. It checks the role, rejects `tool_use` responses with no calls, and rejects empty answers.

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
- **Untrusted content.** The system prompt marks tool results as data, and nothing a model or tool
  emits can change policy, limits or exposed tools during a run. `tests/security/` enforces these
  invariants, plus "no eval/exec/subprocess/pickle in src".

## 6. Observability

Each execution emits a strictly ordered `Event` stream (`sequence` 0..n, UTC timestamps, the
execution ID). Rendering is a sink concern. `ConsoleSink` prints the tagged lines you see in the
CLI, `JsonlSink` writes an audit log, and `MemorySink` drives tests. A failing sink can never break
an execution. Later sinks will write to the database and feed Mission Control.

## 7. Deliberately not built yet

Hosted providers (Anthropic, OpenAI), streaming, persistence, sessions across runs, memory retrieval, plugins, agents,
an HTTP API, a scheduler, multi-agent orchestration, sandboxed code execution, cost tracking in
currency. Each has a home in the roadmap, and none of them requires changing the loop's contract.
