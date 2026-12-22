# ADR-0012: Usage and cost accounting, and basic model routing

- **Date:** 2026-11-25
- **Status:** Accepted
- **Deciders:** claude, under the founder's delegation for the v0.2 milestone. Merging the pull
  request that introduces this ADR is the founder's confirmation. The points the founder should
  look at first are listed under "Decisions to confirm".

## Context

v0.2 ("Intelligence gateway") lists token tracking, cost tracking and basic model routing. After
ADR-0011 VANTHOR can talk to more than one provider, which raises three questions the mocks never
forced:

- **How much did a run use?** `Execution.usage` was one running total. With more than one model in
  play, a total can't answer "which model used it".
- **What did it cost?** Tokens are not money. Prices differ per model and per direction (input and
  output), they change, and for a local model the honest price is zero. Some models will have no
  known price at all.
- **Which model should answer?** A cheap local model is fine for most turns, some models can't
  call tools, and a provider that is down shouldn't end a run if another one is configured.

Constraints: Pydantic is the only runtime dependency. `gateway/` must not import `runtime/` or
`config/`. Adapters classify failures and never retry (ADR-0011), and the runtime owns one bounded
retry budget (`max_provider_retries`, ADR-0004). No agent framework, and no learned behaviour: the
founder has to be able to predict what the harness will do from its configuration.

## Decision

### 1. One ledger per execution, recorded in one place

`UsageLedger` (`gateway/accounting.py`) adds up the `Usage` of every model response in an
execution, broken down by **(provider, model)**. The runtime records into it at exactly one point:
the moment `_invoke_model` receives a `ModelResponse`, *before* the response is validated.

- **Before validation**, because the tokens were spent even if the runtime then rejects the answer
  (for example `tool_use` with no tool calls). Counting only accepted responses would under-report.
- **Keyed by what answered**, not by what the runtime asked for. With routing the runtime asks
  "router" for the model "auto", and something else does the work. The price depends on who did
  the work.
- **"What answered" is the model the adapter was asked for, never a name the server sends back.**
  The router rewrites the request to the route's model, the adapter reports that model, and the
  ledger is keyed by it. The Ollama adapter ignores the `model` field of the reply. The name
  selects the price, and a server that could choose the name could choose its own price: answer
  as a model the operator priced at `0`, and a paid call is reported as free and passes
  `max_cost = 0`. Every adapter for a remote server must follow this rule (see Amendments).
- **`Execution.usage` is now derived from the ledger** (a read-only property) instead of being a
  second counter. The `max_total_tokens` budget, the events, the JSON summary and the cost all
  read the same numbers, so they can't drift apart.
- `model_calls` counts responses received. A failed attempt isn't counted as a call, but if it may
  have cost something it is recorded as *unmetered* (section 3). `iterations` still counts loop
  turns.
- **Accounting never ends a run with an exception.** Token counts are bounded (`MAX_TOKEN_COUNT`,
  10^15, on `Usage` and on the ledger as a whole). An adapter that is sent a larger count rejects
  the response (`invalid_model_response`), and if recording or pricing fails anyway the run ends
  as `failed` with the code `accounting_error` and an unknown cost.

The types live in `gateway/` and the *recording* lives in `runtime/`. Token accounting and cost
tracking are gateway responsibilities (FOUNDATION §5.2), and `config/` needs to load a price table.
But only the runtime knows which execution a response belongs to, so a provider can't attribute
usage on its own.

### 2. Prices come from the operator, in a `PriceTable`

VANTHOR ships **no prices**. A `PriceTable` holds a currency code and a list of entries, each with
`model`, an optional `provider`, `input_per_million` and `output_per_million`. It is loaded from
the JSON file named by `VANTHOR_PRICE_TABLE`, or built in code and passed to
`AgentRuntime(prices=...)`. See `docs/examples/price-table.json`.

