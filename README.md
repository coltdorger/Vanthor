# VANTHOR

**VANTHOR** is a persistent, modular, model-agnostic AI agent harness, engineered from scratch.

It isn't a language model and it isn't a chatbot. It's the infrastructure *around* models: the
runtime, tool layer, permissions, context and observability that let a model do bounded, useful,
auditable work. See [FOUNDATION.md](FOUNDATION.md) for the full charter.

> **Status:** the package version is still `0.1.0`, and the code is well past it. What is
> shipped, what is off by default and what has only ever met a mock provider is in the
> [capability matrix](docs/development/capability-matrix.md), with dated evidence. What is
> planned is in [ROADMAP.md](ROADMAP.md).

## What works today

```text
$ vanthor run "Calculate 25 multiplied by 17"
[VANTHOR] Runtime initialized (provider=mock, granted tools=['calculator'])
[VANTHOR] Execution exe_… created (session ses_…)
[CORE] State: created -> running
[MODEL] Invoking mock provider (iteration 1)
[MODEL] mock/mock-arithmetic-1 responded: tool_use (83 in / 12 out tokens)
[CORE] State: running -> awaiting_tool
[AGENT] Tool requested: calculator {"operation": "multiply", "a": 25, "b": 17}
[TOOL] Arguments validated
[POLICY] Tool execution authorized
[TOOL] Execution completed. Result: {"operation":"multiply","a":25,"b":17,"result":425}
[CONTEXT] 1 tool result(s) appended
[CORE] State: awaiting_tool -> running
[MODEL] Invoking mock provider (iteration 2)
[MODEL] mock/mock-arithmetic-1 responded: end_turn (109 in / 4 out tokens)
[CORE] State: running -> completed
[USAGE] 2 model call(s), 192 in / 16 out tokens, cost unknown (no price for mock/mock-arithmetic-1)
[CORE] Execution completed in 2 iteration(s)

VANTHOR: The result is 425.
```

That output is real: it's what the code in this repository prints. The negative paths can be
demonstrated too:

