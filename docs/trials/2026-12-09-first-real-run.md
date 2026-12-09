# Trial: the first real run (ADR-0024, section 5, part A)

**Date:** 2026-12-09, 04:24 to 04:35 UTC · **Where:** the Claude cloud environment (Linux),
branch `fix/v08-endpoint-proxy` (needed for the container's proxy, decision 72) ·
**Host:** OpenRouter · **Model:** `amazon/ergo-1.0` · **Workspace:** `trial` ·
**Caps:** USD 1 per run, 5 per day, 10 per month.

The objective of every run was "Calculate 25 multiplied by 17" (one calculator call). No
code of any repository was sent to the model (decision 5 of ADR-0022). The key was checked
by its length only, and appears in no output and no file of the data directory (`grep`
of every log and of `~/.local/share/vanthor/`: no match).

## Price and model ID

OpenRouter's model list (read without the key) gives `amazon/ergo-1.0` at USD 1.00 per
million input tokens and 3.00 per million output tokens, plus cache reads at 0.03 per
million. The example price table is right for the first two and has no cache price.

## Runs

| Run | Completed | Calculator called | Tokens in / out | Cost (VANTHOR) | Wall time |
|---|---|---|---|---|---|
| whole 1 | yes | yes | 721 / 187 | 0.001282 | 3.4 s |
| whole 2 | yes | yes | 721 / 155 | 0.001186 | 1.9 s |
| whole 3 | yes | yes | 706 / 126 | 0.001084 | 3.3 s |
| streamed 1 | yes | yes | 721 / 169 | 0.001228 | 3.0 s |
| streamed 2 | yes | yes | 721 / 125 | 0.001096 | 2.0 s |
| streamed 3 | yes | yes | 721 / 181 | 0.001264 | 3.2 s |
| streamed 4 (timed) | yes | yes | 721 / 177 | 0.001252 | about 2.4 s |
| streamed 5 (timed) | yes | yes | 721 / 101 | 0.001024 | about 2.8 s |
| chain `work` | yes | yes | 691 / 131 | 0.001084 | 1.6 s |

Wall time is from the first model call to the answer (the process's own start, about
0.4 s, left out). Each model call took 0.5 to 2.2 s.

- **Whole and streamed both work**, every time. The second call (the tool result going
  back) was accepted every time: Ergo through OpenRouter does **not** need its reasoning
  passed back (the open question of decision 51).
- **The stream reports usage**: every streamed run had a known cost, none `cost_unknown`.
- **A `[STREAM]` line appeared** in every streamed run. **Time to first token** of the
  answer (measured byte by byte on runs 4 and 5): 1.0 and 1.1 s after the second call was
  sent. The reasoning before it is not shown, so a short answer arrives nearly at once
  after a silent second. The first call (the tool call) shows no text, as designed.
- **The answer's wording varies** ("25 × 17 = **425**", "25 multiplied by 17 equals
  **425**."), all correct. Ergo answers in Markdown.

## Wrong key

`sk-or-this-is-not-a-key` gave `HTTP 401: Missing Authentication header (check the key
the endpoint's key_env names)`, no model call counted, `0 USD counted`. Neither the
wrong key nor the real one is in the output. (OpenRouter's text says "missing" for a key
it does not recognise; the header was sent.)

## Usage and the provider's own figure

```text
$ vanthor usage --by model
2026-12-09  compat_openrouter/amazon/ergo-1.0  9 run(s), 18 model call(s), 6444 in / 1352 out tokens, 0.0105 USD
$ vanthor usage --by route
2026-12-09  -  10 run(s), 20 model call(s), 6137 in / 1253 out tokens, 0.009416 USD
2026-12-09  work/ergo  1 run(s), 2 model call(s), 691 in / 131 out tokens, 0.001084 USD
$ vanthor budget show
  day    5 USD for 2026-12-09: 0.0105 spent, 0 reserved, 4.9895 left
  month  10 USD for 2026-12: 0.0105 spent, 0 reserved, 9.9895 left
```

(The `-` line includes the two mock runs: 0 USD.)

**OpenRouter's own figure for the key: USD 0.00624** for the same nine runs, read from
its key endpoint about five minutes after the last run (it rose for a few minutes, then
held). VANTHOR's estimate, USD 0.0105, is **about 1.7 times higher**. The likely reason is
OpenRouter's cache: the system prompt and the tool definition are the same in every call,
and cached input costs 0.03 per million instead of 1.00. The price table has no cache
price and the adapter does not read cached-token counts, so VANTHOR counts every input
token at the full price. That errs on the safe side for a budget. Finding, not fixed here.

**Total spent: about USD 0.006**, against caps of 1 per run and 5 per day.

## Findings

1. **Works through OpenRouter, whole and streamed, with tools** (part A's question):
   yes, 9 of 9 runs.
2. **The cloud container needs a proxy**, and VANTHOR reads no proxy variable: decision
   72 (this branch) lets an endpoint name one.
3. **An account without credit answers HTTP 402** ("Insufficient credits"); reported with
   the host's text and not retried. The first key was on such an account.
4. **VANTHOR's cost estimate is about 1.7 times OpenRouter's** (cache pricing, above).
5. **The key's limit at OpenRouter is USD 100, not 10.** The runbook's rule 2 asks for 10.
6. `vanthor budget set` needs `--yes` without a terminal (said in the runbook now).

## Cheaper models, same harness (04:40 to 04:50 UTC)

Asked by the founder after part A: which cheaper model could be the everyday one. Each
model got five runs through `compat_openrouter`: the one-call objective twice (A), a
three-call objective twice ("What is (25 multiplied by 17) plus (1200 divided by 8)? Use
the calculator for each step.", B) and B once streamed (S). Prices are OpenRouter's list
prices per million tokens on this day; cost is VANTHOR's estimate (full input price).
Time is the whole process, about 0.4 s of it start-up.

| Model | In / out price | 5 of 5 correct | Tool calls valid | A time | B time | Cost of B |
|---|---|---|---|---|---|---|
| `qwen/qwen4-35b-a3b` | 0.024 / 0.144 | yes | 4 of 5 runs (see below) | 1.5 to 2.5 s | 2.8 to 5.5 s | 0.00009 |
| `deepseek/deepseek-v4.1-flash-1017` | 0.02 / 0.20 | yes | yes | 1.8 s | 3.2 to 4.1 s | 0.00010 |
| `z-ai/glm-5.3-flash` | 0.042 / 0.184 | yes | yes | 1.7 s | 3.1 to 3.8 s | 0.00011 |
| `openai/gpt-6-luna` | 0.10 / 0.50 | yes | yes | 1.9 s | 3.0 to 3.6 s | 0.00016 |
| `deepseek/deepseek-v4.1-flash` | 0.12 / 0.48 | yes | yes | 1.6 s | 2.7 to 2.9 s | 0.00041 |
| `anthropic/claude-haiku-5.5` | 0.10 / 0.50 | yes | yes | 1.7 to 1.9 s | 3.2 to 3.4 s | 0.00048 |
| `minimax/minimax-m3.1-flash` | 0.15 / 0.60 | yes | yes | 1.8 to 5.7 s | 2.2 to 4.6 s | 0.00052 |
| `amazon/ergo-1.0` | 1.00 / 3.00 | yes | yes | 2.0 to 3.0 s | 5.3 to 7.1 s | 0.0029 |
| `qwen/qwen3.8-flash` | 0.113 / 0.382 | **no, 0 of 5** | **no** | 9 to 10 s | 17 to 20 s | 0.0015 |

- **Seven cheaper models did what Ergo did, at a tenth to a thirtieth of the cost and
  about twice as fast.** Every stream reported usage.
- **`qwen/qwen3.8-flash` sent every number as text** (`"a": "25"`). VANTHOR refused each
  call (arguments are never repaired, ADR-0005), the model retried up to the iteration
  limit and then answered from its head, saying the calculator "appears to be
  malfunctioning". The harness did the right thing; the model is not usable here as is.
- **`qwen/qwen4-35b-a3b` did the same once** (the streamed run: two calls with text
  numbers, refused, then correct ones). It recovered, at the cost of two more model calls.
- **Five runs of two arithmetic tasks say that a model can call a tool through this
  adapter, not that it is good at an assistant's work.** That needs the trial of slice 4.

Total spent on this section: about USD 0.024 by VANTHOR's estimate. Budget after it:
`0.0348 spent` of the day's 5.

## A key in a test failure (found during this session)

The full test suite, run on this machine with `VANTHOR_OPENROUTER_API_KEY` and the trial's
settings in the environment, failed 7 tests, and one failure **printed the real key**: a
test of what a background run must never store collects the keys of the environment and
compared the set, and pytest shows both sides. The output went to a local file (deleted)
and to the agent's session, nowhere else; the founder was told to rotate the key. Fix: an
autouse fixture in `tests/conftest.py` removes every `VANTHOR_` variable and the two other
provider keys from the environment of every test. With the same environment the suite
now passes (5,517).