- **Why not built-in prices?** They change without notice, they differ by contract and region, and
  a stale number in the source would be reported with the same confidence as a correct one.
- **Per million tokens** because that is the unit vendors publish, so the table can be checked
  against a price page by eye.
- **Lookup is exact**: the entry for this provider and model if there is one, otherwise the entry
  for the model with no provider, otherwise nothing. The provider-specific entry is how the same
  model can be free on Ollama and paid when hosted. No prefix or wildcard matching: a near miss
  (a tag such as `:latest`, a dated alias) stays unknown and the report names the exact
  `provider/model` to add.
- One currency per table. VANTHOR doesn't convert currencies.

### 3. Unknown is `None`, never zero

`PriceTable.cost_of()` returns a `CostReport`:

| Situation | That model's cost | `total` |
|---|---|---|
| Model has a price, all token counts reported | exact amount | sum, if every model is known |
| Model has no entry in the table | `None`, reason `no_price` | `None` |
| Model is priced above zero, and a call reported zero input or output tokens | `None`, reason `usage_missing` | `None` |
| Model is priced above zero, and a call may have been served without becoming a response | `None`, reason `usage_missing` | `None` |
| Model is explicitly priced at `0` | `0` (even if counts are missing) | unaffected |
| No model responded at all | n/a | `0` |

A total that silently left something out would look like a total and be an undercount, so one
unknown model makes the whole total unknown. `known_subtotal` still reports the part that is known,
labelled as a lower bound.

"Free" is a claim someone has to make by writing `0` in the table. This is why the default demo
prints `cost unknown (no price for mock/mock-arithmetic-1)` instead of a comforting `0`: nobody has
said what it costs.

`usage_missing` exists because adapters map a missing token count to `0` (ADR-0011). Every real
call has at least one input token and one output token, so a zero on either side means "not
reported". Multiplying a price by a count we know is wrong would be a made-up number.

**A call that may have cost something without becoming a response is unknown too.** The runtime
records an *unmetered* entry (no call counted, `unmetered_calls` + 1) when:

- a stream had started and never finished (ADR-0013 section 8), with whatever counts it reported;
- the provider says the request went out and the answer was lost: a read timeout, a connection
  cut after the request was sent. Adapters mark these with `ProviderError(unmetered=True)`;
- an answer arrived but couldn't be used (`invalid_model_response`), or the provider failed in a
  way nobody classified;
- the run was stopped (time limit, cancellation) while a call was in flight.

It records nothing when the provider says no work can have happened: the connection was refused,
or the server answered with an error status. Whether a provider bills for a 429 or a 500 is not
something VANTHOR can know, and these are the cases where the common answer is "no".

The alternative, the original wording of this section, was "the cost covers responses VANTHOR
*received*". It had the wrong failure mode. A paid call that timed out and was retried would show
up as the cost of the retry alone, reported as a plain number, and `max_cost` would never see the
lost attempts. An unmetered entry makes the total unknown instead, and `max_cost` fails closed on
unknown. For a free model nothing changes: free is free, however many calls went unmetered.

Behind a router, a lost call is recorded under the *route's* provider and model (the router adds
them to the error it re-raises), not under `router/auto`, which has no price and would make even
an all-local configuration report an unknown cost after one timeout.

### 4. `Decimal`, not `float`

Prices and costs are `decimal.Decimal` from the file to the report.

- `0.1 + 0.2 == 0.30000000000000004` in binary floating point. Each error is tiny, but costs are
  sums of many small products, they get compared against a limit, and they end up in reports that
  are compared with an invoice. Money arithmetic should be exact.
- The price file is parsed with `json.loads(parse_float=Decimal)`, so `0.15` in the file is exactly
  `0.15`. With the default parser it would already be `0.1499999999999999944…` before any
  arithmetic.
- Arithmetic runs in a `decimal.Context` with 60 digits and the `Inexact` trap set. A result that
  would need rounding raises instead of being rounded quietly. Dividing by a million is done with
  `scaleb(-6)`, which moves the decimal point and can't round.
