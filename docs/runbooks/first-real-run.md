# Runbook: the first real run (ADR-0024, slice 2, part A)

The first time VANTHOR calls a hosted model with real money: OpenRouter, the model
`amazon/ergo-1.0`, under three caps (USD 1 per run, 5 per day, 10 per month). It is part A
of the trial in [ADR-0024](../decisions/0024-v08-plan-enterprise-and-mission-control.md),
section 5: does "compatible" hold for this host, whole and streamed. Nothing here touches
Forge, agents or the worker.

For Windows PowerShell, in `$HOME\ClaudeProjects\vanthor`. Every `vanthor`
command below is checked against the real command line by a test
(`tests/unit/test_runbook_first_real_run.py`), so a command that stops existing fails CI.

**What has and has not been checked.** The commands and the files were run end to end
against a fake server on one machine. **No real host was called**: what OpenRouter
actually sends is what this run finds out. The sample output below is from that fake
server, so its token counts and costs are made up.

## Three rules before anything else

1. **The key goes in one place: the `.env` file of this folder.** Not into a chat, an
   issue, a commit, the endpoints file, a screenshot or this runbook. If it ever lands
   anywhere else, revoke it at OpenRouter and make a new one.
2. **Put a limit on the key at OpenRouter too**, where its key page offers one (USD 10).
   VANTHOR's budget stops runs from an estimate. The provider's limit is the one that
   holds if VANTHOR is wrong. The account has more credit than this trial may spend.
3. **No personal data and no employer data in any objective.** The text is read by
   OpenRouter and by the host it picks.

`uv run vanthor stop` ends everything at once (step 9).

## 1. Get the code

