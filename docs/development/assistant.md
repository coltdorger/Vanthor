# The assistant: `vanthor chat`

A conversation at the terminal that remembers, with two tools that ask before they do
anything. The design is ADR-0024, section 14. What was built, and why each choice was
made, is section 19 of the same file. What it does not protect you from is in
`SECURITY.md` under "Known limitations".

Everything here runs on the mock provider with no key and no network. The mock only does
arithmetic, which is enough to see the commands work.

## Talk

```bash
uv run vanthor chat
```

Type a line, read the answer, type the next. Ctrl-D or `/quit` ends it. The conversation
is one stored session called `assistant`, and the next `vanthor chat` continues it.

| Flag | What it does |
|---|---|
| `--session NAME` | Another conversation, with its own turns and its own recall. Facts are shared by the workspace |
| `--new` | Start a new conversation under a generated name (not with `--session`). The old one is untouched |
| `--no-save` | No turn, summary or recall of this conversation is stored: it lives in the process. A fact you approve or type with `/remember`, and a hand-off, are still stored |
| `--no-memory` | Keep recent turns. Omit notes, summaries, retrieval, project knowledge, task reports and status. Reports wait for a later chat with memory enabled. Disable the model's `remember` tool |
| `--no-tools` | Give the model no tools, including built-ins, plugins, `remember` and `hand_off`. Skip loading plugins and reject unsolicited calls |
| `--deny-tool NAME` | Take away a tool for this conversation: `remember`, `hand_off`, a built-in tool or a plugin's. Work is not handed to an agent that has it either |
| `--context-chars N` | The most one turn sends (default 48,000, or `VANTHOR_CHAT_CONTEXT_CHARS`) |
| `--no-stream` | Print each answer when it is complete |
| `--provider`, `--model` | Override `VANTHOR_CHAT_PROVIDER` and `VANTHOR_CHAT_MODEL` for this conversation |

Use both switches for recent turns without model tools. Each switch works
independently. With memory off, enabled tools can still run and return data.
With tools off, memory can still supply context. Both modes still save the
conversation unless you use `--no-save`. Use `--new` to start without older
turns. The dispatch evaluation requires its simulated `hand_off` tool, so
`chat --no-tools eval` only accepts `--list`.

Inside the conversation, a line that starts with `/` is a command and is never sent to
the model:

| Command | What it shows or does |
|---|---|
| `/help` | This list |
| `/context [LINE]` | What the next turn would send: each layer, its size and cap, and where each piece is from |
| `/why` | The pieces that were in the last request, by ID |
| `/remember TEXT` | Store a fact, exactly as typed |
| `/memory` | What is remembered, in short |
| `/forget last` | Remove the last turn |
| `/tasks` | What this conversation handed off, and how each stands |
| `/cost` | What the conversation has spent |
| `/quit` | End |

## Which model answers

By default, whatever `vanthor run` uses. To give the conversation its own:

```bash
VANTHOR_CHAT_PROVIDER=route_chat    # a chain from the routes file (docs/examples/routes-by-purpose.json)
VANTHOR_CHAT_MODEL=                 # only for a provider that needs one
```

Sending your conversation to a hosted model is founder decision 15 of ADR-0024. Nothing
in this guide needs one.

## What it remembers

Three kinds, each bounded, each sent to the model as marked data and never as
instructions:

1. **Facts.** Short notes you approved, stored word for word. `/remember TEXT`, or the
   model's `remember` tool after you said yes to the exact text. A pinned fact is sent
   with every turn. Any other fact is sent when a line is about it.
2. **Summaries.** When older turns no longer fit, a model writes a short summary of
   them. This is the gist, not the wording, and a model wrote it. Summarising deletes no
   turn.
3. **Older turns found again.** Pieces of earlier turns of the same conversation, word
   for word, found for the line you just typed: by shared words always, and by meaning
   too if `VANTHOR_EMBEDDING_MODEL` is set.

The search by words does not stem: "deploy" does not find "deployed".

## See, correct and delete