- "Raises instead of rounding" is only safe if it can't be triggered from outside. Prices are
  bounded by the table's validation (18 digits). Token counts come from a provider's server, and
  Python integers have no upper limit, so they are bounded too (section 1). With both bounded, the
  largest possible product has under 40 digits and the trap can't fire.
- In JSON and events, amounts are **strings** (`"0.00016"`), never numbers. A JSON number is read
  back as a float by most consumers, which would reintroduce the problem at the last step.

### 5. `max_cost` is an execution limit now; spending *policy* stays in v0.4

`ExecutionLimits.max_cost` (`VANTHOR_MAX_COST`) ends a run as `BUDGET_EXHAUSTED` with the code
`max_cost` once the cumulative cost passes it. It is checked after every model response, next to
`max_total_tokens`.

FOUNDATION lists "spending limits" under v0.4. That is kept, with a line drawn between two things:

- **A per-execution cost cap** is the money-denominated twin of `max_total_tokens`. It needs no
  identity, no persistence and no approval flow, and the moment a paid provider lands (the next
  v0.2 slice) a runaway loop costs real money. It belongs with the other execution limits, now.
- **Spending limits as policy** (per user, per workspace, per day, with approval to exceed) need
  authentication, persistence and the approval system. Those are v0.3 and v0.4 work.

Semantics:

- **It fails closed.** If `max_cost` is set and the run's cost is unknown, the run ends as
  `BUDGET_EXHAUSTED` with the code `cost_unknown`. A limit that can't be evaluated must not behave
  like "no limit". `Settings` also refuses `VANTHOR_MAX_COST` without `VANTHOR_PRICE_TABLE` at
  startup, since that combination can only ever end that way.
- **It is asked before each call** (since 2026-12-21, see Amendments). A call that could take the
  run past the limit is not made. Until then this bullet read "It can overshoot by one call": the
  cost of a call is only known after it returns, and estimating before the call was taken to need
  a tokenizer per provider. An upper bound needs none.
- `max_cost = 0` means "free models only".

### 6. Routing is a provider that wraps providers

`RoutingProvider` (`gateway/routing.py`) implements `ModelProvider` and holds an ordered list of
`Route(name, provider, model, supports_tools)`. The runtime calls it like any adapter.

The rules, all of them declared:

1. **Order is preference.** The first route is the default. Listing the cheapest adequate route
   first is how "route by cost" is expressed.
2. **Capability.** A request that offers tools is only sent to routes with `supports_tools`. If no
   route qualifies the router raises a non-retryable `ProviderError`. It never drops the tools and
   sends the request anyway.
3. **Fallback** to the next eligible route happens only after a retryable `ProviderError` (next
   section).

The router rewrites `request.model` to the route's model and stamps the response with
`ModelResponse.provider`, the name of the adapter that answered.

**Why a provider wrapper and not logic in the runtime?** The v0.2 release gate is "the same
workflows across providers with no core changes". If the loop chose providers, every routing rule
would be a change to the most safety-critical file in the project, and the loop would have to know
what providers exist. As a wrapper, routing is tested by the same contract suite as any adapter
(two router drivers pass `tests/contract/` unchanged), it composes (a route can be another router),
and a deployment that doesn't want routing doesn't have it in the call path at all.

Configuration: `VANTHOR_PROVIDER=router` plus `VANTHOR_ROUTES_FILE` pointing at a JSON list of
routes (`docs/examples/routes.json`). The model the runtime nominally asks for is then the label
`auto`, and `VANTHOR_MODEL` is not used.

### 7. One retry budget: fallback is driven by the runtime's attempt number

This is the subtle part. If the router looped over its routes internally, there would be two
budgets (routes × `max_provider_retries`) that multiply, and the inner attempts would be invisible
in the event log. ADR-0011 rejected exactly that for adapters.

Instead:

