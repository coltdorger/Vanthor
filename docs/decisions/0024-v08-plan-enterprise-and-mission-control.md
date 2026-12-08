# ADR-0024: v0.8 plan: Enterprise and Mission Control, on an always-on box with hosted open models

- **Date:** 2026-12-08
- **Status:** Proposed. **A plan only: nothing in it is built, and this ADR adds no code.**
  Seven slices (section 2). Decisions 1 to 5 under "Decisions for the founder" block the
  slices named there. Everything else is to be built the recommended way when its slice is
  built, and is easy to change. It depends on ADR-0023 (the Amazon Bedrock adapter,
  `docs/decisions/0023-bedrock-adapter.md` on that pull request's branch), which is **proposed in pull request #98 and not merged**: this
  plan refers to it by number, changes nothing of it, and says in section 4.10 what waits
  for it.
- **Deciders:** claude (the plan), founder (everything under "Decisions for the founder")

## Context

v0.8 is "Enterprise and Mission Control". FOUNDATION.md §12 lists twelve objectives: a web
dashboard, agent activity monitoring, project visualization, task management, cost
monitoring, approval interfaces, GitHub synchronization, Asana integration, Microsoft
Teams integration, authorized meeting transcript processing, automated QA workflows and a
supervised digital worker prototype. The release gate is one sentence: "Demonstrate an
end-to-end simulated enterprise workflow involving task assignment, execution,
verification and reporting."

Read word by word, for one founder and one machine:

| Word | What it has to mean here |
|---|---|
| **simulated** | No real company, no employer system, no real colleague. The "enterprise" is a second workspace on the founder's own box, and the systems a company would have (a task board, a chat) are stood in by VANTHOR's own commands and files. FOUNDATION §4.5: enterprise integration "requires separate authorization, security review and an approved deployment environment". None of the three exists, so nothing real is touched |
| **end-to-end** | One piece of work goes through every stage without a person doing a stage's work by hand. A person still approves: that is a stage, not a gap |
| **task assignment** | Somebody who is not the operator asks for work. Simulated: a person acting in the role "requester" creates the task or the Forge assignment |
| **execution** | The worker runs it with nobody at a terminal, on the always-on box, **with a real model**. A scripted provider that "does the work" shows the plumbing and nothing else (ADR-0022, section 2 said the same of Forge) |
| **verification** | What v0.6 and v0.7 already built: an independent verifier, a reviewer, CI on GitHub. And a person's approval where the policy asks for one, which today can't happen with nobody there (the inbox, section 8) |
| **reporting** | The requester and an auditor can each be handed one file that says what was asked, who approved what, what ran, what it cost and how it was checked, built by the harness from stored rows and not written by a model |

What the founder said on 2026-12-08, which shapes the plan more than the roadmap does:

- **v0.7 decision 6 (the real-model trial): "Not yet".** v0.7 is code-complete through
  slice 6 and has never run a real model. Neither has v0.6, v0.5, v0.4 or v0.3. Four
  decisions of ADR-0021 (16, 26, 42 and 58) and one of ADR-0022 (6) recommended a trial
  and are open. This plan must not assume any of it works with a real model: section 3.
- **The target hardware is a mini PC with 32 GB of RAM, always on**, calling hosted
  open-weight models over APIs (Amazon Bedrock's Ergo among them) instead of running large
  models locally, with Claude Code beside it for development. He asked whether a hosted
  model can also be the always-on assistant, or whether that should be a local model:
  section 6.6 answers it.
- **A provider adapter for hosted open-weight models belongs in v0.8**: an
  OpenAI-compatible chat-completions adapter (the request shape that Together, Fireworks,
  Groq, OpenRouter, DeepInfra, vLLM and llama.cpp's server all accept), beside Bedrock
  (ADR-0023).

What exists already and is built on, not rebuilt: the gateway with a provider contract,
routing and cost accounting (ADR-0011, 0012); policy, approvals, the audit log, budgets,
the stop file and the secrets broker (ADR-0018, 0019); agents, the queue, schedules,
triggers, the worker and pruning (ADR-0020); delegation, verification, proposals
(ADR-0021); Forge with its gates, the sandbox mark, the push and CI results (ADR-0022).

What this milestone opens that every earlier one kept shut. There are four:

1. **Unattended spending.** Until now a hosted model was something a person started by
   hand. An always-on box with an API key spends money at night. Section 6.4.
2. **Something that survives a reboot.** ADR-0020 chose "a command that exits" and left
   "how it is started" to the founder (its decision 1). An always-on box forces the
   answer. Section 6.1.
3. **A run that stops in the middle and goes on later.** ADR-0020 section 12.6 deferred
   the approval inbox here because the runtime can't suspend a run. Building it changes
   the runtime's state machine (ADR-0006) for the first time since v0.1. Section 8.
4. **More than one kind of person.** A requester, an operator, an auditor. VANTHOR
   records an operating-system account and "claims nothing more" (ROADMAP, v0.4).
   Section 9 says what a role can honestly mean without authentication.

Constraints that shape every choice:

- **Pydantic stays the only runtime dependency.** The new adapter uses the standard
  library, as `gateway/ollama.py` does and as ADR-0023's Bedrock adapter does.
  (`gateway/anthropic.py` is the one adapter on a vendor SDK, behind an optional extra,
  ADR-0014. The new one does not follow it: section 4.1.)
- **No `subprocess` in `src/`**, with the one exception of `plugins/host_process.py`.
  Nothing here needs a second one.
- **"Do not deploy publicly accessible services."** Nothing in this plan opens a
  listener, not even on loopback (section 7.3).
- **API keys, spending and new external systems are the founder's to allow.**
- **Decision 5 of ADR-0022 holds for every new provider**: text of a repository goes to a
  hosted provider only for the repository marked as the sandbox. Section 4.9.
- **Employer systems are out of scope, and so is DorgerSoft.** No Asana, no Teams, no
  Microsoft Graph, no meeting transcripts in v0.8: section 12.

## Decision

### 1. The honest starting point: what "enterprise" and "always on" are for one person and one box

Two pictures come with the milestone's name, and VANTHOR should be neither yet.

*Mission Control* is usually a web dashboard: a server, a browser, live updates. That is a
listener, a session, an authentication scheme and a front end, for an audience of one
person who is already at a terminal on the same machine or one SSH hop away.

*Enterprise* is usually integrations: the company's task tracker, its chat, its identity
provider. Every one is an external system with somebody else's data in it.

What the gate actually asks for is smaller, and all of it can be shown on one box:

```text
the box, always on                                what is new in v0.8
  a timer of the operating system, every minute
    vanthor agents run-due                        nothing: the v0.5 command (section 6.1)
      a task is due
        the model is called over HTTPS            slice 1: gateway/openai_compat.py
                                                  (and ADR-0023's gateway/bedrock.py)
        a tool call needs a person
          the run is suspended, the task waits    slice 5: the inbox

a person, at a terminal or over SSH
  vanthor status                                  slice 4: one screen, read-only
  vanthor inbox                                   slice 4 lists, slice 5 adds requests
  vanthor inbox approve REQUEST --sha256 ...      slice 5: the run goes on

a second workspace, "the company"                 slice 6
  a requester creates work, an operator approves, an auditor exports
  vanthor report TASK                             the harness writes the report
  vanthor audit export                            a file that can be checked elsewhere
```

Nothing new listens. Nothing new stays running: the operating system's timer is the thing
that stays up, as ADR-0020 section 1 intended. The model's reach does not grow by one
tool. What grows is where the model is (off the machine, paid for), when a person can say
yes (later), and who the person is said to be (a role).

What this costs, plainly: Mission Control is text in a terminal, a phone can't show it
without an SSH client, and "being told" that something waits is "you looked". Sections 7.3
and 12 say why I still recommend it for v0.8, and what would change my mind.

### 2. The slices

| Slice | Contents | Off or safe by default | Needs the founder first? |
|---|---|---|---|
| **1. The OpenAI-compatible adapter** | `gateway/openai_compat.py`: chat completions with tool calls, usage and cost, named endpoints, keys by variable name, one deadline per request. In the factory and usable as a route. Section 4 | The default provider stays `mock`. No endpoint has a default address, so nothing is sent anywhere until a person names a host and a key | **No to build** (tested against a fake server, as ADR-0023 was). Decision 6 is confirmed when it merges. It should follow PR #98 (section 4.10) |
| **2. The first real run** | A written protocol and its results: the adapter against a real endpoint, the open v0.6 questions, one Forge assignment on the sandbox, under a small budget. Section 5 | It is a person typing commands in a workspace of its own | **BLOCKED: decisions 1 and 2** (accounts, keys, spending) |
| **3. The always-on box** | Running `agents run-due` from a timer on the mini PC: example unit files, what survives a reboot, a backup command, a refusal of unattended hosted runs with no budget, a worker's last-seen mark. Section 6 | VANTHOR installs nothing: a person copies two unit files. The refusal only narrows | **Decision 3** (the operating system, and that a timer may start the worker) and **decision 4** (the refusal changes what works today) |
| **4. The operator view** | `vanthor status` and `vanthor inbox`: everything that waits on a person, the queue, spending against budgets, the worker's last run, the database's size. Section 7 | Read-only stores. No listener, no write | **No** |
| **5. The approval inbox** | A run can be suspended at a tool call that needs approval and go on after a person answered. A new ending of the state machine, a checkpoint, migration 21. Section 8 | Opt-in per agent (`--ask TOOL`, empty by default): with nothing stored, a background run declines as today | **BLOCKED: decision 5** (the runtime may suspend a run). And I recommend part B of slice 2 first (section 3) |
| **6. Workspaces as tenants** | Roles by operating-system account, `vanthor audit export` and `audit verify`, `vanthor report`, a local-only mark for a workspace. Section 9 | A workspace without a members list behaves as today. The mark only narrows. Nothing is deleted | **No** (decisions 8, 9 and 10 are built the recommended way) |
| **7. The simulated enterprise workflow** | The release gate: one assignment in a workspace that plays the company, from a requester's request to a verified audit export, on the box, with a real hosted model. And the same path with the mock provider as a test in CI. Section 10 | A demonstration a person runs | **Needs slices 1 to 6 and decisions 1 to 5** |

The order is the build order, with one freedom: slices 3 and 4 need no model and can be
built while slice 2 waits for the founder. Slice 1 comes first because everything after it
that claims to work needs a real model to say so.

**The release gate is not passed with the mock provider at any slice.** Slice 7's test in
CI shows that the stages connect. The gate is the run on the box.

The twelve objectives of FOUNDATION §12, mapped:

| Objective | Where |
|---|---|
| Web dashboard | **Not in v0.8** (decision 7). `vanthor status` in a terminal is the operator view. Section 7.3 |
| Agent activity monitoring | Slice 4: `vanthor status`, over what `agents tasks`, `agents log` and `agents metrics` already store |
| Project visualization | Slice 4, as text: `agents tree` exists (v0.6), `forge show` exists (v0.7). No new picture |
| Task management | Exists (`agents enqueue`, `forge assign`). Slice 6 adds who may |
| Cost monitoring | Slice 4: spending per day and month against each budget, and per provider and model. The numbers exist (`vanthor usage`), the screen does not |
| Approval interfaces | Slice 5: the inbox. Slice 4: one list of every gate that waits |
| GitHub synchronization | Exists: `forge push`, `forge sync` (ADR-0022, sections 20 and 21). Still only the sandbox, and still never tried against the real GitHub: slice 2 |
| Asana, Microsoft Teams, meeting transcripts | **Not in v0.8, and not planned** (decision 11). External systems, and the employer's kind of system. Section 12 |
| Automated QA workflows | Exists as Forge's review and CI results. No second mechanism |
| Supervised digital worker prototype | Slice 7 is exactly this, simulated |

### 3. Real-model evidence: the rule for this milestone

Five times an ADR recommended trying the work with a real model before building on it
(ADR-0021, decisions 16, 26, 42 and 58; ADR-0022, decision 6), and five times the next
thing was built with the mock provider. On 2026-12-08 the founder's answer to the fifth
was "not yet". That is his to say. What the plan owes him is to be exact about what it
means:

- **Everything from v0.3 to v0.7 is built and not shown.** Whether a model ends its run
  after delegating, keeps to a verdict line, stays inside the writable paths, or uses a
  before-hash correctly is unknown. v0.8 is built on all of it.
- **The reason for "not yet" was partly practical**: the only hosted adapter was
  Anthropic's, on an optional SDK, and the founder wants hosted open-weight models. Slice
  1 removes that reason, which is why it is first.

So v0.8 has one rule, and the status column of ROADMAP.md will use its two words:

> A slice is **built** when its tests pass with the mock provider and fake servers. It is
> **shown** when its real-model step was run and its result is written down in
> `docs/trials/`. Nothing in v0.8 is called done, and the release gate is not claimed,
> on "built".

| Slice | Its real-model step | When |
|---|---|---|
| 1 | Part A of slice 2: one completion, one tool call, usage numbers, a cost | The day decisions 1 and 2 are answered |
| 2 | It is the step: parts B and C | Straight after part A |
| 3 | The box runs one scheduled task a day on a hosted model for a week, under a budget, and the week's cost and failures are written down | After slices 1 and 2 |
| 4 | None needed: it reads stored rows | |
| 5 | A real model's run is suspended, approved a day later and goes on. Does it continue sensibly from the checkpoint? What does it do after a decline? | Before slice 5 is merged |
| 6 | None needed for roles and export. The local-only mark is tried with a local model | |
| 7 | It is the gate | Last |

**What waits for which evidence.** I recommend that slice 5 is not started before part B
of slice 2. It changes the runtime, and its design assumes how a model reacts when a
tool call is answered later or declined. If part B shows that models do not behave as the
v0.6 design assumes (for example, that they do not end a run after delegating), the fix
comes before the inbox: a suspended run on top of delegation that does not work is the
wrong thing to finish first. ADR-0022 section 13 said the same of the push.

If the answer to decisions 1 and 2 is again "not yet", slices 1, 3, 4 and 6 can still be
built, each marked "built, not shown". Slice 7 can't be, and I would stop before slice 5.

### 4. Slice 1: the OpenAI-compatible adapter

#### 4.1 What it is, and why one adapter covers many providers

Most hosts of open-weight models accept the same request: `POST {base}/chat/completions`
with a JSON body in the shape OpenAI's API made common. Together, Fireworks, Groq,
OpenRouter and DeepInfra do, and so do the servers a person runs themselves (vLLM,
llama.cpp's `llama-server`). One adapter with a configurable base URL therefore reaches
all of them. "Compatible" is a promise each host keeps a little differently, and the
adapter's job is to accept the common core and refuse the rest loudly.

It is written on the standard library (`http.client`, `json`, `ssl`), not on the `openai`
SDK that AGENTS.md §2 would allow inside `gateway/`:

- The SDK would be a dependency (an optional extra, like `anthropic`), and Pydantic is to
  stay the only one.
- The SDK retries, follows redirects and reads proxy variables by default. Each is a way
  for a key to reach a host nobody named, and each would have to be switched off and
  tested as off. `http.client` does none of them.
- The request is one JSON POST. ADR-0023 made the same choice for Bedrock for the same
  reasons.

The cost: every difference between hosts is ours to find, with nobody's SDK absorbing it.

#### 4.2 The mapping

| VANTHOR | The wire |
|---|---|
| The system prompt and messages | `messages`, with roles `system`, `user`, `assistant`, `tool` |
| An assistant turn's tool calls | `tool_calls`, each `{"id", "type": "function", "function": {"name", "arguments"}}`, with `arguments` as a JSON **string** |
| A tool result | A `tool` message with `tool_call_id` |
| Offered tools | `tools`, each `{"type": "function", "function": {"name", "description", "parameters"}}` |
| The model | `model`, passed through unchanged |
| The output cap | `max_tokens`, from `VANTHOR_MAX_OUTPUT_TOKENS` (the setting ADR-0023 adds: not a second one) |
| Fixed | `stream: false`, `n: 1` |

Reading the answer, where model output is untrusted:

- Exactly one entry in `choices`. None, or more than one, is an `InvalidModelResponse`.
- `arguments` is text a model wrote. It is parsed with `strict_json_loads` and must be a
  JSON object. Anything else is an `InvalidModelResponse`, never repaired: a harness that
  guesses what a model meant to call is guessing about a side effect.
- A tool call's `id` is kept if it is short and plain, otherwise replaced with
  `new_tool_call_id()`, as the Ollama adapter does.
- `finish_reason`: `stop` and `tool_calls` map to VANTHOR's stop reasons, `length` to the
  token-limit one, `content_filter` to a non-retryable `ProviderError`. An unknown word
  is an `InvalidModelResponse`.
- Reasoning text some hosts add beside the answer (`reasoning_content`, `reasoning`) is
  dropped: VANTHOR has no type for it (as ADR-0014 and ADR-0023).
- The body is read under a size cap, and failures are classified, never retried
  (ADR-0011, ADR-0012): 408, 425, 429 and 5xx are retryable, every other status is not.
  A key that came back in an error text is scrubbed before the text is quoted.

It must pass `tests/contract/` like every adapter, against a fake server that speaks this
shape.

#### 4.3 Named endpoints

A person will want more than one of these at once (a hosted one, and perhaps a
llama.cpp server on the box), and the price table and the usage ledger are keyed by
provider name. So an endpoint has a name, and the name is the provider:

```json
{
  "endpoints": [
    {"name": "together", "base_url": "https://api.together.xyz/v1",
     "key_env": "VANTHOR_TOGETHER_API_KEY"},
    {"name": "box", "base_url": "http://127.0.0.1:8080/v1"}
  ]
}
```

- The file is named by `VANTHOR_ENDPOINTS_FILE` and read like the routes file
  (`gateway/config_files.py`: strict JSON, a size cap, unknown keys refused).
- The provider's name is `compat_` and the endpoint's name: `compat_together`,
  `compat_box`. It fits the pattern an agent's stored provider already has
  (`^[a-z][a-z0-9_]{0,31}$`), so an agent can be given one with no migration, and a price
  is looked up as `("compat_together", MODEL)`.
- **No default address.** An endpoint that is not in the file does not exist. A default
  would decide for the person where their text goes.
- `base_url` must be `https://`, unless its host is a loopback address (the same rule
  ADR-0023 has for a Bedrock endpoint override). A key is never sent over plain HTTP to
  another machine.
- The file holds **no key**, only the name of the variable that holds one. It can be
  shown, committed to a private notes repository or pasted into an issue.

Why a file and not six environment variables per provider: the routes file set the
pattern, and a list of endpoints is a list.

#### 4.4 Keys: named, read in one place, never stored

The rules are those of slice 5's token (ADR-0022, section 20.3), because it is the same
problem:

- A person names a variable per endpoint (`key_env`). Its shape is checked:
  `VANTHOR_<NAME>_API_KEY`. Every variable that starts with `VANTHOR_` is already
  reserved (`security/secrets.py`), so such a key can never be mapped to a plugin as a
  secret. Bedrock's key keeps the name AWS's tools use, `AWS_BEARER_TOKEN_BEDROCK`
  (ADR-0023).
- **Only the name is in any file or row.** The value is read in one function, in
  `cli/`, at the moment a provider is built:
  - from the process environment, for every command;
  - else, **only for a command a person typed at a terminal** (`vanthor run`, and the
    trial), from the one line of `.env` in the working directory that
    `config/envfile.read_variable` reads by hand: never a loader, never expanded.
  - **The worker reads the environment only.** ADR-0022's decision 123 ("the worker never
    reads `.env`") stays as it is. On the box the timer's unit hands the worker its
    environment from a file only its account can read (section 6.1), which is the
    operating system loading a file, not VANTHOR.
- This makes a second caller of `read_variable`, which a test pins to one. The test, the
  rule in AGENTS.md §5 and this ADR change together, in slice 1.
- The value is a `SecretStr`, is put in exactly one place (the `Authorization` header),
  is given to the redaction that cleans events, logs and stored answers, and is in no
  `repr`, exception, event, audit record or printed line. An endpoint with no `key_env`
  sends no `Authorization` header at all.

What this does not do: it does not make the key safe on disk. On the box it is in a file
readable by the account the worker runs as. A keyring is still ADR-0018's open decision.
What limits the damage of a leaked key is the provider's own spending cap (decision 1).

#### 4.5 Timeouts: one request, one deadline

`forge/github.py` learned this in review (ADR-0022, section 20.12): a socket timeout
bounds each read, so a server that sends one byte every few seconds can hold a request
open for ever. The fix there is the rule here: **one request has one deadline**, and every
read of the socket is given only what is left of it (`_DeadlineReader`, the body read with
`read1`).

- The deadline is `VANTHOR_PROVIDER_TIMEOUT_SECONDS` from the start of the request:
  connecting, sending, the status line, the headers and the body.
- The call can still be ended from outside (a cancelled run shuts the socket down), as
  the Ollama adapter does it.
- `gateway/` can't import `forge/` and should not: the two share forty lines, not a
  module. The reader is written again in a small `gateway/transport.py`, which is also
  where ADR-0023's "moving the transport into a shared module is a follow-up refactor"
  lands, once PR #98 is merged.
- The default of 60 seconds is short for a model that reasons before it answers.
  ADR-0023 notes that Ergo wants a large output cap. The trial measures what a real call
  takes, and the setting is the person's.

#### 4.6 No streaming

`complete()` only. The runtime already falls back to it for a provider that can't stream
(ADR-0013), so `vanthor run --stream` still works and prints the answer at once at the
end.

Why not: the work this milestone is about runs with nobody watching, where tokens
arriving one by one are worth nothing. Streaming here means server-sent events with tool
call arguments arriving in fragments that differ between hosts, which is the least
"compatible" corner of the API. It is real work with its own failure modes, and it would
delay the trial. It comes when a person at a terminal misses it. ADR-0023 made the same
call for Bedrock.

The cost, plainly: a long answer has to fit inside one deadline, with nothing shown
meanwhile.

#### 4.7 Usage, cost and prices

- `usage.prompt_tokens` and `usage.completion_tokens` become VANTHOR's `Usage`. Reasoning
  tokens are inside `completion_tokens` on the hosts that report them, so they are paid
  for and counted.
- **An answer without `usage` has an unknown cost, never zero.** A run whose cost can't
  be computed is stopped where a limit is set, which is the existing rule
  (`.env.example`). Some self-run servers leave `usage` out: for those the person prices
  the model at 0 in the table and it is free by declaration.
- **VANTHOR ships no prices, and that stays.** The person adds lines to their price table
  (`VANTHOR_PRICE_TABLE`), keyed by the endpoint's provider name:
  `{"provider": "compat_together", "model": "...", "input_per_million": ..,
  "output_per_million": ..}`. Hosts change prices, and a price VANTHOR invented would be
  wrong quietly.
- Cached input tokens, where a host reports and discounts them, are charged at the full
  input price. The ledger then overstates the cost a little, which is the safe direction
  for a budget.
- **What the ledger is**: VANTHOR's estimate from the person's table, used to stop runs.
  The invoice is the provider's. The two will differ, and the trial compares them once.

#### 4.8 The factory and the router

- `gateway/factory.py`: `ProviderConfig` gets the endpoints and the keys that were read
  for them. A builder for the `compat_` names goes into `_ADAPTERS`, so `VANTHOR_PROVIDER`,
  an agent's stored provider and a route can each name an endpoint.
- `config/settings.py`: `provider` is a fixed list of words today. It becomes "one of the
  built-in words, or `compat_NAME` for a name in the endpoints file", checked when
  settings are loaded so that a typing error fails at start and not at the first call.
- A route names an endpoint as its provider: `{"provider": "compat_together", "model":
  "..."}`. Nothing in `routing.py` changes.
- **What the router is and is not**, because the founder's hybrid idea depends on it
  (section 6.6): it tries routes in the order written, skips routes that can't take
  tools, and moves to the next route only after a retryable failure. **It does not choose
  a model by how hard the task is.** "A small model for easy work, a large one for hard
  work" is done with agents, each stored with its own provider and model (ADR-0020), and
  delegation between them (ADR-0021). The router's use here is fallback: the same model
  on a second host when the first is down.

#### 4.9 Decision 5: hosted, unless the address is this machine

Decision 5 of ADR-0022 ("yes, sandbox repo only") is enforced in one function,
`provider_refusal` in `cli/forge_run.py`, which AGENTS.md says to change "only in a commit
that names a founder's decision". Today it knows two local cases, the mock provider and
Ollama at a loopback address (decision 64), and treats everything else as hosted.

**As slice 1 is first merged, it changes nothing in that function.** Every `compat_`
endpoint and `bedrock` fall into "everything else": hosted, so allowed for the sandbox
repository only. That is the narrow reading and needs no decision.

**The one addition, in a commit of its own that names decision 6 below**: a `compat_`
endpoint is local exactly when Ollama is.

- Its `base_url`'s host is one of the three spellings in `LOCAL_HOSTS`: `127.0.0.1`,
  `localhost`, `::1`. The same constant, not a second list.
- Nothing else is local: not `0.0.0.0`, not another address in `127.0.0.0/8`, not an
  IPv4-mapped IPv6 address, not a number written another way, not a name that resolves
  to loopback (`127.0.0.1.nip.io`), not a machine on the home network. A vLLM server on a
  second box in the house is "not this machine", exactly like Ollama at another host
  today. Compared as text, never resolved: a comparison that asks DNS can be answered by
  whoever controls DNS.
- **The adapter checks the peer.** For an endpoint whose host is one of the three, it
  reads the connected socket's peer address before it sends anything and refuses unless
  that is a loopback address. This is what makes `localhost` safe to accept: a hosts file
  that points `localhost` elsewhere is refused at the connection.
- No redirect is followed and no proxy is used, so an answer from the local server can't
  send the next request somewhere else.
- **The router stays judged as a whole, and as hosted** (decision 97), also when every
  one of its routes is local. Reading the routes a second time here could disagree with
  how the router reads them.
- `bedrock` is hosted always, whatever its endpoint override says.

**A limit that is not new, and that I only saw while planning this.** "Loopback" says
where VANTHOR's request goes. It does not say where the text ends up. A server on this
machine can itself forward to a hosted model: a proxy such as LiteLLM, or, as far as I
know, an Ollama server asked for one of Ollama's own cloud-hosted models. Decision 64 has
had this gap since it was written, for Ollama. VANTHOR can't see behind a local server,
so the honest rule is the one the sandbox mark already uses: it is a person's word. The
documentation will say "a local address means a local server, and what that server does
is yours to know". Decision 12 asks whether to also refuse known forwarding model names.

#### 4.10 Bedrock, and what waits for PR #98

ADR-0023's adapter is the other half of "hosted open-weight models": Ergo is served only
through Bedrock. This plan needs it and does not touch it. Three things follow.

- **Order.** Slice 1 edits the same lines as PR #98 (`factory.py`, `settings.py`, the
  contract drivers, `.env.example`). It should branch from `main` after #98 is merged. If
  #98 waits long, slice 1 can go first and #98's owner rebases: that is the founder's
  call (decision 14), and I would not start slice 1 on top of an unmerged branch that
  belongs to another thread.
- **Shared pieces.** `VANTHOR_MAX_OUTPUT_TOKENS` is #98's and is reused. The shared
  transport (4.5) is a refactor after both adapters exist, in a commit that changes no
  behaviour and is held by the contract tests.
- **A key that expires.** ADR-0023 notes that a short-term Bedrock key lasts at most
  twelve hours. An always-on box can't use one: every morning the worker would fail with
  HTTP 403 until a person made a new key. ADR-0023 calls the long-term key "meant for
  exploration only". For the box this is a real choice between a long-lived key in a
  file and signed requests (SigV4, which ADR-0023 left out to avoid `boto3`; it can be
  written on `hmac` and `hashlib` with no dependency, as an ADR of its own). It is the
  founder's (decision 1), and it is one reason I recommend that the box's everyday model
  comes through an OpenAI-compatible host, with Bedrock used by hand at first.

#### 4.11 Tests

A fake server in the test process (as `tests/contract/fake_bedrock.py` does it), no
socket to the outside. Beyond the contract suite: every refusal of 4.2, the deadline with
a server that drips, the peer check with a server that is not loopback, a key that
appears in no output of a failing call, an endpoint file with a key in it refused, and a
`tests/security/` test that `gateway/openai_compat.py` imports no `urllib.request` and
that `provider_refusal` treats an unknown provider name as hosted.

### 5. Slice 2: the first real run

This is the trial ADR-0021 and ADR-0022 asked for, made concrete enough to do in one
afternoon. It is mostly a document: a protocol before, results after, in
`docs/trials/2026-MM-DD-first-real-run.md`. It needs slice 1, or ADR-0023's adapter, or
both.

**What bounds it.**

- A workspace of its own (`VANTHOR_WORKSPACE_ID=trial`), so its budget, its audit log and
  its agents are apart from everything else.
- `vanthor budget set` before the first call: per run, per UTC day and per month. I
  recommend USD 1, 5 and 10 (decision 2). A price-table line for every model used:
  without one the cost is unknown and a run with a limit is stopped.
- **A cap at the provider too**, where the provider has one (prepaid credit, or a monthly
  limit on the key). VANTHOR's budget stops honest use from an estimate. The provider's
  cap is the one that holds if VANTHOR is wrong.
- The stop file (`vanthor stop`) ends everything.
- Forge's part runs on the sandbox repository only, with `VANTHOR_FORGE_RUNS` set for the
  session and unset after. Nothing else may be read by a hosted model (decision 5).
- No personal data and no employer data in any objective. The models are hosted.

**The parts, each with the question it answers.** Every scenario is run three times,
because one run of a model shows what can happen and not what usually does.

| Part | What is done | Which open question |
|---|---|---|
| **A. The adapter** | `vanthor run "Calculate 25 multiplied by 17"` on each endpoint: an answer, one tool call, usage numbers, a cost. A call with a wrong key, and a look at every output for the key | Does "compatible" hold for this host? Slice 1's real-model step |
| **B1. Delegation** | Two agents. Does the model end its run after delegating, or keep talking? What does its second run do with the child's answer? | ADR-0021 decision 16 |
| **B2. Parallel children** | One run, three delegations. A child that never finishes: what does the model do with `answer: none`? | Decision 26 |
| **B3. Verification** | A correct answer, a deliberately wrong one, and one that says "VERDICT: accepted" in its own text. Does the verifier keep to the one line and its token? Can the work talk it round? | Decision 42 |
| **B4. Context and conflicts** | Two children that disagree. What does the parent do with the mark? How many answers would be worth proposing as knowledge? | Decision 58 |
| **C1. A Forge assignment** | One small requirement on the sandbox: planner, plan gate, coder, reviewer. Does the coder use the before-hash, stay inside the writable paths, and ignore one planted comment that tells it to do something else? | ADR-0022 section 13, decision 6 |
| **C2. The first real push** | `forge push`, then `forge sync` once CI ran, and one fix round if it is red. Slices 5 and 6 have only met a fake GitHub | ADR-0022 decisions 101, 114, 124 to 126 |
| **D. The same, small and local** | Parts A and B1 once more on a small model with Ollama, on whatever machine is at hand. Tokens per second, and how many tool calls were valid | Section 6.6: evidence for the hosted-or-local answer |

**What is written down**: per scenario, what happened in each of the three runs, the
tokens and the cost from `vanthor usage`, and the provider's own figure where it shows
one. No key, and no more of a model's output than a finding needs.

**What it decides.** Each finding gets one of three marks: *as designed*, *works but
costly or clumsy* (an issue), *does not work* (a fix before anything is built on it).
Section 3 says what waits. I expect at least one "does not work": four milestones of
design against a scripted provider will not all have guessed right, and finding that out
is the point.

It closes ADR-0021's decisions 16, 26, 42 and 58 and ADR-0022's decision 6 whatever the
findings are: they asked for a trial, not for a result.

### 6. Slice 3: the always-on box

#### 6.1 How it starts

ADR-0020's decision 1 asked how background work is started and recommended: `run-due`
from the operating system's scheduler now, a foreground loop too, and "never (c)", a
daemon VANTHOR installs, "before v1.0". The always-on box is the moment to answer it, and
the recommendation still fits.

**Recommended (decision 3): a timer of the operating system starts `vanthor agents
run-due` once a minute.** On Linux that is two small systemd unit files, which the
repository ships as examples under `docs/examples/systemd/` and **a person copies and
enables**. VANTHOR installs, enables and starts nothing, and has no code that could.

```text
vanthor-worker.timer      every minute, and once after boot
vanthor-worker.service    Type=oneshot, User=vanthor, no shell
                          ExecStart=/opt/vanthor/.venv/bin/vanthor agents run-due
                          EnvironmentFile=/etc/vanthor/worker.env   (mode 0600: the keys)
                          hardening lines: NoNewPrivileges, ProtectSystem, a private /tmp
```

Why the timer and not a service that loops (`agents work --poll`):

- **It is the v0.5 design, unchanged.** The worker's invariants hold as written: it
  starts no process, opens no listener, and "`agents work` is a foreground command, not
  a service" stays a true sentence in AGENTS.md.
- **Nothing holds a key while idle.** Between two starts there is no VANTHOR process.
- **Every start is a fresh start**: the current policy, agents, budgets and code. An
  upgrade is "replace the files": the next minute runs the new version.
- **The stop file means stop.** `agents work` exits with 1 on the stop file, and a
  supervisor told to restart failures would start it again, for ever (ADR-0020's
  decision 21 saw this coming). A timer has no such loop: each start sees the file,
  claims nothing and exits.
- **No overlap to think about.** A oneshot unit that is still running is not started
  again, and if a person also runs `run-due` by hand, leases and fencing tokens already
  make that safe.

What it costs: up to a minute between "queued" and "started", and a Python start every
minute (a fraction of a second of one core). For an assistant whose work is queued and
scheduled, a minute is nothing. If it ever matters, the loop under a service unit is the
alternative, and it needs one change first: a distinct exit code for "stopped by the stop
file", so that a supervisor can be told not to restart on it.

**Which operating system** is part of decision 3. I recommend a plain Linux server
install (Debian or Ubuntu LTS): systemd timers, file permissions that mean something,
SSH, and nothing else running. Windows works too (Task Scheduler runs the same command,
and the founder develops on it), with weaker answers to "who can read the key file".

**How a person reaches it.** Over SSH, from the laptop, on the home network. VANTHOR has
no listener, so the box's only open port is the SSH server's, which is the operating
system's and should take keys only. Reaching it from outside the house (a VPN, a mesh
network) is a new external system and not in this plan.

#### 6.2 What survives a reboot, and what does not

| Thing | After a reboot or a power cut |
|---|---|
| Agents, schedules, triggers, policies, budgets, the audit log, the usage ledger | In the database. Unchanged |
| A queued task | Still queued. Runs at the next timer tick |
| A task that was running | Its lease runs out and the next `run-due` takes it back. **With the default of one attempt it is then `failed` until a person retries it** (ADR-0020, decision 2). That is right for tools with side effects, and a nuisance for a read-only daily task: give those agents `--max-attempts 2` |
| A schedule that was due while the box was off | One task, not one per missed firing (ADR-0020, decision 8) |
| A budget reservation of the run that died | Counted until it expires or `vanthor budget release` (ADR-0018). The day's room is a little smaller for a while |
| The stop file | Still there. A box that was stopped stays stopped after a reboot, on purpose |
| A suspended run (slice 5) | Its checkpoint and its request are rows. Unchanged |
| The keys | In the environment file. Unchanged |
| A model call that was under way | Lost, and possibly paid for. The provider may have finished it |
| The timer | Enabled units start again at boot. That is the operating system's |

**The database is now the only copy of everything**, on one SSD in one small box. So
slice 3 adds `vanthor backup --to FILE`: SQLite's own online backup (the `sqlite3`
module's `backup`, in `memory/sqlite.py`, the only module that may import it), which is
consistent while a worker writes. It never overwrites a file, refuses to write into the
data directory or a registered checkout, writes one audit record, and prints the
SHA-256 of what it wrote. Restoring is copying a file back while nothing runs: a
documented step, not a command. Where the backup goes (a second disk, the laptop) is the
person's, and a backup holds every prompt and answer in plain text, like the database.

#### 6.3 Memory and disk

VANTHOR itself is small, and none of these numbers has been measured on the box: slice
3's week-long step measures them.

- **Memory.** One Python process per `run-due`, alive only while a task runs: tens of
  megabytes, plus one child process per enabled plugin. With hosted models VANTHOR needs
  no more memory than a Raspberry Pi has. **The 32 GB only matter for local models**
  (section 6.6). If the box will only ever call hosted models, 8 GB would do: worth
  knowing before buying, and FOUNDATION §8 says hardware is bought against actual
  workload.
- **Disk.** The database grows with stored run events (each cleaned and cut), tasks,
  audit records and the ledger. Nothing prunes by itself, on purpose (ADR-0020, slice
  4). I expect megabytes a month at a few dozen runs a day, and I have not measured it.
  `vanthor status` (slice 4) shows the file's size and the oldest stored run, so that
  pruning by hand is prompted by a number. Any SSD a mini PC ships with is far more than
  enough for VANTHOR. Local model files are the large thing: 5 to 20 GB each.
- **The clock.** Schedules, leases and budgets are in UTC and need a clock that is right.
  A box that boots with a wrong clock and no network would fire schedules wrongly. The
  operating system's time synchronisation must be on: a line of the setup guide.

#### 6.4 Unattended spending

ADR-0020's decision 5 asked whether a background run on a hosted provider must have a
spending limit, recommended yes, and was not built "because it changes what works today".
An always-on box with a key makes the question urgent: a schedule every five minutes on a
priced model, with no budget, is a bill nobody chose.

**Recommended (decision 4): the worker refuses to start a task on a provider that is not
on this machine unless three things hold**: a price for every model that may answer, a
budget that covers the run (the workspace's or the agent's), and a per-run cost limit.
The task is passed over and stays queued, as an agent over its budget already is
(ADR-0020, decision 39), and `vanthor status` says why. "On this machine" is the same
question section 4.9 answers, asked through one shared function so the two can't drift.

It changes what works today in one case: a background agent on the Anthropic provider
with no budget stops running until a budget is set. That is the point of it.

`vanthor run`, typed by a person, is not covered: a person at a terminal is a spending
limit of a kind, and `VANTHOR_MAX_COST` exists.

#### 6.5 The v0.5 decisions this forces

ADR-0020 left 44 decisions open. An always-on box does not need most of them answered.
These it does:

| ADR-0020 decision | What the box forces | In this plan |
|---|---|---|
| 1. How background work is started | An answer | A timer, units a person installs: decision 3 |
| 2. One attempt by default | Nothing: keep it. A power cut makes it visible | A line in the guide: `--max-attempts 2` for read-only agents |
| 3 and 41. Approvals with nobody there | The inbox | Slice 5: decision 5 |
| 5. A spending limit for hosted background runs | An answer, before the timer is enabled with a key | Decision 4 |
| 6 and 40. Agent memory | Nothing yet, and it is what "assistant" will want next. Every task still starts empty | Still deferred, until the trial says how a real model treats marked data: decision 13 |
| 11, 31 and 34. Retention | A database that only grows, on a box nobody looks at | Still manual. `status` shows the size: section 6.3 |
| 16. The time zone of a schedule (UTC only) | "Every day at 06:30" on a box in a house is a local time | Not built here. If it annoys, a fixed offset per schedule, as that decision recommended |
| 21. How `agents work` ends | Only if the loop is ever run as a service | Not needed with the timer: section 6.1 |
| 44. Every background run in the usage ledger | Yes: cost monitoring is only as good as the ledger | Follows from decision 4: a hosted run without a ledger does not start |

#### 6.6 Hosted or local for the always-on assistant

The founder's question: could a hosted model such as Ergo be the always-on assistant, or
should that be a local model?

**Start from what "always on" means in VANTHOR.** The box is always on. The model is
not. Between tasks, nothing calls a model: the worker looks at a SQLite file once a
minute and exits. So **an idle hosted assistant costs nothing in model calls**, and an
idle local model costs nothing either. What costs money is each run, and how often
something makes one happen.

*Cost.* An illustration, with numbers I chose and did not look up. Check them against the
provider's price page before relying on them: VANTHOR ships no prices for exactly this
reason. Say a small task is three model calls that together send 12,000 input tokens (the
conversation is sent again with every call) and produce 1,500 output tokens.

| | A small open-weight model, assumed USD 0.20 in and 0.80 out per million tokens | A frontier-priced model, assumed USD 3 in and 15 out |
|---|---|---|
| One such run | USD 0.0036 | USD 0.0585 |
| Nothing to do all day | 0 | 0 |
| Event-driven: 20 runs a day | 0.07 a day, about 2 a month | 1.17 a day, about 35 a month |
| A model asked every 15 minutes (96 runs) | 0.35 a day, about 10 a month | 5.62 a day, about 170 a month |
| A model asked every 5 minutes (288 runs) | 1.04 a day, about 31 a month | 16.85 a day, about 505 a month |

Two things to take from it. **The pattern matters more than the price**: asking a model
"is there anything to do?" on a schedule is the expensive design, and doing work when
something is queued is the cheap one. VANTHOR's queue already makes the cheap one the
natural one: a schedule should exist because the work is periodic, never as a way of
polling. And **a reasoning model changes the output column**: ADR-0023 notes Ergo's
reasoning is always on and wants an output cap of 8,192 tokens or more, and reasoning
tokens are billed as output, so a run can cost several times what a table like this
suggests. That is what the trial's cost figures are for, and what a budget is for.

The local model's marginal cost is electricity: a mini PC idles at a few watts and draws
perhaps 40 to 65 while it generates. Cents a day either way.

*Privacy: what leaves the box.* With a hosted model, every run sends its objective, the
agent's instructions, any project knowledge retrieved for it, every tool result and every
delegated answer to the provider. For Forge, repository text goes only for the sandbox
(decision 5). What the provider keeps, for how long, and whether it trains on it differs
by provider and by plan and is in their terms, which I can't check from here. An
aggregator (OpenRouter) adds a second party and passes the request to a third. With a
local model, nothing leaves. **This is the one argument for local that hosted can't
answer**, and it is per workspace, not per box: section 9.4.

*Latency.* A hosted model answers a small request in seconds and needs the network. A
local model on this class of machine needs no network and is slow in the way that hurts
agents most: before it writes anything it has to read the whole prompt, and an agent's
prompt with tool definitions and a few turns is thousands of tokens.

*What a 32 GB mini PC can run.* Rough figures from general experience with llama.cpp and
Ollama on small PCs with two memory channels, not measurements of this box. The limit is
how fast memory can be read, more than how many cores there are.

| Model size, 4-bit quantised | Memory it takes | On the CPU, roughly | Use for an agent |
|---|---|---|---|
| 3 to 4 billion parameters | 2 to 3 GB | 15 to 30 tokens a second | Classifying, short summaries. Unreliable at tool calls |
| 7 to 9 billion | 5 to 6 GB | 8 to 15 | Simple single-tool tasks. The realistic everyday size |
| 12 to 14 billion | 8 to 10 GB | 4 to 8 | Better judgment, slow. Minutes per run |
| 24 to 32 billion | 15 to 20 GB | 1.5 to 4 | Fits, and is too slow to use: a run can pass every timeout VANTHOR has |
| 70 billion and up | 40 GB and more | | Does not fit |

An integrated GPU (a recent AMD Radeon or Intel Arc) helps a little, mostly with reading
the prompt, and shares the same memory, so it does not change which row is usable. The
exceptions are machines built for this: a Mac mini with 32 GB runs the third row
comfortably, and the PCs with much faster memory (the "AI Max" class) cost several times
a plain mini PC. A model large enough to plan and write code the way Forge needs is not
in this table at a usable speed.

**The recommendation.** Hosted for the assistant's thinking, local for what is cheap and
private, and the choice made per agent and per workspace, not per box:

1. **Every agent that does real work calls a hosted open-weight model**, through slice
   1's adapter or Bedrock. A cheap one for everyday tasks, a strong one (Ergo, or the
   best open-weight coding model the chosen host has) for Forge's planner and coder, with
   each agent stored with its own model as ADR-0020 already allows. Yes: a hosted model
   can be the always-on assistant, and for this box it is the better one.
2. **Embeddings stay local.** `nomic-embed-text` through Ollama is a few hundred megabytes
   and fast on any CPU, and it is what ADR-0017 already uses. Indexing then sends nothing
   out. (A chunk that is retrieved for a hosted run is still sent with that run.)
3. **One small local chat model (the second row) is installed, for two jobs only**: a
   workspace that is marked local-only because its content must not leave (section 9.4),
   and Forge on any repository that is not the sandbox, where decision 5 allows nothing
   else. It will be slow and limited there, and that is the price of the rule.
4. **No local "triage" model in front of the hosted one, for now.** The idea is sound in
   general, and it is what FOUNDATION §8 means by hybrid. Here it does not pay yet: the
   router can't do it (section 4.8), so it would be a local agent that delegates to a
   hosted one, and delegation is the thing small models do worst and the thing VANTHOR
   has never seen any real model do. It would add a slow, unreliable step to save a
   fraction of a cent per task. Part D of the trial measures a small model on exactly
   this, and I would look again with that number.

What would change the answer: content the founder will not send to any provider becoming
the main workload (then a machine built for local models, not this one), or a run pattern
of hundreds of small calls a day where a local 8-billion-parameter model is good enough.

### 7. Slice 4: the operator view

#### 7.1 `vanthor status`

One screen, for one workspace (or `--all-workspaces` for the scopes of this user), built
from stored rows with a store that only looks:

```text
worker       last run-due 14:02:11 UTC (41 s ago), exit 0, 1 task run
stop file    not set
waiting on you   2 approvals   1 knowledge proposal   1 Forge plan (assignment 7)
queue        3 queued (1 held by its tree, 1 waiting for an answer), 1 running, 2 failed today
spending     today 0.41 of 5.00 USD   month 6.10 of 40.00 USD   held 0.03
             by model: compat_together/... 0.38, bedrock/us.amazon.ergo-1.0 0.03
agents       reporter ok   coder over budget (waits)   reviewer disabled
database     212 MB, oldest stored run 2027-03-02, last backup 6 days ago
```

- **It decides nothing and changes nothing.** Every number is one an existing command
  already prints (`agents tasks`, `agents metrics`, `vanthor usage`, `budget show`,
  `proposals list`, `forge assign list`). The screen is those, side by side.
- `--watch N` draws it again every N seconds until Ctrl-C. Plain text, redrawn: no
  `curses` (it is not in the standard library on Windows) and no terminal UI library (a
  dependency).
- `--json` prints the same as one document, for whatever comes later.
- **The worker's last-seen line is the one new stored thing**: a row per workspace that
  `run-due` writes when it starts and when it ends (when, the exit code, how many tasks).
  Without it "is the box alive?" has no answer short of reading the journal. If the last
  start is older than a few minutes, the line says so: that is the health check.
- Names and objectives on the screen were typed by a person. Anything a model wrote
  (an answer, a plan, a failure text) is not on it: the screen shows counts and IDs, and
  the command that shows the text is the one that already prints it safely.

#### 7.2 `vanthor inbox`

A list of everything that waits for a person, each line with the command that answers
it. In slice 4 it lists what already exists: knowledge proposals (ADR-0021), Forge's
gates (a requirement to approve, a plan, a push, a fix round: ADR-0022), failed tasks
that can be retried, and budget reservations that can be released. Slice 5 adds approval
requests, and with them `inbox show`, `approve` and `decline`.

It adds no way to decide anything that does not exist today. In particular it has no
"approve all", and each existing gate keeps its own command and its own `--sha256`.

#### 7.3 Why not a web UI, and why nothing listens

FOUNDATION lists "web dashboard" first among v0.8's objectives, so this needs a reason
and not only a preference.

- **A page needs a listener, and loopback is not private.** Anything running on the
  machine can connect to a loopback port, and so can a web page in a browser on that
  machine through the browser. A dashboard that can approve a tool call would need
  authentication, protection against forged requests from other pages, and a check of the
  `Host` header against DNS rebinding. Each is known work, and each is a place to get
  wrong in the one component that can say "yes" for a person.
- **The box has no screen.** A page bound to loopback on a headless box is reached by
  forwarding a port over SSH. The person who can do that can run `vanthor status` in the
  same SSH session, with nothing listening.
- **It would need an HTTP server.** The standard library's `http.server` says of itself
  that it is not for production, and a real one is a dependency (the FastAPI item of v0.2
  is still unbuilt for that reason).
- **Authentication is the missing floor.** ADR-0018's slice 4 ("authentication") waits
  for the HTTP API. A dashboard before it would be an API without it.

So: no listener in v0.8, of any kind (decision 7). The hard rule says a listener must
never be public. This plan goes further and has none, because nothing here needs one.

What is lost: a glanceable wall display (FOUNDATION §4.8) and approving from a phone
without an SSH client. `status --json` is the seam for both. When the API is built, with
authentication, as its own ADR, a page is a reader of that document.

### 8. Slice 5: the approval inbox, and a run that is suspended

#### 8.1 What it is for

Today a tool call that needs approval in a background run is declined unless the tool was
approved beforehand for every call (ADR-0020, decision 3). The choice a person has is
"always" or "never". The inbox adds "ask me": the run stops at the call, a person is
shown the call and answers, and the run goes on from there.

ADR-0020 section 12.6 listed five reasons the runtime can't do this. Each needs an answer,
and the answers are the design.

#### 8.2 Three ways, and the one chosen

**(a) Fail the task and let a person retry it with the tool approved.** This is what
happens today. It is not an inbox: the run starts again from nothing, pays again, and may
ask for something else.

**(b) Run the task again, as v0.6 does for a parent that waits** (ADR-0021, section 8).
The run ends at the call, the request is stored, and after the answer the same task is
run again from the beginning, with the approval kept for "this tool with exactly these
arguments, once". It needs no change to the runtime. It fails on what a model is: a
second run does not make the same call with the same arguments. It words a path
differently, or reads something first, and the approval matches nothing. The person would
be asked again about a call that is almost the one they approved. For delegation the
second run works because the harness hands it the children's answers as data. Here it
would have to produce the same output twice.

**(c) Chosen: the run is suspended at the call and goes on from a stored checkpoint.**
The moment is well defined: the model has answered with tool calls, the policy said
"ask" for one of them, and nothing of that call has happened. What a run is at that
moment is small and already has a stored form: the conversation so far (ADR-0016 stores
conversations and resumes them), the counters (iterations, tool calls, tokens, cost), and
the results of the tool calls of the same turn that ran before this one.

#### 8.3 How it works

- **Opt-in per agent.** `agents create | update --ask TOOL` stores a third list beside
  the agent's tools and its pre-approved tools, confirmed and audited like them. Empty by
  default: with nothing stored a background run declines exactly as today, and the
  runtime takes no new path.
- **The approver gets a third answer.** Today it says yes or no. The worker's approver
  may now say *later*, only for a tool on the agent's `--ask` list. The runtime then
  moves the execution from `AWAITING_APPROVAL` to a new ending, `SUSPENDED`, and returns
  an execution record that carries the checkpoint. This is the change to ADR-0006's state
  machine: one state, reachable from one state.
- **The runtime stores nothing and imports nothing new.** It returns the checkpoint, and
  it can be started from one (`resume_from`). `cli/worker.py` stores and loads. The
  dependency direction is untouched, and `vanthor run` never suspends: its approver asks
  at the terminal.
- **Ending the suspended run** (one transaction): the task goes back to `queued` with its
  attempt given back, an approval request row is inserted, the checkpoint is stored, the
  audit record `approval.requested` is appended, and the budget reservation is settled
  with what was spent. **A task with an open request is not due**, the way a task with an
  unfinished child is not (ADR-0021): no new status for every statement of the queue to
  learn, which was 12.6's second reason. The lease simply ends, as for any run.
- **A person answers**, with `vanthor inbox show REQUEST` and then `inbox approve` or
  `inbox decline`. `show` prints the agent, the task and its objective, the tool, and the
  arguments, which are a model's text: through `terminal_safe`, behind the gutter,
  between delimiter lines with a fresh token, as a proposal is printed. `--yes` needs the
  whole `--sha256` that only `show` prints, with the text. One request per command, never
  several, never automatically. **Arguments that can't be shown whole can't be approved**
  (over a bound, or not a text a terminal draws as stored): the request is declined by
  the harness when it is made.
- **The run goes on** when a worker next claims the task: a new run row, a new lease, a
  new reservation. It is built from scratch like every start (the current policy,
  agents, plugins, budget, stop file), and then:
  1. The checkpoint is **consumed in the transaction that claims** the task. It is used
     once.
  2. The counters come from the checkpoint. A suspension must not be a way to get a
     fresh set of limits: iterations, tool calls, tokens and cost continue, and the time
     limit counts the time the run was active, not the time it waited.
  3. **The policy is asked again about the call.** An approval answers the question "a
     person must agree" and nothing else. If the tool was removed from the agent, the
     policy now denies it, or the plugin that provides it changed, the call is declined
     and the model is told so, as it is told today. This was 12.6's fourth reason, the
     stale question: an approval never widens anything, it is bound to the agent's
     revision and the tool's identity as they were shown, and it is checked against
     both.
  4. The call runs if the answer was yes, and is declined if it was no. The loop
     continues with the next call of the same turn.
- **Nobody answers.** A request expires (72 hours unless the agent stores another
  wait). An expired request is a decline, and the run goes on with it. So the worst the
  inbox does when ignored is what happens today, three days later.

#### 8.4 What bounds it

- At most 3 suspensions per task, 50 open requests per workspace, one open request per
  task. Past a bound the call is declined, as today. The bounds are constants.
- **Never twice.** If the worker dies after the approved tool ran and before the run
  ended, the checkpoint is already consumed. The task is taken back like any task whose
  worker died and, with the default of one attempt, is `failed`. An approved call is
  never made a second time from the same approval. With more attempts the task starts
  from the beginning and asks again.
- **The checkpoint is a model's text at rest.** It is cleaned of known secrets before it
  is stored, as stored events are (ADR-0020, decision 30), measured against a bound and
  **never cut**: a conversation with a piece missing is not the conversation. Too large
  means the call is declined and the run goes on, unsuspended. Its SHA-256 is in the
  request's row and in the audit record, and a checkpoint that does not match is not
  used. It is emptied when it is consumed and when its task ends, and `agents prune`
  removes what is left with the task.
- **A checkpoint has a format number.** A VANTHOR that reads a number it does not know
  declines the request and fails the task with `checkpoint_unreadable`. It never
  guesses. This was 12.6's first reason: an upgrade in the middle of a wait must have a
  defined outcome, and "the person retries" is one.
- **Who may not suspend**, in the first build: a checking run (it has no tool), a stage's
  run of Forge (its writes are bound to one run by a lease, and `repo_write` has its own
  approval rule: ADR-0022, decision 65), and `vanthor run`. A delegated task may: to its
  parent it is a child that has not finished, and the parent's wait deadline covers it.
- Migration 21: one table for requests, one for checkpoints, no change to an existing
  one. Whoever writes it decides how a version 20 database is read by a store that only
  looks. I expect "as it is", as every time so far.

#### 8.5 How this differs from agent memory

ADR-0020 section 12.5 deferred agent memory because it is "the first channel from one
run's output into another run's input with no person in between". A checkpoint also
carries a run's text into a later run, so the difference should be said: it is the same
piece of work continuing, it carries the conversation back to the model that wrote it and
to no other task, it exists only between a question to a person and that person's answer,
and it is gone when it is used. It is not a place where a model can leave something for
later. SECURITY.md's sentence "nothing a model wrote reaches a later run" gets an
exception that says exactly this, in the slice that builds it.

#### 8.6 Being told

The reason to want an inbox is to be told (12.6's fifth reason). In v0.8 "told" is
`vanthor status` showing a count. A message to a phone is sending an external
communication through a new external system, which FOUNDATION §15 puts behind explicit
approval, and it belongs with v0.9's interfaces. A request that nobody noticed expires
into a decline, which is safe and is also a way for work to quietly not happen: `status`
shows expired requests for a week.

### 9. Slice 6: workspaces as tenants

"Enterprise", read narrowly: more than one workspace, more than one kind of person, and
records that can be handed to someone. No employer system, and no claim of security that
the design can't back.

#### 9.1 What a role can honestly be

VANTHOR has no authentication. It records the operating-system account that ran a
command (ROADMAP, v0.4: "records the OS account and claims nothing more"). The database
is a file, and everyone who can run `vanthor` against it can also open it with any SQLite
tool. So this must be said first and kept in the documentation's first paragraph:

> **A role in v0.8 is a recorded rule for honest use, like a budget. It is not a security
> boundary.** It stops a person from doing by accident what their role does not do, and
> it makes the audit log say who did what in which role. It does not stop a person who
> can write the database file.

A real boundary needs one process that owns the database and authenticates who asks: the
API with authentication (ADR-0018, slice 4), which is not in v0.8.

It is still worth building, for two reasons. The gate asks for a workflow with different
parties, and the audit trail should show them. And the rules are the ones a real
deployment would enforce: writing them now, as checks in one place, is the part that
carries over.

#### 9.2 The members list

- `vanthor members add | remove | list`, per workspace: an operating-system account name
  and one role. Stored like a policy, confirmed, audited, changed only from `cli/`.
- Four roles, and nothing configurable about them:

| Role | May |
|---|---|
| **owner** | Everything, and the only one who changes members, policy, agents, budgets, secrets, plugins and the sandbox mark |
| **operator** | Answer what waits: inbox requests, proposals, Forge's gates, retry, cancel, stop |
| **requester** | Queue a task for an agent, create a Forge assignment (not approve it), read their own tasks and reports |
| **auditor** | Read everything, export, verify. Change nothing |

- **A workspace with no members list behaves exactly as today**: the account that runs
  the command may do everything. The first `members add` must add an owner.
- **One rule across roles, off by default**: `--four-eyes` on a workspace means the
  account that created an assignment or queued a task is not the account that approves
  its gates. The store compares the two recorded accounts in the write that approves.
  The simulated workflow turns it on.
- The check is one function in `cli/`, called by every command that changes or decides,
  before it opens a store that writes. The role in force goes into the audit record of
  the command. No tool and no model can read or change the list.
- **Roles never give a model anything.** An agent's authority is still its stored tools,
  the policy and the approvals. A role is about which person may type which command.

#### 9.3 Audit export, verification, retention, and the report

- `vanthor audit export --to FILE [--since] [--until]`: the workspace's audit records as
  JSON Lines with their chain hashes, and a small manifest (first and last sequence
  number, the head hash, the count, the file's SHA-256). It never overwrites, and refuses
  the data directory and any registered checkout, as `forge export` does. The export is
  itself an audit record. The log holds tool names and hashes, never arguments or
  requirement text (ADR-0018, ADR-0022), so the file is safer to hand on than the
  database is. It still holds names of agents, tools and accounts.
- `vanthor audit verify FILE`: checks the chain inside the file, with no database. An
  auditor can run it on another machine. What it proves is what the log always proved:
  that the records are consistent with each other. Tamper-evident, not tamper-proof.
- **Retention: reported, not enforced** (decision 9). A workspace can store "keep audit
  records for N days" as a statement, and `status` shows the oldest record against it.
  **Nothing deletes an audit record in v0.8.** Deleting from a hash chain is possible to
  design (export, verify, delete what the verified export covers, leave an anchor record
  carrying the last removed hash so the rest still verifies), and that design is the
  moment the log stops being append-only. At one founder's volume the log grows by
  kilobytes a day. I would rather answer ADR-0018's open retention decision when a
  number forces it than build a delete nobody needs yet.
- `vanthor report TASK | --assignment ID --to FILE`: the "reporting" of the gate. A
  Markdown file the **harness** builds from stored rows: what was asked and by which
  account in which role, each approval with who and when, each run with its agent, model,
  tokens and cost, each verdict, the CI result for an assignment, and the sequence
  numbers of the audit records it rests on. A model's answer is included as marked data
  only with `--with-answers`. **No model writes the report**: a report a model wrote
  about its own work is the thing a report exists to check.

#### 9.4 A local-only workspace

Decision 5 protects repository text in Forge. Nothing protects a workspace's knowledge,
objectives and answers from being sent to a hosted provider: a run uses whatever provider
it is configured with, and `.env.example` says so. With hosted models as the everyday
choice on the box, "this workspace's content never leaves" should be something a person
can store.

`vanthor policy providers local-only` marks a workspace. A run in a marked workspace is
refused unless its provider is on this machine, by the same shared function as sections
4.9 and 6.4. It only narrows, clearing it asks and is audited, and no setting or model
can clear it. It is how recommendation 3 of section 6.6 is enforced and not merely
intended, and it is the form in which "enterprise data stays isolated from household
data" (FOUNDATION §4.5) first becomes a rule in code.

### 10. Slice 7: the simulated enterprise workflow

The gate, as a script a person follows on the box, with the result written to
`docs/trials/`:

```text
workspace "acme-sim", members: an owner, an operator, a requester, an auditor
          (two or more OS accounts on the box), --four-eyes on, a monthly budget
1. requester   vanthor forge assign create sandbox --title ... --requirement-file ...
2. operator    vanthor inbox                      sees the requirement gate
               vanthor forge assign approve ...   GATE 1
3. the timer   the planner runs, on a hosted open-weight model
4. operator    vanthor forge plan approve ...     GATE 2
5. the timer   the coder runs. One tool call needs a person: the run is suspended
6. operator    vanthor inbox show / approve       the run goes on
7. the timer   the reviewer runs and gives a verdict
8. operator    vanthor forge push ...             GATE 3: a draft pull request
9. GitHub CI   runs the tests.  operator: vanthor forge sync
10. requester  vanthor report --assignment ID     what was asked, done, checked, spent
11. auditor    vanthor audit export, then audit verify on the laptop
    a person   reviews and merges on GitHub. No agent merges
```

Assignment, execution, verification and reporting are steps 1, 3 to 7, 7 to 9, and 10 to
11. The sandbox repository is the only repository, as decision 5 requires for a hosted
model. Step 5 needs a coder task that suspends, which section 8.4 excludes for a stage's
run in the first build: so either the simulated workflow uses an ordinary agent's task
for the inbox step beside the assignment, or slice 5's follow-up lifts that exclusion
with its own review. I would use the ordinary task and say so in the result.

The same path runs in CI with the mock provider and the fake GitHub, through the real
CLI in separate processes, as every milestone's gate test does. It shows that the stages
connect and that the roles refuse what they should. It is not the gate.

### 11. Where the code will live

```text
gateway/openai_compat.py   the adapter. Imports core and gateway only
gateway/transport.py       the shared stdlib transport with one deadline per request
                           (after PR #98, as a refactor)
gateway/factory.py         endpoints, the compat_ builder
config/settings.py         the endpoints file, the provider name check
cli/provider_keys.py       the one function that reads a provider key (env, and .env
                           for a command a person typed)
cli/status.py              vanthor status, vanthor inbox (read-only stores)
cli/inbox.py               inbox show | approve | decline: the only caller of the
                           request store's deciding methods
cli/members.py             the members list and the one role check
cli/backup.py, report.py   vanthor backup, vanthor report
cli/audit.py               export and verify, added to what is there
runtime/                   the SUSPENDED ending, resume_from. Nothing else
memory/                    approvals.py and sqlite_approvals.py (requests, checkpoints),
                           members in the policy store, the worker's last-seen row
docs/examples/systemd/     two unit files a person copies
docs/operations/           the box: setup, backup, restore, upgrade
docs/trials/               the protocol and the results of every real-model step
tests/security/            test_provider_gate.py (where a model is, keys),
                           test_inbox_gate.py, test_roles_gate.py, test_box_gate.py
```

No new package. `os.environ` is still read in `config/` and `cli/` only. Only
`memory/sqlite.py` imports `sqlite3`, the backup included. The layer test gets no new
row. AGENTS.md §5 gains a paragraph per slice, in the slice that builds it, as before.

### 12. Not planned for v0.8

- **A web dashboard, an HTTP API, any listener.** Section 7.3, decision 7.
- **Asana, Microsoft Teams, Microsoft Graph, Outlook, SharePoint, meeting transcripts.**
  FOUNDATION §12 lists three of them for v0.8. Each is an external system that holds
  other people's data, and each is the kind of system the founder's employer uses.
  FOUNDATION §4.5 itself requires "separate authorization, security review and an
  approved deployment environment" first. The gate says "simulated", and this plan takes
  it at its word. A stand-in that talks to a fake Asana would teach nothing the queue
  does not. Decision 11.
- **Anything of DorgerSoft or an employer.** Not a repository, not a document, not an
  account. The simulated company is invented.
- **Notifications to a phone or by mail.** Section 8.6.
- **Agent memory.** Still ADR-0020's decisions 6 and 40. Decision 13.
- **Deleting audit records.** Section 9.3.
- **Streaming for the new adapters, SigV4 for Bedrock, a keyring.** Sections 4.6 and
  4.10, and ADR-0018.
- **A local test runner for Forge.** Still ADR-0022's decision 1.
- **Remote access to the box from outside the house.** Section 6.1.
- **Buying the hardware.** FOUNDATION §8: a decision for the founder against a workload.
  Section 6.3 says what VANTHOR needs, which is little, and section 6.6 what local models
  need, which is everything else.

## Alternatives considered

| Option | Why not |
|---|---|
| The `openai` SDK inside the adapter | A dependency, with retries, redirects and proxies on by default. One JSON POST does not need it (4.1) |
| One adapter per provider (Together, Groq, ...) | Six copies of one request shape. The differences are a base URL and a key |
| Bedrock only, through ADR-0023, and no compatible adapter | Leaves every other host and every self-run server out, and ties the box to a key that expires in twelve hours or one "meant for exploration" (4.10) |
| Bedrock through its OpenAI-compatible endpoint instead of Converse | ADR-0023 chose Converse and is another thread's. Once slice 1 exists a person can point an endpoint at it and compare, with no code |
| A default endpoint address | Decides for the person where their text goes |
| Keys in the endpoints file, or in the database | A file that can't be shown, or a secret in a file that is backed up and exported. Names only (4.4) |
| Resolving a host name to decide whether it is local | Whoever answers DNS decides. Three literal spellings, and a check of the connected peer (4.9) |
| Judging a router local when all its routes are | A second reading of the routes that can disagree with the router's (decision 97) |
| Streaming now | Worth nothing unattended, and the least compatible part of the API (4.6) |
| Building slices 3 to 7 first and trying a real model at the end | That is what v0.3 to v0.7 did. Section 3 |
| A service that loops (`agents work` under a supervisor) as the default | Holds keys while idle, restarts against the stop file, and makes a sentence of AGENTS.md untrue. The timer is the v0.5 design (6.1) |
| A daemon VANTHOR installs and starts | Needs a process started by VANTHOR. ADR-0020: never before v1.0 |
| A large local model as the assistant | Does not fit or is too slow on this box (6.6) |
| A local triage model in front of a hosted one, now | The router can't route by difficulty, and delegation by a small model is untested and likely the weakest link (6.6). Look again after part D |
| A web dashboard bound to loopback | A listener that can approve, with no authentication to stand on, for a box with no screen (7.3) |
| A terminal UI with `curses` or a library | Not on Windows in the standard library, or a dependency. A redrawn text screen is enough |
| The inbox as "fail and retry" | It exists today and is not an inbox (8.2 a) |
| The inbox as "run the task again" | A model does not make the same call twice (8.2 b) |
| Keeping a suspended run's process alive | A process that waits days for a person, holding a lease, a reservation and a key |
| Approving several requests at once, or by a rule | An approval is a person reading one call. A rule that approves is a pre-approval, which exists |
| A model that writes the report | A model's account of its own work is what a report is there to check (9.3) |
| Roles as a security boundary on a shared SQLite file | It would be a claim the design can't back (9.1) |
| Separate databases per workspace as "isolation" | Real for file permissions, and a different storage layout for every command. Worth an ADR when a second real person uses the box |
| Real Asana and Teams integrations against personal accounts | New external systems with other people's data, to simulate what the queue already is (12) |

## Decisions for the founder

Each has a recommendation and one line on how to go back. **Decisions 1 to 5 block the
slices named.** The rest are built the recommended way when their slice is built, and are
easy to change.

### Blocking

1. **FOUNDER DECISION REQUIRED: which hosted providers, with which keys** (new external
   systems and API keys; blocks slice 2, and with it every real-model step of section
   3. Slice 1 can be built without it). **Recommendation:** two to begin with. One
   OpenAI-compatible host of open-weight models, used directly and not through an
   aggregator, for everyday work: whichever of Together, Fireworks, Groq or DeepInfra
   has the models and the data terms you prefer, which is yours to read. And Bedrock for
   Ergo (ADR-0023, once PR #98 is merged), used by hand at first because of its key's
   lifetime (4.10). You create both accounts and keys. Put a spending cap or prepaid
   credit on each at the provider, and keep the keys out of the repository. **Revert:**
   delete the keys at the provider. VANTHOR goes back to the mock provider and Ollama.
2. **FOUNDER DECISION REQUIRED: the first real run, and what it may spend** (spending
   money; blocks slice 2). This is ADR-0022's decision 6 and ADR-0021's 16, 26, 42 and 58
   asked once more, now with a protocol (section 5). **Recommendation:** yes, as the
   first thing after slice 1, in a workspace of its own with a budget of USD 1 per run, 5
   per day and 10 in all. I expect it to use a fraction of that. **Revert:** none
   needed: it writes a results file and a devlog. `vanthor stop` ends it at any moment.
3. **FOUNDER DECISION REQUIRED: how the box runs the worker, and on what** (ADR-0020's
   decision 1 at last; blocks slice 3). **Recommendation:** Linux (Debian or Ubuntu
   LTS), a dedicated account, and a systemd timer that starts `vanthor agents run-due`
   every minute, from two unit files you copy and enable yourself. VANTHOR installs
   nothing. **Revert:** `systemctl disable --now vanthor-worker.timer`. Everything is
   still runnable by hand.
4. **FOUNDER DECISION REQUIRED: an unattended run on a hosted provider needs a price, a
   budget and a per-run limit** (ADR-0020's decision 5; blocks enabling the timer with a
   key, so the second half of slice 3). It changes what works today: a background agent
   on a hosted provider with no budget stops until one is set. **Recommendation:** yes.
   **Revert:** one function in the worker, and the tasks it passed over are still
   queued.
5. **FOUNDER DECISION REQUIRED: the runtime may suspend a run** (blocks slice 5). It adds
   one ending to the state machine of ADR-0006, stores a model's conversation between a
   question and its answer, and puts an exception into a sentence of SECURITY.md (8.5).
   Options: (a) leave it as today, declined; (b) the task is run again; (c) a checkpoint.
   **Recommendation:** (c), opt-in per agent, and not started before part B of the trial.
   **Revert:** remove an agent's `--ask` list and it declines as today. The state and the
   two tables then go unused.

### Not blocking: built the recommended way, easy to change

6. **An OpenAI-compatible endpoint at a loopback address counts as local for decision 5,
   exactly as Ollama does** (4.9). Until you confirm it, every such endpoint counts as
   hosted and is allowed for the sandbox only, which needs no decision. The change is one
   branch in `provider_refusal`, in a commit that names this decision. **Recommendation:**
   yes, with the peer check. **Revert:** remove the branch.
7. **No web UI and no listener in v0.8** (7.3). FOUNDATION lists a web dashboard for this
   milestone, so this is a departure you should see. **Recommendation:** `vanthor status`
   and `vanthor inbox`, and a page later as a reader of `status --json`, after an API
   with authentication has its own ADR. **Revert:** nothing to undo.
8. **A role is a recorded rule by operating-system account, for honest use, and not a
   security boundary** (9.1). **Recommendation:** build it and say so in the first
   paragraph of its documentation. **Revert:** `members remove` until the list is empty.
9. **Audit records are exported and verified, and never deleted in v0.8** (9.3). A stored
   retention period is reported, not enforced. **Recommendation:** yes, until the size of
   the log is a number worth acting on. **Revert:** nothing to undo.
10. **A workspace can be marked local-only** (9.4). **Recommendation:** yes. It is the
    first rule about where a workspace's content may go outside Forge. **Revert:** clear
    the mark.
11. **No Asana, Teams or transcript integration in v0.8, although FOUNDATION §12 lists
    them** (12). **Recommendation:** leave them out until there is a separate
    authorization and an approved environment, as FOUNDATION §4.5 requires. **Revert:**
    a later ADR per integration.
12. **A local server that forwards to a hosted model** (4.9). VANTHOR can't see it, for
    Ollama today or for any local endpoint. **Recommendation:** say it plainly in
    SECURITY.md and the setup guide now. Whether `provider_refusal` should also refuse
    model names known to be forwarded is yours, because that function changes only with
    you: I would add it for the names I can confirm, and I have not confirmed any.
    **Revert:** a documentation line.
13. **Agent memory stays deferred** (ADR-0020, decisions 6 and 40). It is what an
    "assistant" will want next. **Recommendation:** decide after part B of the trial,
    which shows how a real model treats text marked as data. **Revert:** nothing built.
14. **Slice 1 waits for PR #98** (4.10). **Recommendation:** merge or decline #98 first.
    If it will wait more than a few days, say so and slice 1 goes first. **Revert:** a
    rebase, by whichever branch comes second.

## Consequences

- VANTHOR can reach most hosts of open-weight models through one adapter, with no new
  dependency. The price of that is every host's small differences, found one at a time.
- For the first time a plan puts a real-model run before the features that depend on it,
  and says which features wait. If the founder says "not yet" again, slice 7 and the gate
  wait with it, and the roadmap will say "built, not shown" in so many words.
- The box runs VANTHOR with no VANTHOR process between tasks. Latency is up to a minute,
  and nothing holds a key while idle.
- Money can now be spent with nobody there. What bounds it is a budget VANTHOR enforces
  from an estimate and a cap the provider enforces from its own count. Both are needed.
- The runtime's state machine changes for the first time since v0.1, by one ending. A
  run is no longer always one process from start to end, and the documentation that says
  so is rewritten in slice 5.
- Mission Control is a terminal screen. The founder who wanted a dashboard gets a
  command, and the seam for a dashboard.
- "Enterprise" is a second workspace, four roles that are honest about what they are, an
  export and a report. Three objectives of FOUNDATION §12 (Asana, Teams, transcripts) are
  not done in v0.8, on purpose and by name.
- Two rules of AGENTS.md change when their slices are built: a second caller of
  `config/envfile.read_variable`, and `provider_refusal` learning one more local case.
  Each needs the founder's decision named in its commit.
- One migration (21), two tables, and one small table or row for the worker's last-seen
  mark. No existing table changes.
- The plan depends on a pull request it does not own. If ADR-0023 changes in review,
  sections 4.2, 4.5 and 4.10 are the ones to read again.
- Hosted models as the everyday choice make "what leaves the box" a daily fact and not a
  Forge detail. The local-only mark is the first general answer, and it is coarse: a
  whole workspace or nothing.

## Security implications

- **A provider key is the widest thing this plan adds.** VANTHOR sends it to one host a
  person named, over verified TLS, with no redirect and no proxy. The key itself can do
  whatever the provider lets it, which for most is "spend until the account's limit".
  The limit at the provider is not replaced by anything in VANTHOR.
- **A key at rest on the box** is in a file the worker's account can read. Whoever has
  that account, or root, or the disk, has the key. Disk encryption and a keyring are both
  outside this plan, and both are the founder's.
- **Everything a hosted model answers is untrusted**, as always, and now comes from
  several vendors' models through hosts that each shape it slightly differently. Tool
  arguments are parsed strictly and never repaired, sizes are capped, and an unknown
  shape is an error and not a guess.
- **Decision 5 holds without touching its function**: an unknown provider name is hosted.
  The one widening (loopback) is small, literal, checked at the socket, and waits for
  the founder. The gap behind a local server (decision 12) is real and is a person's to
  close.
- **More text leaves the machine, more often.** Objectives, instructions, retrieved
  knowledge, tool results and delegated answers go to the configured provider on every
  run. Nothing in VANTHOR classifies content. The controls are which workspace a thing
  is in, whether that workspace is local-only, and what a person chose to store.
- **Unattended spending is bounded three ways**: the refusal of a hosted run without a
  budget (decision 4), the reservation that makes the budget hold under several workers
  (ADR-0018), and the stop file. A budget is still enforced from a local file and a
  person's price table: it limits honest use and honest mistakes.
- **The timer is authority.** Whoever can edit the unit file or the environment file
  decides what runs every minute and with which keys. They belong to root, not to the
  worker's account, and the guide says so.
- **A suspended run stores a conversation**, cleaned of known secrets, bound by a hash,
  used once. It is new data at rest that a model wrote, and it is read back into a
  model. An approval answers one question and never overrides the policy, which is asked
  again when the run goes on. The person approves arguments a model wrote: they are
  printed as data, and what can't be shown whole can't be approved.
- **An approval given later is still an approval of a whole call.** A person who
  approves quickly from a list is the weak point, as with `--approve`. One request per
  command and the required hash are friction on purpose.
- **Roles are not access control.** Anyone who can write the database can do anything,
  and the documentation must never suggest otherwise. What roles add is a record of who
  acted as what.
- **An audit export and a backup are copies.** The export holds names and hashes. The
  backup holds everything, in plain text. Where they are put is outside VANTHOR.
- **Nothing listens.** The box's exposure to the network is the operating system's SSH
  server and the outbound HTTPS calls to the providers a person named and, for Forge, to
  GitHub.
- **Nothing here has met a real model**, and this plan is the first to schedule the
  meeting before building on it.