Slice 1 must be merged into the milestone branch first (PR #108). Then:

```powershell
cd $HOME\ClaudeProjects\vanthor
git status
git fetch origin
git checkout milestone/v0.8
git pull --ff-only origin milestone/v0.8
uv sync
uv run vanthor --version
```

`git status` should say the working tree is clean before the checkout. If it does not,
stop and look: do not discard anything.

## 2. Put the key in `.env`

```powershell
notepad .env
```

One line, with nothing else on it (no spaces, no quotes needed, no `export`):

```text
VANTHOR_OPENROUTER_API_KEY=PASTE-THE-KEY-HERE
```

Save and close. Then check that git will never see the file:

```powershell
git check-ignore .env
```

It must print `.env`. If it prints nothing, stop: do not go on until it does.

- **Use Notepad, not `echo ... > .env`.** PowerShell 5.1 writes such a file as UTF-16,
  which VANTHOR refuses to read ("is not UTF-8 text").
- VANTHOR reads **this one line** of `.env` by hand, only for `vanthor run`. It reads no
  other line of the file, so every setting below is set in the PowerShell window.

## 3. Settings for this PowerShell window

These last until the window is closed. Set them again in a new window.

```powershell
$env:VANTHOR_WORKSPACE_ID = "trial"
$env:VANTHOR_ENDPOINTS_FILE = "docs\examples\endpoints.json"
$env:VANTHOR_PRICE_TABLE = "docs\examples\price-table-openrouter.json"
$env:VANTHOR_ROUTES_FILE = "docs\examples\routes-openrouter.json"
```

What each is:

- **`trial`** is a workspace of its own: its budget, its usage and its audit records are
  apart from everything else.
- **The endpoints file** names the endpoint `openrouter`
  (`https://openrouter.ai/api/v1`) and the *variable* that holds its key. It also gives
  that endpoint 8,192 output tokens and a 300-second deadline: a model that reasons
  before it answers spends output tokens on the reasoning, and the defaults (1,024
  tokens, 60 seconds) cut it off (ADR-0024, decision 48).
- **The price table** prices `amazon/ergo-1.0` for the provider `compat_openrouter` at
  USD 1.00 per million input tokens and 3.00 per million output tokens. **These are the
  figures read from the model's OpenRouter page on 2026-12-09. Open the page and compare
  before the first run**: if they differ, copy the file, correct the copy and point
  `VANTHOR_PRICE_TABLE` at it. VANTHOR ships no prices and never looks one up.
- **The routes file** has one chain, `work`, with one route, `ergo`. Only step 7 uses it.

Check the model's exact ID on its page as well. If it is not `amazon/ergo-1.0`, the price
table, the routes file and the commands below all need the real one, spelled the same.

## 4. The three caps

```powershell
uv run vanthor budget set run 1
uv run vanthor budget set day 5
uv run vanthor budget set month 10
uv run vanthor budget show
```

Each `set` asks before it stores anything. Answer yes. `budget show` should then say:

```text
Budgets for user=local, workspace=trial (days and months are UTC):
  run    1 USD at most per run
  day    5 USD for 2026-12-09: 0 spent, 0 reserved, 5 left, resets 2026-12-10 00:00 UTC
  month  10 USD for 2026-12: 0 spent, 0 reserved, 10 left, resets 2027-01-01 00:00 UTC
```

**"10 in total" is the month budget.** VANTHOR has a budget per run, per UTC day and per
UTC month, and no lifetime one. If the trial crosses the end of a month, the month's
count starts again: the limit on the key at OpenRouter (rule 2) is what makes it a total.

How the caps work, so the output below makes sense: before a run starts, VANTHOR
*reserves* up to the run cap out of what the day and the month have left. The run may
spend no more than that. When it ends, what it really cost is counted and the rest is
given back.

## 5. A free rehearsal with the mock

Nothing leaves the machine and nothing is spent. It shows that the budget, the price
table and the workspace are set up.

```powershell
uv run vanthor run "Calculate 25 multiplied by 17"
```

Expect `VANTHOR: The result is 425.` and a line `[BUDGET] Recorded: 0 USD counted`.

## 6. The two real runs

**First whole, then streamed.** Each is one small objective that needs one tool call.

```powershell
uv run vanthor run "Calculate 25 multiplied by 17" --provider compat_openrouter --model amazon/ergo-1.0 --timeout 600
```

```powershell
uv run vanthor run "Calculate 25 multiplied by 17" --provider compat_openrouter --model amazon/ergo-1.0 --timeout 600 --stream
```

`--timeout 600` is the bound on the whole run (the default is 60 seconds, too short for
two calls of a model that reasons). Each model call still has the endpoint's own
300-second deadline.

What a good run looks like (from the fake server, so the numbers are not Ergo's):

```text
[BUDGET] Reserved 1 USD of the workspace's budget: this run may spend no more
[MODEL] Invoking compat_openrouter provider (iteration 1)
[MODEL] compat_openrouter/amazon/ergo-1.0 responded: tool_use (21 in / 7 out tokens)
[AGENT] Tool requested: calculator {"operation": "multiply", "a": 25, "b": 17}
[POLICY] Tool execution authorized
[TOOL] Execution completed. Result: {"operation":"multiply","a":25,"b":17,"result":425}
[MODEL] Invoking compat_openrouter provider (iteration 2)
[MODEL] compat_openrouter/amazon/ergo-1.0 responded: end_turn (21 in / 7 out tokens)
[USAGE] 2 model call(s), 42 in / 14 out tokens, cost 0.000084 USD
[BUDGET] Recorded: 0.000084 USD counted

VANTHOR: The result is 425.
```

With `--stream` there is also a `[STREAM]` line with the answer's text as it arrives.
While the model reasons nothing is shown: its reasoning is not displayed.

**Write down for each run** (ADR-0024, section 5): did it complete, did the model call
the calculator, the tokens in and out, the cost, and roughly how many seconds it took.
For the streamed one also: did a `[STREAM]` line appear, and is the cost known. Section 5
asks for each scenario three times, because one run shows what can happen and not what
usually does: so each of the two commands three times, six runs. At Ergo's prices a run
of this size costs well under a cent.

### If a run does not complete

Nothing below is retried by hand until it is understood. Write down the line that starts
with `VANTHOR: execution` and stop.

| What it says | What it means | What to do |
|---|---|---|
| `HTTP 401` or `HTTP 403` | The key is wrong or not found, or (403) the host refused the request, for example its moderation | Check the line in `.env`. Nothing was spent |
| `HTTP 400`, `404` or `422` | The host refused the request as written. A wrong model ID, or the model does not accept tools or the conversation in this shape. **If it happens on the second model call and the text mentions reasoning**, the model wants its reasoning passed back with the tool result, which VANTHOR does not do (decision 51): that is a finding, not a mistake of yours | Write it down. Do not retry |
| `cost_unknown` | The host sent no token counts, or a call failed after it was sent and may have been billed. With a budget VANTHOR does not guess and does not retry (decision 47) | Step 8 shows what was counted. For a streamed run that keeps doing this, the finding is that this host's stream reports no usage |
| `output_truncated`, or "cut the answer at the output token limit" | 8,192 output tokens were not enough. No tool of a cut-off answer is run (decision 46) | Write it down. Raising `max_output_tokens` is a change to a copy of the endpoints file |
| "did not finish responding within 300s", or "timed out" | The 300-second deadline. With a budget this ends as `cost_unknown`, as above | Write down how long it took |
| "stream" and `InvalidModelResponse` words such as "not an event", "no index", "never named" | This host's stream has a shape VANTHOR refuses. No tool ran | The finding is that the endpoint needs `"stream": false`. The whole run of step 6 still works |
| `budget_exhausted` at the start, with no model call | A cap is used up, or it has less left than one model call can cost at most. The message then says both amounts. That amount is an upper bound (the request's size and all 8,192 output tokens, at the model's price: about 0.05 here), not what a call usually costs | `uv run vanthor budget show` |

### The wrong-key check

Part A also asks what a wrong key looks like, and whether the key shows up anywhere. A
variable set in the window wins over `.env`, so this does not touch the file:

```powershell
$env:VANTHOR_OPENROUTER_API_KEY = "sk-or-this-is-not-a-key"
uv run vanthor run "Calculate 25 multiplied by 17" --provider compat_openrouter --model amazon/ergo-1.0 --timeout 600
Remove-Item Env:VANTHOR_OPENROUTER_API_KEY
```

Expect `HTTP 401`, no model call counted, and `0 USD counted`. Read the whole output:
neither the wrong key nor the real one may appear in it. **Do not skip the `Remove-Item`
line**, or every later run in this window uses the wrong key.

## 7. One run through a chain, for the route label

`vanthor usage --by route` only has a name to show for a run that went through a named
chain. The routes file has the chain `work` with the one route `ergo`, which is the same
endpoint and the same model:

```powershell
uv run vanthor run "Calculate 25 multiplied by 17" --provider route_work --timeout 600
```

No `--model`: the chain names it. Leave `--stream` off here. A chain leaves a route whose
stream is silent for 10 seconds (`VANTHOR_FIRST_EVENT_SECONDS`), and under a budget that
ends the run as `cost_unknown` (ADR-0024, decision 24). Whether Ergo's stream stays
silent that long while it reasons is part A2's question, for another day.

## 8. Read what was used

```powershell
uv run vanthor usage --by model
uv run vanthor usage --by route
uv run vanthor budget show
```

`usage --by route` prints one line per UTC day and route. From the fake server:

```text
2026-12-09  -  3 run(s), 5 model call(s), 84 in / 28 out tokens, at least 0.000168 USD (1 with unknown cost)
2026-12-09  work/ergo  1 run(s), 2 model call(s), 42 in / 14 out tokens, 0.000084 USD
```

How to read a line:

- **The day** is a UTC day. Late evening in the US is already the next day.
- **The route**: `work/ergo` is the chain and the route's name from the routes file.
  **`-` is not an error**: it is every call that no chain made, which here is the runs
  of step 6 (`--provider compat_openrouter` asks the endpoint directly).
- **Runs, model calls, tokens**: a run with one tool call is two model calls. The tokens
  are what the host reported. Reasoning tokens are inside "out" where the host counts
  them, so "out" can be much larger than the answer looks.
- **The cost** is VANTHOR's estimate from your price table, not an invoice. `at least ...
  (1 with unknown cost)` means one call's tokens are not known, so the figure is a lower
  bound.

`usage --by model` is the same with `compat_openrouter/amazon/ergo-1.0` in place of the
route. A run that made no model call (the wrong-key one) is in neither.

`budget show` says what the caps have left. A run whose cost was unknown is counted by
the most it can have cost, and is listed with a command:

```text
Runs this month whose cost is unknown, counted by an estimate:
  exe_bc9fd65aaf094410  0.0279 USD counted, 0 known  (`vanthor budget release exe_bc9fd65aaf094410` counts only the known part)
```

Leave such a line as it is unless OpenRouter's own activity page shows what that call
cost. The estimate is the cautious figure.

**Compare once with OpenRouter's activity page**: the tokens and the cost of one run
there against the same run here. They will differ a little (section 4.7 of the ADR says
why). Write both down. If they differ a lot, that is a finding about the price table.

## 9. Stopping

```powershell
uv run vanthor stop
uv run vanthor stop --status
uv run vanthor stop --clear
```

`stop` ends every run that uses this data directory before its next model or tool call
and keeps new ones from starting. `--status` only says whether runs are stopped.
`--clear` lets runs start again.

## In a cloud container, or behind a proxy

The steps above are for a laptop. In a Linux cloud container (the Claude cloud
environment, for example) three things differ:

- **The key is a variable of the environment**, not a line of `.env`. Check it is there
  without printing it: `test -n "$VANTHOR_OPENROUTER_API_KEY" && echo set`.
- **`openrouter.ai` must be an allowed host** of the environment's network settings.
- **The container reaches the internet only through a proxy, and VANTHOR reads no proxy
  variable** (ADR-0024, decision 72). Copy the endpoints file and give the endpoint the
  proxy, written `http://HOST:PORT`. The container's `HTTPS_PROXY` says which:

  ```bash
  python3 - <<'PY'
  import json, os
  from urllib.parse import urlsplit
  data = json.load(open("docs/examples/endpoints.json"))
  proxy = urlsplit(os.environ["HTTPS_PROXY"])
  data["endpoints"][0]["proxy"] = f"http://{proxy.hostname}:{proxy.port}"
  json.dump(data, open("/tmp/endpoints-cloud.json", "w"), indent=2)
  PY
  export VANTHOR_ENDPOINTS_FILE=/tmp/endpoints-cloud.json
  ```

  Without it the run ends with `connection ... failed (gaierror)` and nothing is sent.

The settings of step 3 are `export NAME=value` lines, and `vanthor budget set` needs
`--yes` when there is no terminal to ask on (a script, or an agent running the steps).
That holds for the commands of this runbook, which has no Forge gate in it. The gates of
Forge (`forge assign approve`, `forge plan approve`, `forge push`, `forge fix`, and
marking the sandbox) take no `--yes` at all: they need a person at a terminal
([ADR-0026](../decisions/0026-claude-code-coder-bridge.md), decision 13).

## When you are done

- Close the PowerShell window: the settings of step 3 are gone with it. The key stays in
  `.env`, and the budgets stay stored for the workspace `trial`.
- The results go in `docs/trials/` as section 5 of the ADR says: what happened in each
  run, the tokens and the cost from step 8, OpenRouter's own figure. **No key, and no
  more of a model's answer than a finding needs.**
- If the trial is over for good, revoke the key at OpenRouter.