- `ModelRequest` gains `attempt` (default 1). The runtime sets it to 1, 2, 3… as it retries one
  model invocation. Adapters ignore it.
- The router makes **exactly one provider call per `complete()`**. It sends attempt *n* to the
  *n*-th eligible route, wrapping around: `eligible[(attempt - 1) % len(eligible)]`.
- When that call fails, the router re-raises with the same `retryable` flag and the route named in
  the message. It doesn't decide whether to try again.

So the runtime's existing loop is the only loop. A fallback happens *because the runtime retried*,
`max_provider_retries` is the only number that bounds attempts, and every attempt already has its
`model.invoked` and `model.retry` events. The router is a pure function of (request, attempt): it
keeps no state, so it is deterministic and safe to share between concurrent executions.

Consequences worth knowing:

- With the default `max_provider_retries = 1`, one fallback is reachable. A three-route chain needs
  `VANTHOR_MAX_PROVIDER_RETRIES=2`. This is on purpose: the number of attempts is something you
  set, not something that grows when you add a route.
- With a fallback configured, a transient failure is retried on the *next* route, not the same one.
  With a single route, attempt 2 goes to the same provider, which is the pre-routing behaviour.
- A **non-retryable** error (bad API key, unknown model) does not fall back. That is a
  configuration problem on the preferred route, and quietly serving every request from a more
  expensive fallback would hide it.
- An `InvalidModelResponse` does not fall back either, consistent with the runtime never retrying
  it.
- Each loop iteration starts again at attempt 1, so the preferred route gets the first try every
  time. There is no "circuit breaker" memory in v0.2.

### 8. Observability

- `model.responded` now carries `provider` and `model`: who actually answered. The console line
  shows them (`[MODEL] ollama/llama3.2 responded: …`).
- `model.retry` messages name the failed route: `route 'local' (ollama/llama3.2): …`.
- A new `usage.reported` event is emitted once per execution, just before the terminal event, with
  the totals, the per-model breakdown and the cost report. The terminal event stays last and keeps
  its flat counters, plus `model_calls`.
- `vanthor run --json` gains `provider`, `model`, `model_calls`, `usage.total_tokens`,
  `usage.by_model` and `cost`.

## Alternatives considered

| Option | Why not |
|---|---|
| Built-in price list for known models | Goes stale silently, and inventing vendor prices in source is exactly the kind of confident wrong number this ADR is trying to prevent |
| Unknown model costs `0` | Indistinguishable from "free". A report that says 0 when it means "no idea" is worse than no report |
| `float` for money | Inexact for decimal fractions, and the errors add up across many small products and comparisons with a limit |
| Integer micro-units (for example millionths of a cent) | Exact, but the unit has to be chosen in advance, and per-token prices already need more precision than any convenient unit. `Decimal` needs no such choice |
| A `MeteredProvider` wrapper that does the accounting | A provider doesn't know which execution a call belongs to, and the budget check has to happen in the loop anyway |
| Keep `Execution.usage` as its own counter beside the ledger | Two sources of truth for the number a budget depends on |
| Routing logic inside `AgentRuntime` | Changes the core for every routing rule and breaks the v0.2 release gate's "no core changes" |
| Router loops over its routes internally | Two multiplying retry budgets, and attempts hidden from the event log |
| Router keeps "which route failed last" state | Shared mutable state between concurrent executions, and behaviour that depends on call history instead of configuration |
| Fall back on non-retryable errors too | Hides a misconfigured primary behind a (possibly paid) fallback |
| Routing by request content, token count or a classifier model | Not predictable from configuration. Explicitly out of scope: no ML-based routing |
| Routes in an environment variable (inline JSON or a mini-syntax) | Model names contain `:` and `/`, and quoting JSON in a shell is error-prone. A file can be read, diffed and reviewed |
| Defer `max_cost` entirely to v0.4 | The first paid adapter arrives in v0.2. A cost cap that exists one milestone after the cost does is late |