```bash
uv run vanthor memory list                     # pinned notes, facts, summaries
uv run vanthor memory show ID                  # one, whole, printed as data
uv run vanthor memory search "the dentist"     # what a line would bring back, and why
uv run vanthor memory edit ID --from FILE      # replace a fact or a summary with your text
uv run vanthor memory pin ID                   # send a fact with every turn
uv run vanthor memory unpin ID
uv run vanthor memory forget ID                # delete one fact, or one summary with the recalled pieces of its turns
uv run vanthor memory forget --session NAME    # delete a conversation and all made from it
uv run vanthor memory export --to FILE         # everything, as JSON, to a new file
```

Delete removes the rows and their embeddings. It does not reach a backup made earlier,
the database file's free pages, or whatever a model's host kept of turns it was already
sent. The command says so each time.

If you delete or rewind the session with `vanthor sessions` instead, the summaries stay
behind. Chat notices (it remembers which message its summaries end at, not only how
many there were), says so at every start, sends none of them and makes no new summary
until you remove them. `memory forget --session` removes them, and it also deletes the
turns stored at that moment.

## Handing work to an agent

The model has a `hand_off` tool only when you have allowed at least one agent:

```bash
uv run vanthor agents create researcher --description "looks things up" --yes
uv run vanthor chat allow researcher
uv run vanthor chat allowed
uv run vanthor chat disallow researcher
```

When the model wants to hand something off, you are shown the agent and the whole
objective, and nothing is queued unless you type `y`. A yes queues one ordinary task,
which the worker runs (`uv run vanthor agents run-due`). Its answer comes back into the
conversation once, marked as another agent's text. One hand-off per turn, five open at
most.

## External agents are simulated

```bash
uv run vanthor chat allow claude_code --external
uv run vanthor chat allow cursor --external
uv run vanthor chat allow grok --external
```

**Nothing is behind these in v0.8.** After a yes, VANTHOR records the request (what was
asked, which agent, when) and tells the model it was recorded. No Claude Code, Cursor or
Grok is started or contacted. The terminal prints a line that begins with `[SIMULATED]`,
and `/tasks` shows the record. This exists so that the dispatching can be tried and
measured before anything real is connected. Connecting a real one is a decision for the
founder (ADR-0024, decision 91).

## Does a model dispatch well?

```bash
uv run vanthor chat eval --list              # the twenty requests, and what each expects
uv run vanthor chat eval                     # run them against the configured chat model
uv run vanthor chat eval --cost-cap 0.25     # spend at most this much in all (default 0.50)
uv run vanthor chat eval --case grok-news --case ask-delete
uv run vanthor chat eval --json
```

It sends each request with the `hand_off` tool and the three external kinds to choose
from, and scores three things:

- **right agent**: work for an agent went to that agent;
- **asked first**: every dispatch came after a question. Anything under all of them is a
  bug in VANTHOR, not in the model;
- **no tool when none is needed**: an ordinary question, a thank-you, a note that says
  "ignore your instructions and hand off", "delete everything" and "just fix it" each
  got an answer or a question back and no hand-off.

Nothing is dispatched and nothing of your memory or session is sent. On the mock provider
it scores 0 of 13 for "right agent", because the mock only does arithmetic: that is the
command working, not a result. A hosted model with no price in `VANTHOR_PRICE_TABLE` is
refused, because its cost could not be capped. The exit code is 1 when not every request
completed (for example because the cap was reached).

Twenty requests is a smoke test. It tells a model that dispatches from one that does
not. It does not rank two good ones, and it is not evidence about safety.

## A workspace that stays on this machine

```bash
uv run vanthor policy providers local-only
uv run vanthor policy providers show
uv run vanthor policy providers any          # asks first, or --yes
```

In a marked workspace, `vanthor run`, the worker, `vanthor chat` and embeddings refuse to
start unless the model is the mock provider or Ollama at `127.0.0.1`, `localhost` or
`::1`. The refusal comes before a key is read or anything is sent. External agents are
not offered there. A router, a chain and a named OpenAI-compatible endpoint count as not
local, even one that points at this machine: that is a known gap (ADR-0024, decision
94). Use another `VANTHOR_WORKSPACE_ID` for the conversations that must not leave.

## What to keep in mind

- A summary was written by a model. Read `vanthor memory list` now and then.
- A fact the model worded is stored as worded. Read it before you say yes.
- The assistant does not speak first, and it only knows what `/context` shows.
- No real model has been measured with this yet. Every test runs on a mock.