| Command | What it shows |
|---|---|
| `vanthor policy deny calculator`, then `vanthor run "Calculate 25 multiplied by 17"` | Default-deny policy blocks the tool and the model is told why (`vanthor policy allow calculator` takes it back) |
| `vanthor run "Calculate 25 multiplied by 17" --deny-tool calculator` | A tool taken away for one run is not shown to the model at all |
| `vanthor run x --scenario unknown-tool` | A model asking for a tool that doesn't exist (`shell`) is rejected safely |
| `vanthor run x --scenario invalid-args` | Schema validation rejects `"a": "twenty-five"` before policy or execution |
| `vanthor run x --scenario runaway --max-iterations 3` | A model stuck in a tool loop ends in `budget_exhausted` |
| `vanthor run x --scenario provider-error` | A provider outage ends in `failed` with a clear error code |
| `vanthor run x --scenario flaky-provider` | A transient provider error is retried once, then the run succeeds |
| `vanthor run "Calculate 6 times 7" --json` | A machine-readable execution summary, with per-model token usage and cost |
| `vanthor run "..." --events-file events.jsonl` | Every structured event written as JSONL |
| `vanthor run "Calculate 25 multiplied by 17" --stream` | The model's text shown live as it arrives (`[STREAM]` lines on stderr) |
| `vanthor run x --scenario stream-cut --stream` | A stream that drops mid-answer fails the run instead of retrying behind half an answer |
| `vanthor run "What is 6 times 7?" --provider ollama --model llama3.2` | The same loop driven by a local model (see below) |
| `vanthor run "What is 6 times 7?" --provider anthropic --model <model-id>` | The same loop driven by a hosted model (needs the optional extra and an API key, see below) |
| `vanthor run "Calculate 25 multiplied by 17" --save` then `vanthor run "Now multiply that by 2" --resume` | A second, separate process continues the first one's conversation (see below) |
| `vanthor sessions list` | Stored conversations, which can be shown, renamed, rewound and deleted |
| `vanthor knowledge add notes.md` then `vanthor run "a question about the notes"` | A later, separate process is shown the relevant part of a stored document, as untrusted reference data (see below) |
| `vanthor tools` | The tools of this workspace, their risk level and what its policy says about them |
| `vanthor plugins enable example-notes` then `vanthor run x --scenario plugin-demo` | A plugin's tool runs only in the workspace where a person enabled it, and a tool that needs approval waits for one (see below) |
| `vanthor budget set day 2.00` then `vanthor budget show` and `vanthor usage` | A spending limit for all runs of a workspace per UTC day, what is spent and reserved, and usage by day or model (see below) |
| `vanthor run x --scenario slow`, then Ctrl-C | The run ends as `cancelled`, cleanly, with exit code 130. `vanthor stop` from another terminal does the same for every run |
| `vanthor secrets map PLUGIN NAME VARIABLE` and `vanthor secrets list` | A plugin is handed one named secret from an environment variable. Values are never shown or stored |
| `vanthor agents create reporter --tool calculator`, `vanthor agents enqueue reporter "..."`, then `vanthor agents run-due` | A registered agent completes queued tasks with nobody at the terminal, and the answers are there afterwards (see below) |
| `vanthor agents schedule add tick reporter "every 15m" "Calculate 6 times 7" --start-now`, then `vanthor agents run-due` | A schedule queues its task by itself and the worker runs it. Run `run-due` again: nothing is queued twice |
| `vanthor agents log TASK_ID` | What a background run did, event by event, after the fact. Secrets are removed before anything is stored |
| `vanthor agents create checker --tool calculator`, `vanthor agents trigger add checked reporter completed checker "Calculate 3 plus 4"`, `vanthor agents enqueue reporter "..."`, then `vanthor agents run-due` | When the reporter's task completes, the checker's task is queued and run by the same start |
| `vanthor agents create lead --tool delegate --tool calculator --delegate-to math`, `vanthor agents enqueue lead "Ask math to calculate 17 times 25"`, `vanthor agents run-due`, then `vanthor agents tree TASK_ID` | One agent asks another, waits in the queue, and answers with what came back. The tree shows which run asked whom (needs `delegate` in `VANTHOR_ALLOWED_TOOLS`, or a rule for it in the workspace's stored policy if it has one, see below) |
| `vanthor agents update lead --propose-knowledge`, a delegated task, then `vanthor knowledge proposals list \| show ID \| accept ID` | A delegated answer waits as a proposal that no run is shown. It becomes project knowledge only when you accept it, one at a time |
| `vanthor forge repo add sandbox --path ../forge-checkout --writable 'src/**'`, `vanthor forge assign create sandbox --title "..." --requirement-file req.md`, then `vanthor forge assign approve ID` | An engineering assignment is stored and approved by you, with the commit it starts from. **By default nothing runs from it** (v0.7: see below) |
| `vanthor forge show ID`, then `vanthor forge export ID --to FILE --sha256 HASH` | The files written for an assignment, as a diff VANTHOR built, and that diff as a patch file for `git apply`. **By default nothing writes for an assignment** (v0.7: the planner and coder runs of slice 3 are off unless `VANTHOR_FORGE_RUNS` is set) |
| `vanthor forge repo github sandbox --repo YOU/vanthor-forge-sandbox --token-env VANTHOR_SANDBOX_TOKEN`, then `vanthor forge push ID` | A ready assignment's change set becomes one commit on a new branch `vanthor/ID` and one **draft** pull request on that private GitHub repository, after you were shown all of it and said yes. Only for the repository you marked as the sandbox. VANTHOR can't merge. **Not yet tried against the real GitHub** (v0.7, slice 5) |
| `vanthor forge sync ID`, and after a failure `vanthor forge fix ID` | Reads from GitHub how CI ended for the commit you pushed: passed, failed, not finished, or none. **VANTHOR runs no test itself.** If CI failed, `forge fix` shows you what it reported, asks, and gives the coder one more task with that text as data. `forge push ID` then adds one commit to the same pull request, never forced. At most three fix rounds (v0.7, slice 6) |
| `vanthor audit list` and `vanthor audit verify` | Every policy decision, approval and policy change of this workspace, in a hash-chained log |

## Quick start

Requires **Python 3.12+** and **[uv](https://docs.astral.sh/uv/)**.

```bash
git clone https://github.com/coltdorger/vanthor.git
cd vanthor
uv sync                       # creates .venv with the pinned dependencies from uv.lock
uv run vanthor run "Calculate 25 multiplied by 17"
```

### Using a local model (Ollama): the recommended first real provider

The default provider is the mock, so nothing above needs a model. The recommended way to try a
real model is a local, open-weight one through [Ollama](https://ollama.com): it costs nothing per
call and needs no API key. Start Ollama (open the app, or run `ollama serve`), pull a model that
supports tool calling, and pick it:

```bash
ollama pull qwen3:8b          # about 16 GB of RAM; on a smaller machine use qwen3:4b or llama3.2
uv run vanthor run "What is 25 multiplied by 17?" --provider ollama --model qwen3:8b --stream
```

These are starting suggestions, not benchmarked choices: any Ollama model tagged for tool use
works. To make it the default for your shell, set `VANTHOR_PROVIDER=ollama` and
`VANTHOR_MODEL=qwen3:8b`. To make cost reporting say `0` instead of "unknown", price the model at
zero in a price table (see below).

`VANTHOR_PROVIDER`, `VANTHOR_MODEL` and `VANTHOR_OLLAMA_BASE_URL` (default
`http://127.0.0.1:11434`) set the same things from the environment. See
[.env.example](.env.example). A small local model won't always choose to call the tool or phrase
its answer the same way twice. The harness's behavior (validation, policy, limits, events) is
identical either way.

### Using a hosted model (Anthropic)

The Anthropic adapter uses the vendor's Python SDK, which is an **optional extra**: the base
install doesn't include it, and nothing else in VANTHOR needs it. Install it, set your API key
and choose a model:

```bash
uv sync --extra anthropic            # plain `uv sync` (the dev setup) already includes it
export ANTHROPIC_API_KEY=...         # from your Anthropic account. Never commit it
export VANTHOR_MODEL=<model-id>      # a model your key can use. There is no default
uv run vanthor run "What is 25 multiplied by 17?" --provider anthropic
```

On Windows PowerShell use `$env:ANTHROPIC_API_KEY = "..."` and `$env:VANTHOR_MODEL = "..."`.

- **This costs money, and your prompts leave your machine.** Every other provider so far runs
  locally. Set `VANTHOR_MAX_COST` with a price table (next section) if you want a hard stop.
- The key is read only from `ANTHROPIC_API_KEY`. VANTHOR never prints it, logs it or puts it in
  an event, and ignores proxy variables and redirects so it only goes to the API.
- Without the extra installed, selecting the provider is a clear error telling you to install it.
- `--stream` works, and a routes file can name `"provider": "anthropic"` next to a local model.
- Not supported yet: extended thinking, prompt caching and image input.

The reasoning is in
[ADR-0014](docs/decisions/0014-anthropic-adapter-and-optional-provider-dependencies.md).


### Using an OpenAI-compatible host, or a server you run

One adapter reaches every host that speaks the common `chat/completions` API (OpenRouter,
Together, Fireworks, Groq, DeepInfra) and servers such as vLLM or llama.cpp. It needs no
extra and no SDK. **There is no default address**: you name each endpoint in a file, and
the file names the *variable* that holds its key, never the key.

```bash
# docs/examples/endpoints.json names an endpoint "openrouter" with
# "key_env": "VANTHOR_OPENROUTER_API_KEY". Put a spending cap on the key at the provider.
export VANTHOR_ENDPOINTS_FILE=docs/examples/endpoints.json
export VANTHOR_OPENROUTER_API_KEY=...        # or one line of .env in this directory
uv run vanthor run "What is 25 multiplied by 17?" \
  --provider compat_openrouter --model A-MODEL-ID-FROM-THE-HOSTS-CATALOGUE --stream
```

A hosted model costs money, and your prompt is sent to that host (and, through an
aggregator, to the host it picks). VANTHOR ships no prices: add the model to your price
table under the provider name (`compat_openrouter`), or its cost is reported as unknown
and a run with a cost limit stops. An endpoint can also be a route of a chain
(`{"provider": "compat_openrouter", "model": "..."}`). See ADR-0024, sections 4 and 17.

A model that reasons before it answers needs more output tokens and more time than the
defaults (1,024 tokens, 60 seconds). Give them to its endpoint alone, in the endpoints
file: `"max_output_tokens": 8192, "timeout_seconds": 300` (the example file does, for
`openrouter`), and pass `--timeout` for the run as a whole. Two things to expect with a
cost limit or a budget: an answer cut at the output limit runs no tool and fails as
`output_truncated`, and a call that failed after it was sent is not retried, because it
may already have been billed (`cost_unknown`).

**The first run with real money**, step by step for Windows PowerShell (the key, the
price table, three budgets, one run whole and one streamed, reading `vanthor usage`):
[docs/runbooks/first-real-run.md](docs/runbooks/first-real-run.md).

### Using Amazon Bedrock (Ergo, Nova and other Bedrock models)

The Bedrock adapter calls Bedrock's Converse API with a **Bedrock API key** and needs no extra
install. Make a key in the Bedrock console (a short-term key lasts up to 12 hours and works only
in the region it was made in), then:

```powershell
$env:AWS_BEARER_TOKEN_BEDROCK = "..."        # never commit it
$env:VANTHOR_BEDROCK_REGION = "us-east-1"    # the region the key was made in
$env:VANTHOR_MODEL = "us.amazon.ergo-1.0"    # or us.amazon.nova-2-lite-v1:0, ...
$env:VANTHOR_MAX_OUTPUT_TOKENS = "8192"      # Ergo always reasons first
uv run vanthor run "What is 25 multiplied by 17?" --provider bedrock
```

- **This costs money, and your prompts leave your machine.**
- Cross-region models need the profile prefix (`us.` or `global.`) in the model ID.
- No streaming yet: `--stream` falls back to whole responses. The reasoning in
  [ADR-0023](docs/decisions/0023-bedrock-adapter.md).

### Token usage, cost and routing

Every run reports its token usage per provider and model, in the `[USAGE]` line, in the
`usage.reported` event and in `--json`. Cost needs prices, and VANTHOR ships none: point
`VANTHOR_PRICE_TABLE` at a JSON file of your own
([docs/examples/price-table.json](docs/examples/price-table.json) prices the mock and a local
model at zero).

```bash
VANTHOR_PRICE_TABLE=docs/examples/price-table.json uv run vanthor run "Calculate 6 times 7"
# ... [USAGE] 2 model call(s), 187 in / 16 out tokens, cost 0 USD
```

A model that isn't in the table makes the cost **unknown** (`null` in JSON), never `0`.
`VANTHOR_MAX_COST` is the most a run may cost. It is asked before each model call: a call that
could take the run past it is not made, and the run ends as `budget_exhausted` and says what the
call could have cost. "Could" is an upper bound (the request's size and the whole output limit,
at the model's price), several times what a typical call costs, so leave room for it: a limit
below one call's bound makes no call at all.

To choose between several models, set `VANTHOR_PROVIDER=router` and list the routes in a file
([docs/examples/routes.json](docs/examples/routes.json)) named by `VANTHOR_ROUTES_FILE`. The first
route is preferred, a request that needs tools skips routes that can't use them, and a transient
failure falls back to the next route. The reasoning is in
[ADR-0012](docs/decisions/0012-usage-cost-accounting-and-model-routing.md).

**Routes by purpose** (v0.8, ADR-0024 section 13). The same file can name several chains, one
per kind of work, each with its own fallback order
([docs/examples/routes-by-purpose.json](docs/examples/routes-by-purpose.json)). The chain `chat`
is the provider `route_chat`:

```bash
VANTHOR_ROUTES_FILE=routes.json uv run vanthor run "hello" --provider route_chat --stream
uv run vanthor agents update coder --provider route_work   # an agent asks its own chain
uv run vanthor usage --by route                            # chat/fast, work/main, ...
```

A person wrote down which work gets which chain. Nothing reads a request and guesses how hard it
is. Only a retryable failure moves to the next route, and **when it does, a second host reads
the text**: both are hosts you named in the file. For a streamed answer a chain leaves a route
that has sent nothing after `VANTHOR_FIRST_EVENT_SECONDS` (10 by default). The chain keeps no
state, so while the first host is down every call waits that long: swap two lines of the file.
A route left that way is counted as "usage unknown", so under a cost limit a paid first route
stops the run instead of falling back (decision 24 of the ADR says why, and what could change).
A chain counts as a hosted provider whatever its routes are.

Three things to know before you write the file. Attempts wrap around: after the last route the
next attempt is the first again, so **a chain of one route has no fallback** and a retry asks
the same route a second time. A key written twice (two `"chat"` chains) is refused, and so is
a chain with two routes of one name, in every chain of the file, when the file is read.
And `VANTHOR_FIRST_EVENT_SECONDS` must be less than `VANTHOR_PROVIDER_TIMEOUT_SECONDS` when a
chain is the provider: at or past it the wait could never end early.

### Streaming

`--stream` asks the provider for a streamed response and shows the text while it is being
generated, which matters most with a slow local model (add `--provider ollama --model llama3.2`):

```bash
uv run vanthor run "Calculate 25 multiplied by 17" --stream
# ... [MODEL] Invoking mock provider (iteration 2)
# ... [STREAM] The result is 425.
```

The live text is progress, so it goes to stderr with the other tagged lines. stdout still gets
only the final `VANTHOR: ...` line, and `--quiet` and `--json` print exactly what they print
without the flag. Tool calls are never acted on until the whole response has arrived, and a
stream that fails after text has appeared is not retried. The reasoning is in
[ADR-0013](docs/decisions/0013-streaming-responses.md).

### Persistent sessions

By default `vanthor run` stores nothing. Ask for it, and a later run can pick the conversation up:

```bash
uv run vanthor run "Calculate 25 multiplied by 17" --save      # VANTHOR: The result is 425.
uv run vanthor run "Now multiply that by 2" --resume           # VANTHOR: The result is 850.
uv run vanthor run "What was the previous result?" --resume    # VANTHOR: The previous result was 850.

uv run vanthor sessions list              # what is stored, newest first
uv run vanthor sessions show <id>         # every message of one conversation
uv run vanthor sessions rename <id> "A better title"
uv run vanthor sessions rewind <id>       # remove the last turn
uv run vanthor sessions delete <id>       # remove the conversation
```

Each command is its own process. The only thing they share is a SQLite file, which a saving run
names before it starts (`[SESSION] Saving this conversation to ...`). It lives in your per-user
data directory (`%LOCALAPPDATA%\vanthor\vanthor.db` on Windows) unless `VANTHOR_DB_PATH` or
`VANTHOR_DATA_DIR` says otherwise, and it is not encrypted. `--session <id>` continues a specific
conversation, `VANTHOR_PERSIST_SESSIONS=true` saves every run, and `--no-save` skips one.

Sessions belong to a user and a workspace (`VANTHOR_USER_ID`, `VANTHOR_WORKSPACE_ID`), and one
can't see another's. Only runs that complete are saved, and a long history is sent to the model
only up to a budget (`VANTHOR_MAX_CONTEXT_MESSAGES`, `VANTHOR_MAX_CONTEXT_CHARS`), newest turns
first. The reasoning is in [ADR-0016](docs/decisions/0016-persistent-sessions-and-resume.md).

### Project knowledge

Store a document once, and later runs are shown the parts that are relevant to what they are asked:

```bash
uv run vanthor knowledge add notes/deploy.md       # added doc_4b09a20a892b  1 chunk(s)  deploy.md
uv run vanthor run "Which port does the staging server use?"
# [KNOWLEDGE] Retrieved 1 chunk(s) by lexical search, 1 sent as untrusted reference data: doc_4b09a20a892b#0
# VANTHOR: According to deploy.md (chunk 0): The staging server listens on port 8443.

uv run vanthor knowledge add docs --recursive      # every .md, .markdown and .txt under docs/
uv run vanthor knowledge list                      # what is stored
uv run vanthor knowledge show <id>                 # a document's source, hash and chunks
uv run vanthor knowledge search "staging port"     # what a run would retrieve, without running one
uv run vanthor knowledge remove <id>               # delete it, with its chunks and embeddings
```

- **Only you add knowledge.** (An agent's answer can be *proposed*, and still only you
  decide: see "Agents" below.) `knowledge add` reads the files you name: plain text and Markdown,
  UTF-8, at most 1 MiB each. A directory needs `--recursive`, hidden folders are skipped and
  symbolic links inside it are never followed. A path that is itself a symbolic link is refused
  too (a glob like `notes/*.md` names links without showing them to you) unless you pass
  `--follow-symlinks`. Text is stored normalized (NFKC) with invisible characters removed. The
  model has no tool to read files.
- **Adding a file again** replaces it if its content changed and does nothing if it didn't. That
  is also how you correct a document: edit the file, add it again.
- **Search is lexical by default** (SQLite FTS5 with BM25 ranking: no model, no network). Set
  `VANTHOR_EMBEDDING_MODEL` (for example `nomic-embed-text`, after `ollama pull nomic-embed-text`)
  to add semantic search through Ollama. If Ollama can't be reached, the run falls back to
  lexical search and says so.
- **Retrieved text is data, not instructions.** It is sent to the model as a clearly delimited
  reference message, with the document and chunk it came from. Nothing in a document can change
  which tools exist, what the policy grants or what the limits are.
- **It is on once you have stored something**, and stored text that matches is sent to whatever
  provider you run with. `--no-knowledge` skips it for one run and `VANTHOR_KNOWLEDGE=false` for
  all of them.

Knowledge lives in the same database as sessions and belongs to the same user and workspace. The
reasoning is in [ADR-0017](docs/decisions/0017-project-knowledge-ingestion-and-retrieval.md).

### Plugins, permissions and the audit log

Enable only code you trust with your account. Foreground `run`, `chat` and
`tools` load enabled plugins only when standard input and standard error are
both terminals. Workers omit plugins even at a terminal. This applies in both
plugin modes and with preapproved tools. The examples below assume a terminal.

```bash
export PYTHONPATH=examples/plugins                      # a plugin must be importable...
export VANTHOR_PLUGIN_MODULES=vanthor_example_notes     # ...and named. That makes it available
uv run vanthor plugins list                             # example-notes   available   0.1.0   2 tool(s)
uv run vanthor plugins show example-notes               # what it declares, read without running it
uv run vanthor plugins enable example-notes             # asks first. Enables it for this workspace only
uv run vanthor run x --scenario plugin-demo             # its read-only tool runs, the other asks you
uv run vanthor run x --scenario plugin-demo --approve example_notes_remember   # approved in advance
VANTHOR_WORKSPACE_ID=household uv run vanthor run x --scenario plugin-demo     # unknown tool: not enabled there

uv run vanthor policy show                              # this workspace's rules
uv run vanthor policy require-approval calculator       # allow | require-approval | deny
uv run vanthor audit list                               # who decided what, in order
uv run vanthor audit verify                             # recompute the hash chain
```

- **Enabling a plugin means trusting its code.** `plugins enable` says so before it asks. What
  VANTHOR enforces is everything around the code: the plugin registers exactly the tools its
  manifest declares, the model can reach them only in a workspace where a person enabled the
  plugin, and only as that workspace's policy allows.
- **A plugin runs in a process of its own**
  ([ADR-0019](docs/decisions/0019-plugin-host-process.md)). It can't reach into VANTHOR's
  memory, it is not handed your API key or any `VANTHOR_*` setting, and a tool that hangs is
  ended at its timeout, on Ctrl-C and on `vanthor stop`. **It is not a sandbox:** the plugin
  still runs as you and can read and write your files and use the network.
  [SECURITY.md](SECURITY.md) lists what is and is not prevented, and
  `tests/security/evaluation/` tests both lists. `VANTHOR_PLUGIN_ISOLATION=in_process` runs
  plugins inside VANTHOR instead, for debugging one.
- **An approval is for what was on disk.** The grant pins the manifest and every file of the
  plugin's package by SHA-256. If either changes, runs in that workspace stop until you approve
  it again with `plugins enable`.
- **Each workspace has its own policy** (`VANTHOR_USER_ID`, `VANTHOR_WORKSPACE_ID`). A tool has
  a rule (`allow` or `approval`) or it is denied. Until you change something, the policy is "the
  built-in tools in `VANTHOR_ALLOWED_TOOLS`", and nothing is stored.
- **Only a person changes policy**, with `vanthor policy` and `vanthor plugins`. A change that
  widens what the model may do is confirmed on the terminal, or with `--yes` where there is none.
  No tool edits policy and nothing a model writes can.
- **Approval** is asked on the terminal, showing the tool and the arguments the model wrote.
  Only `y` or `yes` approves. Without a terminal the call is declined, unless `--approve TOOL`
  named it for that run. The run's timeout keeps counting while it waits, so give interactive
  runs a larger `--timeout`.
- **The audit log** records every policy decision, approval, plugin change and policy change of
  a workspace that has a stored policy (or of every run with `VANTHOR_AUDIT=true`). It holds
  tool names and a keyed digest of the arguments, never the arguments (the key is in
  `<database>.audit-key`: delete it and the old digests match nothing any more). It is append-only and
  hash-chained: `audit verify` finds a record that was edited, removed or reordered. It can't
  stop someone who can write the database file from rewriting the whole chain, and it can't see
  the newest records being cut off unless you kept the head hash it prints
  (`audit verify --expect-head HASH`).

### Spending limits, stopping a run, and secrets

```bash
export VANTHOR_PRICE_TABLE=prices.json     # a budget is in the price table's currency
vanthor budget set run 0.25                # the most any single run may spend
vanthor budget set day 2.00                # all runs of this workspace, per UTC day
vanthor budget set month 20
vanthor budget show                        # spent, reserved, left, and when it resets
vanthor usage --by model --days 7

vanthor stop                               # no run starts, running ones end at their next step
vanthor stop --clear
vanthor status                             # one screen: last run, what waits, queue, spending
vanthor inbox                              # what waits for you, each with its command. Reads only

vanthor chat                               # the assistant: a conversation that remembers (docs/development/assistant.md)
vanthor memory list                        # what it remembers. `memory forget ID` deletes
vanthor chat allow claude_code --external  # an external agent, SIMULATED in v0.8: recorded, never started
vanthor chat eval --cost-cap 0.25          # does the chat model dispatch well? 20 requests, to fakes
vanthor policy providers local-only        # this workspace only runs models on this machine

vanthor secrets map weather api_token WEATHER_TOKEN   # the NAME of a variable, never a value
vanthor secrets list                                  # names, and whether each is set
```

- **A budget is shared by every run of a workspace, and two runs can't spend the same money.**
  Each run reserves its share before it calls a model and reports what it cost when it ends.
  Without a `run` budget (or `VANTHOR_MAX_COST`) a run reserves everything that is left, so set
  one. A model with no price is not started under a budget, and a cost that can't be computed
  counts as the whole reservation until you run `vanthor budget release RUN_ID`.
- **A budget is not passed by the call that reaches it.** Before each model call the most it can
  cost is compared with what the run may still spend, and a call that does not fit is not made.
  A background task whose first call does not fit what the day has left is handed back and
  waits. It is not failed.
- **Setting, raising or clearing a budget asks first** (or takes `--yes`) and is written to the
  audit log. Lowering one is not asked about.
- **Ctrl-C ends the run as `cancelled`**: events, usage and an audit record are written, no
  session is half-saved, exit code 130. A second Ctrl-C exits at once. A file named `STOP` in
  the data directory (`vanthor stop`, or `touch`) stops every run that shares it.
- **A plugin gets a secret by name.** Its manifest declares the name, you map it to an
  environment variable for one workspace, and the plugin's tools receive the value at call time
  wrapped so that printing it shows `**********`. The value is not stored, logged, sent to the
  model or kept in a session. The plugin's own process has no secret in its environment: the
  value arrives with the one call it was resolved for (see [SECURITY.md](SECURITY.md)).

The reasoning, and the plan for the rest of v0.4 (a secret store, authentication), are in
[ADR-0018](docs/decisions/0018-v04-plan-plugins-permissions-and-audit.md).

### Agents and background tasks

An agent is a stored identity with its own tools and limits. A task is an objective in its
queue. `run-due` runs what is due and exits: it is the command you hand to cron or Task
Scheduler. VANTHOR starts no service and opens no port.

```bash
vanthor agents create reporter --tool calculator --description "adds things up"   # asks first
vanthor agents enqueue reporter "Calculate 25 multiplied by 17"
vanthor agents enqueue reporter "Calculate 6 times 7" --not-before 2026-11-27T06:00:00Z
vanthor agents run-due                     # runs the due tasks, one after the other, and exits
vanthor agents tasks                       # the queue
vanthor agents task TASK_ID                # one task: its state, its answer, its runs
vanthor agents history                     # every attempt, newest first
vanthor agents metrics                     # per agent: runs, completed, duration, tokens, cost
vanthor agents disable reporter            # its tasks stay queued and are not claimed

# recurring work (asks first): an interval, or a daily time in UTC
vanthor agents schedule add hourly reporter "every 1h" "Calculate 6 times 7"
vanthor agents schedule add morning reporter "daily 06:30" "Calculate 25 multiplied by 17"
vanthor agents schedule list               # what is scheduled, and when each fires next
vanthor agents schedule disable hourly     # it queues nothing more
vanthor agents work --poll 30              # run-due in a loop, until Ctrl-C or `vanthor stop`
vanthor agents enqueue reporter "..." --dedupe-key report:2026-11-27   # queued once, however often it is run

# what a run did, afterwards: its stored events (a log to read, not the audit record)
vanthor agents log TASK_ID
vanthor agents log TASK_ID --run 2 --json

# a follow-up task (asks first): when a task of one agent ends, queue a fixed objective for another
vanthor agents create checker --tool calculator
vanthor agents trigger add checked reporter completed checker "Calculate 3 plus 4"
vanthor agents trigger add alarm reporter failed checker "Calculate 1 plus 1"
vanthor agents trigger list                # what follows what, and how often it fired
vanthor agents trigger disable alarm       # it queues nothing more

# delegation (asks first): which agents a run of `lead` may ask, and the tool to ask with
export VANTHOR_ALLOWED_TOOLS=calculator,delegate
vanthor agents create math --tool calculator --description "Does arithmetic"
vanthor agents create lead --tool delegate --tool calculator --delegate-to math
vanthor agents enqueue lead "Ask math to calculate 17 times 25"
vanthor agents run-due                     # lead asks, math answers, lead is run again
vanthor agents tree TASK_ID                # which run asked which agent, and how it ended
vanthor agents enqueue lead "Ask math to calculate 17 times 25 and also ask writer to calculate 2 plus 2"
vanthor agents update lead --wait-at-most 30m   # wait half an hour for an answer, not for ever
vanthor agents cancel TASK_ID --tree       # the task and every queued task below it
vanthor agents update lead --no-delegates  # it can ask nobody any more

# verification (asks first): a second agent reads every answer `lead` gets back
vanthor agents create reviewer --description "Checks answers"
vanthor agents update lead --verify-with reviewer
vanthor agents enqueue lead "Ask math to calculate 17 times 25"
vanthor agents run-due                     # lead asks, math answers, reviewer checks, lead is run again
vanthor agents tree TASK_ID                # the check hangs under lead's task, with its verdict
vanthor agents update lead --no-verify     # nothing is checked any more

# shared context (asks first): answers `lead` gets back are proposed as project knowledge
vanthor agents update lead --propose-knowledge
vanthor agents enqueue lead "Ask math to calculate 17 times 25"
vanthor agents run-due
vanthor knowledge proposals list           # what waits for you (no hash). No run is shown any of it
vanthor knowledge proposals show ID        # the text, marked as written by a model, and its sha256
vanthor knowledge proposals accept ID      # shows it, asks, stores it as a document
vanthor knowledge proposals reject ID      # it is not stored, and not proposed again
vanthor agents update lead --no-propose-knowledge
```

- **Delegated work never has more authority than the agent that asked.** It gets the tools
  and approvals both agents have and the smaller of every limit, and is paid for by the
  agent the tree began with. What you take from an agent afterwards is taken from the work
  still queued on its behalf, and taking an agent off the list fails that work. A run can
  ask three agents, a task four times, a tree holds at most 8 tasks and is 2 deep, and one
  queued task leads to at most 10 more, by delegations and triggers together. An agent
  you list can pass work on to the agents in *its* list: `--delegate-to` prints where a
  list leads. A run that asked ends, and its task is run again from the
  beginning once the answer is there: the answer is shown to it as data from another
  agent, not as instructions. A task waits for everything it asked for, however long,
  unless its agent has `--wait-at-most`: then it is run again when that time is up and is
  told what is not finished (work that is queued and can be started is started first). An agent with a budget of its own can be asked too: its work
  for others counts against both budgets. Tried with the mock provider only (ADR-0021).
- **A verifier gives a second opinion, not a guarantee.** With `--verify-with`, VANTHOR
  itself (no model) queues a check when a delegated task completes. The verifier is shown
  the request and the answer as data, has no tools, and must end with a `VERDICT` line that
  carries a random token VANTHOR chose for that check, and `accepted`, `rejected` or
  `unsure`. Anything VANTHOR can't read as exactly that is recorded as
  `unsure`, never as accepted. It is never the agent that did the work or one the work
  was done for. The task that asked waits for the check and is shown the verdict beside
  the answer. A verdict changes nothing by itself: no retry, no trigger. It is another
  model reading the first one's output, so give the verifier a different model where you
  can (`--model`). If a check can't be made (the verifier is disabled, the tree is full),
  the answer is used without one and the audit log says so.
- **An agent's answer becomes knowledge only when you say so.** With `--propose-knowledge`,
  VANTHOR itself (no model, and there is no tool for it) stores each completed answer that
  agent's tasks get back as a *proposal*: the whole answer, never a part. A proposal is
  shown to no run. `knowledge proposals accept ID` shows you the text and asks, one
  proposal at a time, and without a terminal `--yes` works only together with `--sha256`
  (all 64 characters of the hash `show` printed with the text: `list` prints none). The
  text is printed behind `  | `, so no line of it can pass for a line of VANTHOR's. An
  answer with characters a terminal does not draw is not proposed. Be slow here: an accepted text is in front of every later run
  of every agent of the workspace until you `knowledge remove` it, and it was written by a
  model. At most 50 proposals wait, an answer over 16,000 characters is not proposed, and
  a text is proposed once, whatever you decided.
- **Answers that disagree are marked, not resolved.** When a task asked the same thing of
  two agents (the same request text) and the answers are not the same text, the task is
  shown both next to each other, marked `conflict`, and told that nobody chose.
  `agents tree` shows the mark too. It is a comparison of characters: "4" and "The result
  is 4." are marked, as are "Yes" and "yes", and two differently worded requests are never
  compared. No mark does
  not mean the answers agree.

- **Nobody is asked anything in a background run.** A tool that needs approval is declined,
  unless you approved it for that agent beforehand (`agents create ... --approve TOOL`, which
  approves every call of it). The workspace policy still decides every call, the audit log is
  always on, the workspace budget admits each run, and `vanthor stop` holds everything.
- **An agent gets only the tools you name**, and each of its runs has the limits stored with it
  (model calls, tool calls, seconds, optionally tokens and cost).
- **A task is not run twice by accident and not lost.** A worker claims a task under a lease and
  keeps extending it. If the worker dies, the next `run-due` takes the task back. By default a
  task has one attempt, so it is then shown as `failed (lease_expired)` and waits for
  `vanthor agents retry TASK_ID`: nobody knows how far the dead run got. `--max-attempts N` on
  an agent or a task says that running it again is safe.
- **A tool call that ended without an answer is not repeated by itself** (ADR-0031). When a
  tool that changes something times out, fails unexpectedly or is cut off, nobody knows what it
  changed. The same tool is then not run again in that run without a yes typed at a terminal
  (an approval given beforehand does not count, and a worker has nobody to ask). A task whose
  run failed after such a call is `failed (effect_unknown)` even with attempts left.
  `vanthor agents task TASK_ID` shows the call. After you have looked at what it may have
  changed, `vanthor agents retry TASK_ID --effects-reviewed` asks you at a terminal and puts
  the task back. VANTHOR can't find out for you whether the change happened.
- **A run that never reached a model call is handed back**, not counted, when what stopped it
  passes by itself (the workspace budget, the stop file, Ctrl-C): when the day's budget is used
  up, the remaining tasks wait instead of failing. Each hand-back doubles the wait, and after
  8 of them the task is `failed (handed_back_too_often)` until you retry it.

- **A schedule is data, not a process.** Nothing wakes up at 06:30. The next `run-due` (or
  the next look of `agents work`) queues the task the schedule owes and runs it. Each firing
  becomes exactly one task, also when several workers start together. If the machine was off
  for three days, a daily schedule runs **once**, not three times. A schedule queues nothing
  while its last task is still waiting or running, for a disabled agent, or under the stop
  file.
- **Schedule times are UTC.** `every 15m` fires at :00, :15, :30 and :45, and `daily 06:30`
  is 06:30 UTC, not your wall clock. There is no cron syntax and no local time yet
  ([ADR-0020](docs/decisions/0020-v05-plan-persistent-autonomous-agents.md), section 10.1,
  says why).
- **`agents work` is a foreground loop, not a service.** It ends on Ctrl-C and when the stop
  file appears, and nothing starts it again. For work that should survive a reboot, cron
  starting `run-due` is still the way.
- **Every background run leaves a log.** `agents log TASK_ID` shows its events in the
  console's words: model calls, tool calls with their arguments and results, the end. Before
  anything is stored, every secret the workspace maps and the harness's own keys are replaced
  by `[secret removed]`, and only then are long values cut. The same goes for the stored
  answer. It is a convenience, not evidence: it has no hash chain, it will be prunable, and
  it stores what your tools returned. `vanthor audit list` is still the record of what was
  allowed.
- **A trigger is a rule, not a message.** `ON` is `completed`, `failed` or `any`. The
  follow-up gets the fixed objective you typed and **nothing of the task that ended**: a
  model's answer can't choose the next agent or write its request. It runs under the target
  agent's own tools and limits. One task you queue leads to at most 10 more: a chain is at
  most 3 follow-ups deep, and a loop (A sets off B, B sets off A) ends there, with an error
  and exit code 1 so that you hear of it. An agent can't trigger itself.
- **Retries wait longer each time** (5, 10, 20 minutes by default), and
  `agents create --one-at-a-time` keeps two tasks of one agent from running at once.

A crontab line for it could be `*/10 * * * * vanthor agents run-due --quiet`. Nothing has been
tried yet with a real model or a real scheduler. The reasoning and the plan for the rest of v0.5
(per-agent budgets and memory, retention) are in
[ADR-0020](docs/decisions/0020-v05-plan-persistent-autonomous-agents.md).

### Engineering assignments (v0.7 "Forge", slices 1 to 5)

The first pieces of v0.7: you register a checkout, store a requirement, and approve it,
and you can look at what was written for an assignment and export it as a patch.
**By default nothing is written for one.** An approval is stored with the commit it is
for, and nothing acts on it: no task is queued and no agent runs, and `forge show` says
"nothing was written". The review is slice 4 and the pull request slice 5 (both below);
reading the tests' result from CI comes in slice 6
([ADR-0022](docs/decisions/0022-v07-plan-forge.md)).

Slice 3 built the step behind the approval, a planner that writes a plan, a second gate
where you approve that plan, and a coder that then writes files in the checkout. **It is
switched off unless you set `VANTHOR_FORGE_RUNS=1`**, because whether a model gets file
tools at all is a decision the project's founder has not made yet (ADR-0022, decision 7).
A second one was decided on 2026-12-01 (decision 5: may repository text be sent to a
model provider? "Yes, sandbox repo only"), so even switched on it runs **only with the
mock provider or with Ollama on this machine, unless the repository is the one you marked
as the sandbox** (`vanthor forge repo sandbox NAME`). It has only ever run with the scripted mock provider: it shows that the gates
hold, not that a model can code. See "With Forge's runs switched on" below.

```bash
# once: a checkout only VANTHOR works in. Never the directory you work in yourself
git worktree add ../forge-checkout main

vanthor agents create planner --yes
vanthor agents create coder --yes
vanthor agents create reviewer --yes

# register it (shows what it stores and asks). Only what matches --writable may ever be written
vanthor forge repo add sandbox --path ../forge-checkout \
        --writable 'src/**' --writable 'tests/**' \
        --planner planner --coder coder --reviewer reviewer
vanthor forge repo list
vanthor forge repo show sandbox            # its paths, the built-in protected list, the commit it is at

# a requirement, from a file you name: a draft that authorizes nothing
vanthor forge assign create sandbox --title "Add add()" --requirement-file req.md
vanthor forge assign list                  # no hash and no text
vanthor forge assign show ID               # the text, as data, and its sha256
vanthor forge assign approve ID            # shows everything, asks, stores the approval
vanthor forge assign cancel ID             # any state. Final
vanthor forge repo remove sandbox          # no draft on it can be approved

# what was written for an assignment (nothing, unless Forge's runs are switched on: below)
vanthor forge changes ID                   # each write: which file, when, how many bytes
vanthor forge show ID                      # the files, the diff as data, and the patch hash
vanthor forge export ID --to ../add.patch --sha256 HASH   # that diff, for `git apply`
```

With Forge's runs switched on (`VANTHOR_FORGE_RUNS=1`, off by default):

```bash
export VANTHOR_FORGE_RUNS=1
export VANTHOR_ALLOWED_TOOLS=repo_list,repo_read,repo_search,repo_write
# naming them there allows none of them: each needs a rule you store yourself
vanthor policy allow repo_list
vanthor policy allow repo_read
vanthor policy allow repo_search
vanthor policy allow repo_write
# instead of the plain agents above: the agents need the tools, and the coder an
# approval for the one that writes, because the worker asks nobody
vanthor agents create planner --tool repo_list --tool repo_read --tool repo_search --yes
vanthor agents create coder --tool repo_list --tool repo_read --tool repo_search \
        --tool repo_write --approve repo_write --yes

vanthor forge assign approve ID            # now also queues one task for the planner
vanthor agents run-due                     # the planner reads the checkout and answers with a plan
vanthor forge plan show ID                 # the plan, as a model's text, and its sha256
vanthor forge plan approve ID              # gate 2: from here files of the checkout may change
vanthor agents run-due                     # the coder reads and writes, inside the writable patterns
vanthor forge show ID                      # what it wrote, as a diff
```

- **The model must be on this machine**: `VANTHOR_PROVIDER=mock`, or `ollama` at a
  loopback address. With any other provider both approvals refuse, and so does the
  worker. No setting switches this off.
- **Except for the sandbox.** `vanthor forge repo sandbox NAME` marks one repository of
  the workspace as the sandbox (it says what that means and asks first, at a terminal:
  `--yes` is refused). An assignment
  approved on it afterwards may run with a hosted provider, and every file its agents
  read there is then sent to that provider. Mark only a throwaway repository with nothing
  of value in it. `vanthor forge repo sandbox NAME --clear` takes the mark away. That
  is an emergency stop: every assignment that was approved as the sandbox's is stopped,
  a run that is going on gets nothing more read or written, and what was already sent
  can't be taken back (ADR-0022, decision 5 and section 19).
- **Pushing to GitHub is a command you type** (slice 5, ADR-0022, section 20). Link the
  sandbox to its GitHub repository once, then push an assignment that is `ready`:

  ```bash
  vanthor forge repo github sandbox --repo YOU/vanthor-forge-sandbox --token-env VANTHOR_SANDBOX_TOKEN
  vanthor forge push ID        # shows the branch, the texts and the diff, then asks
  vanthor forge show ID        # afterwards: the commit and the pull request's address
  ```

  `forge push` makes one commit on a new branch `vanthor/ID`, whose parent is the commit
  you approved, and opens one **draft** pull request against the branch the checkout was
  on. It can't merge, force, delete or touch any other branch: its code has a short
  pinned list of calls, and none of them does. Nothing is sent before your yes, which you type at a terminal: `--yes` is refused
  (`--sha256`, the patch hash `forge show` prints, pins what you looked at), and the worker and the agents never see the token.
  **Only the repository you marked as the sandbox is pushed from**, and the GitHub
  repository must be private.
  **The token** is a fine-grained GitHub token for that one repository (Contents and
  Pull requests: read and write; Actions and Metadata: read). You give VANTHOR the *name*
  of an environment variable, and it reads the value only when you push: from the
  environment, or else from a line `VANTHOR_SANDBOX_TOKEN=github_pat_...` in the `.env`
  of the directory you run the command in (that one line is all VANTHOR ever reads of a
  `.env`). It is stored and printed nowhere. If a push stops half-way, run the same
  command again: it uses what is already on GitHub and moves nothing.
  Clone the sandbox with `git clone -c core.autocrlf=false ...` on Windows, or every push
  is refused because the files' line endings differ from GitHub's. The step-by-step for
  a Windows laptop is in ADR-0022, section 20.11, and the limits (no proxy, draft pull
  requests on a private repository may need a paid plan, nothing tried against the real
  GitHub yet) in 20.10.
- **Tests run on GitHub, and VANTHOR reads the result** (slice 6, ADR-0022, section 21).
  The sandbox repository needs a workflow that runs on `pull_request`, with no secret
  in it. After a push:

  ```bash
  vanthor forge sync ID          # reads the CI result of the pushed commit, changes nothing
  vanthor forge sync ID --logs   # also the end of the failed jobs' logs
  vanthor forge fix ID           # after a failure: shows it, asks, queues the coder
  vanthor agents run-due         # the coder, then the reviewer
  vanthor forge push ID          # one more commit on the same branch and pull request
  ```

  `forge sync` only reads (the token's "Actions: read" is enough), asks no question,
  and never starts or re-runs anything. `--logs` fetches the log from GitHub's log
  storage, which is another host: the token is not sent there. **What CI reports is
  text from outside your machine**, written by a workflow and by code a model wrote.
  VANTHOR strips it to plain characters, removes this machine's secrets and what looks
  like a credential, only then cuts it to at most 8,000 characters, and prints it only
  as data. A fix round's commit goes only into a pull request that is still open and
  still a draft: if you mark it "ready for review" or switch auto-merge on, `forge
  push` refuses (`pull_not_draft`) until it is a draft again. A fix round gives the coder no
  new tool and no new path. "PASSED" means the tests passed: the same model wrote
  them, so read the pull request before you merge it. The step-by-step is in ADR-0022,
  section 21.11, and the limits in 21.10.
- **The first `policy allow` stores this workspace's policy.** From then on only what
  that policy names is allowed here, so check `vanthor policy show` if you use other
  tools.
- **Two approvals before a file changes**: the requirement, then the plan. The plan is
  printed as untrusted text and approved with its hash, like the requirement.
- **The checkout must still be at the approved commit** when you approve the plan and
  each time the planner or the coder starts. If it moved, nothing runs, nothing is
  written, and the assignment has failed (`checkout_moved`). This reads the commit only: it does not notice a file you edited
  without committing, which is one more reason the checkout must be VANTHOR's alone.
- **A planner's or coder's run has the file tools and no other tool**, and a task you
  queue for those agents yourself has no file tool at all.
- **After the plan is approved nobody is asked again.** `vanthor stop` and
  `vanthor forge assign cancel ID` are how you stop it. A failed assignment stays failed:
  cancel it, look at `git status` in the checkout, and create a new one. A coder that
  wrote nothing has failed too (`no_changes`): look at `vanthor audit list` for what was
  denied.
- **If you switch the runs off again**, the agents keep the tools and the policy keeps
  its rules, and neither does anything: `vanthor policy show` marks them.
- **The coder's work is reviewed, and the verdict decides nothing.** When the coder is
  done, the next `vanthor agents run-due` runs the assignment's reviewer: with no tool,
  shown the requirement and a diff VANTHOR made itself (at most 24,000 characters as it
  is sent, each file whole or not at all, and no file in whose diff a line of one of your
  stored secrets would still stand). `vanthor forge show ID` prints `accepted`, `rejected` or
  `unsure`; `not fully shown` when the reviewer did not see every file of the change set
  as it is now; or `none` and why, when there was no review. A rejected change set is as
  ready as an accepted one: it is one model's opinion of another model's work, for you to
  read beside the diff.
- **`--cost-limit` is enforced**: every run of the planner, the coder and the reviewer
  is counted against it, and an assignment whose runs have *spent* it fails
  (`cost_limit`), in whatever stage. What a run that has not ended holds as its
  reservation is not spent: the next run waits for it, and `forge assign show` prints
  the two amounts apart. It needs a price in `VANTHOR_PRICE_TABLE` for every model that may
  answer (0 is a price). A model call that could cost more than what is left of it is not
  made: the assignment then fails with some of the limit left, so set it with room for one
  call's upper bound (the request's size and the whole output limit, at the model's price). Without
  `--cost-limit` only the agents' and the workspace's budgets apply.

- **Only you approve.** No tool and no model can create, approve, cancel or change an
  assignment. **Each gate needs you at a terminal**: `forge assign approve`, `forge plan
  approve`, `forge push`, `forge fix` and marking the sandbox ask their question only on a
  real terminal and refuse `--yes`, so a script or a coding agent with a shell can't pass
  one with a flag (ADR-0026, decision 13). What that can't stop is a program that fakes a
  terminal: the audit log's `confirmation=interactive` then says a terminal answered,
  not that you did.
- **What you approve is what you were shown.** The store compares the text's hash, the
  registration and each agent again under its write lock, and the commit is read once
  more after your answer. If anything changed, nothing is approved and the audit log says why
  (`forge.refused`).
- **What you export is what you were shown.** `forge show` prints the diff with the
  SHA-256 of the patch, and `forge export --sha256` writes that patch or nothing. The
  diff is built by VANTHOR from the files, never written by a model, and it is printed
  as data: a file's text can't pass for a line of the command. `export` writes only a
  new file, never inside the checkout, and applies nothing: you run `git apply`
  yourself, after reading it. If a file changed outside VANTHOR since it was written,
  `show` names it and nothing is exported.
- **A requirement is written once.** To change it, cancel the assignment and create
  another. It is at most 8,000 characters and may hold only what a terminal draws: a file
  with control or invisible characters is refused, not tidied. A title is at most 60
  characters.
- **Read it on a terminal at least 80 columns wide.** `show` and `approve` break long
  lines themselves: a row that starts with `  | ` begins a line of your text, and one
  that starts with `  : ` continues it. Nothing of the text is ever at the left margin.
  The first line says how many lines there are.
- **Never writable, whatever you list:** `.github/**`, `pyproject.toml`, `uv.lock`,
  `conftest.py`, `tests/conftest.py`, `AGENTS.md`, `CLAUDE.md`, `SECURITY.md`,
  `tests/security/**`, `.claude/**`, `.gitmodules` and `.gitattributes`, in any case. A
  pattern can't name `.git` at any depth, and a `*` in a `--writable` pattern never
  matches a name that starts with a dot: `--writable 'src/**'` does not cover
  `src/.env`. Name a hidden file in full if you mean it.
- **One directory is one repository.** A checkout inside another registered one is
  refused.
- **VANTHOR never runs git.** It reads which commit the checkout is at from the plain
  files under `.git`, and writes nothing there.
- **Never writable, whatever you list:** `.github/**`, `pyproject.toml`, `uv.lock`,
  `conftest.py`, `AGENTS.md`, `CLAUDE.md`, `SECURITY.md`, `tests/security/**`. You can
  add to the list with `--protected` and can't take from it.
- One assignment per checkout at a time. A pattern is relative, with plain characters and
  `*`: `../x`, an absolute path, anything under `.git` and "everything" (`**`) are refused.

**Claude Code as the coder was removed.** For a few days an agent with
`--provider claude_code` could run your Claude Code CLI as Forge's coder.
Nothing confined that process, so it was switched off and the code that started
it was deleted. An agent stored then is still shown, and every task of it is
refused. `agents create` and `agents update` no longer take the word. Use a model
provider for the coder. See
[ADR-0030](docs/decisions/0030-process-isolation.md).

### More than one person: members, roles, the audit export and the report

**A role in VANTHOR is a recorded rule for honest use, like a budget. It is not a security
boundary**: VANTHOR has no authentication, and whoever can write the database file is
held by none of it. A workspace with no members list behaves exactly as before.

```bash
vanthor members add colt --role owner        # the first member must be an owner (asks)
vanthor members add rita --role requester    # owner | operator | requester | auditor
vanthor members list
vanthor members four-eyes on                 # who asked does not approve (off by default)

vanthor audit export --to audit.jsonl        # JSON Lines with chain hashes, and a manifest
vanthor audit verify audit.jsonl             # checks the file with no database, anywhere
vanthor audit retention --days 365           # stated and reported. Nothing is ever deleted

vanthor report TASK --to report.md           # built by the harness from stored rows
vanthor report --assignment ID --to report.md
```

An owner changes things, an operator answers what waits and runs the worker, a requester
queues work and reports on their own, an auditor reads, exports and verifies. Every audit
record a person causes carries the role they acted in. No model writes a report, and a
model's answer is in one only with `--with-answers`, as marked data. The whole of it is in
[docs/development/tenants.md](docs/development/tenants.md), and the reasons in
[ADR-0024](docs/decisions/0024-v08-plan-enterprise-and-mission-control.md), section 9.5.

### Quality checks (the same ones CI runs)

```bash
uv run ruff format --check .
uv run ruff check .
uv run mypy
uv run mypy --platform win32
uv run pytest --cov
```

## Architecture in one paragraph

A **modular monolith** in `src/vanthor/`. The **runtime** (`runtime/`) drives an explicit state
machine and a bounded loop. It can load an earlier conversation from the **session store** (`memory/`) and save its own turn there, look up stored **project knowledge** for the objective (`memory/`), asks the **context builder** (`context/`) what the model should see,
calls a **provider** (the mock, Ollama, Anthropic, or a router that picks between them) through a provider-independent interface
(`gateway/`), optionally as a stream, validates any requested tool call against the **tool registry** (`tools/`), asks the
**permission policy** (`security/`) of the workspace whether it may run (default deny), asks a person when the policy says so, writes the decision to the **audit log** (`memory/`), executes it with a timeout,
and feeds the result back. Tools come from the built-ins and from the **plugins** (`plugins/`) a person enabled in that workspace. Every
step is a structured **event** (`observability/`). Details: [ARCHITECTURE.md](ARCHITECTURE.md)
and the decision records in [docs/decisions/](docs/decisions/).

## Repository guide

| Path | Purpose |
|---|---|
| [FOUNDATION.md](FOUNDATION.md) | The founding directive and strategic charter |
| [AGENTS.md](AGENTS.md) | **Start here** if you're an AI coding agent (Claude Code, Codex, Cursor) |
| [ARCHITECTURE.md](ARCHITECTURE.md) | System design, module boundaries and the execution flow |
| [ROADMAP.md](ROADMAP.md) | Milestones v0.1 → v1.0 |
| [SECURITY.md](SECURITY.md) | Security model and how to report issues |
| [CONTRIBUTING.md](CONTRIBUTING.md) | Branching, commits, reviews and the definition of done |
| [docs/decisions/](docs/decisions/) | Architectural decision records (ADRs) |
| [docs/devlogs/](docs/devlogs/) | Per-session development logs |
| [docs/project-management/](docs/project-management/) | Mission Control setup and the sprint backlog |

## License

**No license has been selected.** This is a private project and all rights are reserved by the
author. A license will only be chosen after an explicit discussion of intellectual-property
ownership (FOUNDATION.md §21).