## Consequences

- `ModelRequest.attempt` and `ModelResponse.provider` are additions to the gateway interface. Both
  have defaults, so existing adapters and the contract suite are unchanged.
- The event stream has one more event (`usage.reported`) and `model.responded` has two more
  fields. Consumers that matched the exact sequence need updating (one test did).
- The console output changes: the `[MODEL] … responded` line names the provider and model, and
  there is a `[USAGE]` line. `--quiet` output is unchanged.
- Exact matching is against the model name in the configuration (`VANTHOR_MODEL` or the route's
  `model`), because that is the name adapters report. An alias the server resolves to a dated
  name is priced under the alias. Two aliases for one model need two entries.
- `max_cost` with a provider that omits token counts ends runs as `cost_unknown` unless the model
  is priced at `0`. That is the fail-closed behaviour working, but it will surprise someone.
- Routing has no health memory. A route that is down costs one failed attempt per iteration until
  it is removed from the routes file. A circuit breaker is a reasonable later addition and would
  need its own decision about shared state.
- Cost is per execution only. Totals across executions need persistence (v0.3).

## Decisions to confirm

1. `max_cost` ships in v0.2 as an execution limit, with workspace-level spending policy left in
   v0.4 (section 5).
2. `max_cost` fails closed on an unknown cost, with the code `cost_unknown` and the state
   `BUDGET_EXHAUSTED` (section 5).
3. Fallback is tied to the runtime's retry budget, so the default configuration reaches one
   fallback (section 7).
4. Non-retryable errors do not fall back (section 7).
5. The built-in mock is *not* priced at zero by default, so the default demo reports its cost as
   unknown (section 3).

## Security implications

- Model and provider names in the ledger are passed through `clip_detail()` (control characters
  removed, length bounded) when recorded, whatever their source.
- A provider's server controls two things that reach accounting: the token counts and, if an
  adapter let it, the model name. Counts are bounded and an absurd one rejects the response. The
  name is not taken from the server at all. A server can still under-report its counts, which no
  client can detect, and a zero is treated as "not reported".
- The price table and routes file are operator configuration. They are still read with a size cap
  and strict JSON, unknown keys are rejected, and validation errors name the location of a problem
  without echoing the file's contents.
- The router can only reach providers the operator listed. Routes name leaf adapters, so
  configuration can't nest routers. A model can't influence routing: the only request properties
  the router reads are "are tools offered" and the attempt number, and both are set by the runtime.
- `max_cost` failing closed means a missing price can stop work but can't cause unbounded spending.
- Nothing here gives the model a way to change limits, prices or routes during a run.

## Amendments

### 2026-11-25: review hardening

An independent review of the v0.2 milestone found four problems in this ADR's area. The sections
above have been updated in place, and this is the list of what changed and why.

1. **A hostile token count could crash a run.** `prompt_eval_count: 10**70 + 1` for a priced model
   made the exact-arithmetic context raise `decimal.Inexact` outside any handler, so the exception
   left `AgentRuntime.run()` and the execution stayed `RUNNING`. Token counts now have an upper
   bound, accounting failures end the run as `failed` / `accounting_error`, and `run()` has a
   last-resort handler (`internal_error`) so no exception can leave an execution non-terminal
   (sections 1 and 4).
2. **A call with no reported usage looked free.** See "A call that may have cost something" in
   section 3. This replaces "the cost covers responses VANTHOR received".
3. **The server could choose its price** by naming a model that is priced at zero. The ledger is
   now keyed by the model the adapter was asked for (section 1).
4. `ProviderError` gained `unmetered`, `provider` and `model`. All three have defaults, so existing
   adapters are unchanged, but **an adapter for a paid provider must set `unmetered=True` on
   timeouts and cut connections**, and the contract suite checks it for every driver that produces
   real transport failures.

Decisions the founder should confirm:

- An unusable answer and a run stopped mid-call make a priced model's cost unknown. That is the
  cautious reading. It means `max_cost` can end a run as `cost_unknown` after a single provider
  timeout on a paid model.
- Error statuses (429, 5xx, 4xx) and refused connections are treated as "nothing was spent".
- The server-reported model name is ignored for accounting rather than compared with the request
  and flagged on a mismatch. Ignoring it is simpler and can't be got wrong per adapter. The cost
  is that the name a server resolved an alias to is no longer visible in the report.

### 2026-12-21: the limit is asked before a call (Phase 1, B10 part A)

**What was wrong.** `max_cost` was compared with the run's cost after each model response. The
call that crossed the limit had been made and paid for. "Over by one call" has no fixed size: one
call of a large model with a long answer can cost more than a small limit. The review ran it: a
limit of 5 and a day's budget of 10, a first call that cost 15, and a day that ended 5 below zero
(`docs/devlogs/2026-12-21.md`). The handoff asks for "reserve before each paid call".

**The rule now.** Before every model call, a provider retry included, the runtime computes the
most the call can cost and compares: what the run has spent, plus that, must not be more than the
limit. If it is, the call is not made and the run ends as `BUDGET_EXHAUSTED`.

**The bound is one that already existed.** Since the slice 2 review a call that was lost in
flight is charged its worst case (`AgentRuntime._worst_case`): every byte of the serialized
request counts as one input token, 2,048 tokens are added for what a host puts around a request,
the whole output limit counts as used, and the price is the highest among the models that may
answer. B10 asks the same function before the call. So nothing new is estimated, no tokenizer is
added, and the two uses can't disagree: a call that was allowed can't be charged more, when it
is lost, than the room it was allowed into.

**What the bound costs.** It is high on purpose, so a run stops with money left that a real call
would not have used. At 1.00 per million input tokens and 3.00 per million output tokens, a 20 KB
request with an output limit of 8,192 has a bound of about 0.05, where a typical call of that
size costs under 0.01. A limit therefore needs room for one call's bound, not one call's cost. A
limit below that makes no call at all. The alternative that keeps a run going longer, lowering
the next call's output limit to what the money allows, was not taken: a model cut off in the
middle of an answer produces broken tool calls, and the run spends its last money on nothing.

**A model with no price is not called under a limit.** Before, it was called once, and the run
stopped when the cost of the answer could not be computed (`cost_unknown`). What the call would
cost is as unknown before it, so it now ends the same way without the call. The price that is
looked up is that of the model the run asks for, which is the name every adapter answers under
(amendment of 2026-11-25, item 3). A run with no limit is not asked anything, priced or not.

**What it is not.** It is not a guarantee against a provider. "A token is at least one byte"
holds for the tokenizers known here, and a host that reports more output than the request
allowed has broken the request's own limit. So the comparison after each response stays, as the
second line: it ends the run after such a call, and the overshoot is then in the record. The
evaluation of ADR-0024 has worked this way since its decision 104. This is that rule for every
run.

**Whose limit it was.** With a spending ledger the limit is the smallest of the run's own, the
workspace's budget per run, and what a day, a month, an agent or an engineering assignment had
left (ADR-0018, section 10). When the first call of a run does not fit, the run has done nothing,
and what follows depends on which of these it was. A remainder of a day, a month or an agent
grows back, so the run ends with the code of a run the ledger did not admit (`workspace_budget`,
`agent_budget`), and a queue hands its task back instead of counting an attempt. A limit that is
the same for every run does not grow back: `max_cost`, an attempt. The ledger says which, in the
reservation, from the numbers it admitted the run with and under the same lock
(`Reservation.lowered_by`). The runtime does not work it out. What is left of an assignment's
limit does not grow back either: ADR-0022, section 18.6.

**Tests.** `tests/integration/test_budget_before_call.py` (28). The 42 existing tests that stated
the old rule have new expectations, each listed with its old one in the devlog. None was skipped
or deleted.

