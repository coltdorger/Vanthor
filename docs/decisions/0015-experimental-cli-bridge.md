# ADR-0015: Experimental CLI bridge

- **Date:** 2026-11-25
- **Status:** **Removed on 2026-12-11.** `experimental/`, its tests and its containment test are
  gone from the repository (they are in git history). Its exit criteria asked for removal or a new
  ADR, and [ADR-0026](0026-claude-code-coder-bridge.md), decision 14, is that ADR: Forge's coder
  bridge (`src/vanthor/forge/coder_process.py`) is the successor, with a narrower job (one Forge
  stage, edit tools only, sandbox repository only). The text below is kept as the record of the
  experiment. Was: experimental, off by default, outside the `vanthor` package.
- **Deciders:** the founder chose to build it and accepted the charter exception. claude designed
  the containment under the founder's delegation. The points the founder should look at first are
  under "Decisions to confirm".

## Context

VANTHOR's real providers need either a local Ollama install or an API key. The founder wants to
try VANTHOR against a strong hosted model *before* setting up an API key, using a coding-agent CLI
that is installed and signed in on his machine: Claude Code (`claude`) or the Codex CLI (`codex`).

That collides with two rules, on purpose:

- **ADR-0010:** development tools are not runtime dependencies. Nothing under `src/` may invoke
  Claude Code or Codex.
- **AGENTS.md §2:** no `subprocess` in `src/`. `tests/security/` enforces it.

Both rules exist for good reasons, and both stay. A CLI bridge also carries a risk the HTTP
adapters don't: these CLIs are **agents**. They have their own shell, file and web tools. If one of
them ran a command while "just answering", a tool would have executed without a VANTHOR policy
decision, which is the one thing the harness promises never happens.

So the question isn't "should VANTHOR depend on a coding agent" (no). It's "how do we let the
founder run this experiment without weakening either rule or that promise".

## Decision

### 1. A recorded exception, kept out of the product

The bridge is an **exception to ADR-0010 and to the no-subprocess rule, granted by the founder,
for an experiment**. It isn't a reinterpretation of either. Both rules still hold for `src/vanthor`
with no change to their wording or their tests.

### 2. Containment: a separate top-level package that VANTHOR can't see

The code lives in `experimental/vanthor_cli_bridge/`, not under `src/`.

| Property | How it's enforced |
|---|---|
| Not part of the product | The wheel is built from `src/vanthor` only. A test reads `pyproject.toml` and fails if that changes |
| VANTHOR never imports it | A test scans every import in `src/vanthor`, and a second one fails if the source even contains the name (which catches `importlib` and a factory entry) |
| The existing invariant is untouched | `tests/security/test_security_invariants.py` is unchanged and still scans `src/vanthor` |
| One place starts processes | A test fails if any bridge module other than `process.py` calls `create_subprocess_exec`, or if anything imports `subprocess`, uses a shell, or passes `shell=` |
| No new dependencies | The bridge imports only `vanthor` and the standard library (tested). `uv.lock` is unchanged |

Why outside `src/` rather than `src/vanthor_experimental/`: the security scan, the wheel and the
"`src/` is the product" rule in AGENTS.md all key on `src/`. Putting the exception anywhere under
it would mean adding an exclusion to each of those, and an exclusion list is how exceptions spread.
Outside `src/`, every existing rule keeps working with no carve-out.

The dependency points one way: the bridge imports VANTHOR's public types
(`vanthor.gateway.provider`, `vanthor.core.*`, `vanthor.gateway.adapter_support`) and implements
the `ModelProvider` protocol. Because the runtime only knows that protocol, the runtime is not
modified.

### 3. Off by default, and awkward to turn on by design

- It is **not registered** in `gateway/factory.py`, is not a `VANTHOR_PROVIDER` value, and the
  `vanthor` command doesn't know it exists.
- There are two ways to use it: construct `CliBridgeProvider` in code, or use the runner
  `experimental/run_cli_bridge.py`.
- The runner refuses to start unless `VANTHOR_EXPERIMENTAL_CLI_BRIDGE=1` is set, and it needs an
  explicit `--backend claude|codex`. It prints an `[EXPERIMENTAL]` notice on every run.
- The runner builds what `vanthor run` builds: an `AgentRuntime` with the built-in calculator and
  an `AllowlistPolicy` that grants only the calculator.

A feature that is one environment variable away from the main CLI tends to become the way people
use the product. This one takes a separate command, so nobody ends up on it by accident.

### 4. Process safety

All of it is in `process.py`:

| Rule | Implementation |
|---|---|
| No shell | `asyncio.create_subprocess_exec` with an argv list |
| Nothing from a request in argv | The prompt (system text, tools, conversation) goes to the child's **stdin**. argv is constants plus an optional model name that must match `[A-Za-z0-9][A-Za-z0-9._:/-]*` |
| Safe even behind a Windows `.cmd` shim | Every argument the bridge adds is checked against a character set with nothing `cmd.exe` or a shell treats specially. npm installs these CLIs as `.cmd` files, which Windows runs through `cmd.exe` |
| Known program | Resolved with `shutil.which`. A missing program is a clear, non-retryable error. A match in the current directory (which Windows searches first) is refused |
| Minimal environment | An allowlist: `PATH`, the home and profile variables, temp and locale, proxy and CA settings, and the CLI's own config location (`CLAUDE_CONFIG_DIR` or `CODEX_HOME`). **No `VANTHOR_*` variable and no API key variable is passed**, so the CLI uses its saved login |
| Empty working directory | A fresh temporary directory per call, removed afterwards. The CLI has no project to look at |
| Timeout | Default 120 s per call. On timeout or cancellation the whole process **tree** is killed (POSIX: the process group. Windows: `taskkill /T /F`) |
| Output cap | stdout over 4 MiB kills the tree and the call fails. stderr is kept only up to 64 KiB |

### 5. The CLI's own tools are switched off

**Claude Code** (`claude -p`, print mode):

```text
claude -p --output-format json --tools "" --disallowedTools "mcp__*" --strict-mcp-config
       --safe-mode --disable-slash-commands --permission-mode dontAsk --max-turns 1
       --no-session-persistence --system-prompt "<fixed text>" [--model NAME]      (prompt on stdin)
```

| Flag | What the documentation says |
|---|---|
| `--tools ""` | "Restrict which built-in tools Claude can use. Use `""` to disable all" |
| `--disallowedTools "mcp__*"` | `--tools` "doesn't affect MCP tools; to deny those too, use `--disallowedTools "mcp__*"`" |
| `--strict-mcp-config` | "Only use MCP servers from `--mcp-config`". None is given, so none load |
| `--safe-mode` | CLAUDE.md, skills, plugins, hooks, MCP servers, custom commands and agents "do not load". Authentication still works, unlike `--bare`, which doesn't read the subscription login |
| `--permission-mode dontAsk` | "denies every call that would otherwise prompt" |
| `--max-turns 1` | "Limit the number of agentic turns". An answer takes one turn. Using a tool would take two |

**Confirmed, in two ways.** The flags are documented, and Claude Code 2.1.332 was run once with
exactly these flags and `--output-format stream-json --verbose`: its `system/init` event reported
`"tools": []`, `"mcp_servers": []`, `"skills": []` and `"permissionMode": "dontAsk"`. To repeat
that check after a CLI update, run the command above with those two output flags and read the first
line.

**Codex** (`codex exec`, non-interactive mode):

```text
codex exec --json --color never --sandbox read-only --skip-git-repo-check --ephemeral
      --ignore-user-config --ignore-rules
      -c approval_policy=never -c features.shell_tool=false -c features.unified_exec=false
      -c features.view_image=false -c features.multi_agent=false -c features.apps=false
      -c features.hooks=false -c web_search=disabled -c project_doc_max_bytes=0
      [--model NAME] -                                                            (prompt on stdin)
```

| Flag | What the documentation says |
|---|---|
| `--sandbox read-only` | "Sandbox policy for model-generated commands". Also the default for `codex exec` |
| `features.shell_tool=false` | `shell_tool`: "Enable command execution tools (stable; on by default)" |
| `web_search=disabled` | "`"disabled"` to remove the tool" |
| `features.view_image`, `multi_agent`, `apps`, `hooks` | Each documented as the switch for that tool family |
| `--ignore-user-config` | "Do not load `$CODEX_HOME/config.toml`", which is where MCP servers are configured. "Authentication still uses `CODEX_HOME`" |
| `approval_policy=never` | Never pauses for a human. Combined with the read-only sandbox, a blocked action fails instead of waiting |

**Not fully confirmed, so refused by default.** Two gaps remain. The configuration reference
documents no switch for Codex's file-editing tool (the read-only sandbox is what stops writes), and
`codex` isn't installed where this was built, so no real run has been inspected. `CliBridgeProvider`
therefore **refuses the codex backend** unless `accept_unverified_tool_isolation=True` is passed
(runner: `--accept-unverified-tool-isolation`). Closing the gap is listed under "Decisions to
confirm".

**A second line of defense for both.** Flags can change meaning between CLI releases, so the bridge
also reads each CLI's output for evidence that a tool was used, and discards the reply with a
non-retryable `ProviderError` if it finds any. For Claude Code that is a non-empty
`permission_denials`, more than one turn, or `error_max_turns`. For Codex it is any event item that
isn't an agent message, reasoning or a plan (an allowlist, so an item type nobody has seen yet also
fails). This detects after the fact. It doesn't prevent. The flags and the sandbox are the
prevention.

Sources, read on 2026-11-25:

- Claude Code CLI reference: <https://code.claude.com/docs/en/cli-reference>
- Claude Code programmatic (print mode) usage: <https://code.claude.com/docs/en/headless>
- Codex non-interactive mode: <https://developers.openai.com/codex/noninteractive>
- Codex command line options: <https://developers.openai.com/codex/cli/reference>
- Codex configuration reference: <https://developers.openai.com/codex/config-reference>

### 6. Tool calling is a text protocol

The CLIs take text and return text. They can't be told about VANTHOR's tools and can't return a
structured tool call. So `protocol.py` renders the request as a prompt:

- fixed instructions (a constant), telling the model to reply with exactly one JSON object, either
  `{"type":"final","text":"..."}` or
  `{"type":"tool_use","calls":[{"name":"...","arguments":{...}}]}`;
- then **one line of JSON** holding the system text, the tool specs and the whole conversation.

Everything untrusted is inside that one line. Inside a JSON string a newline is `\n`, so a tool
result can't end the data block or imitate the instructions above it. (A test tries.)

The reply is parsed with the gateway's existing `strict_json_loads`. One Markdown code fence around
the JSON is tolerated, and nothing else is: prose around the object, a wrong shape, an unknown
`type`, non-object arguments, an empty answer or more than 32 calls is an `InvalidModelResponse`.
Tool-call IDs always come from `new_tool_call_id()` (ADR-0011 §5). An ID the model wrote is
ignored, because the model would be inventing it and might repeat it.

Only the *shape* is checked. Whether the named tool exists and may run is decided by the registry
and the permission policy, as for every provider.

**Weaknesses compared with native tool calling.** These are why this can't be more than an
experiment:

- Nothing enforces the format. A provider with native tool calling constrains the model to the tool
  schema. Here the model is merely asked, and a chatty reply fails the whole run. There is no
  "repair" retry, since `InvalidModelResponse` is never retried.
- The model was not trained on this protocol. Expect more wrong tool choices and malformed
  arguments than with the same model through its API.
- The CLI wraps the prompt in its own context (Codex keeps its own base instructions), which
  competes with VANTHOR's system text and costs tokens.
- `max_output_tokens` is not enforced, `StopReason.MAX_TOKENS` is never reported, and there is no
  streaming.
- Each call starts a new process and re-sends the whole conversation: seconds of overhead per
  model call, and no prompt-cache control.
- Text only. No images, and no provider features such as structured outputs.

### 7. Errors and usage

| What happened | Raised | Retryable |
|---|---|---|
| Timeout (tree killed) | `ProviderError` | yes |
| The CLI was killed by a signal | `ProviderError` | yes |
| The CLI reports a failure whose text looks transient (rate limit, overloaded, 429/5xx, connection or network error) | `ProviderError` | yes |
| The program isn't on `PATH`, or can't be started | `ProviderError` | no |
| Non-zero exit with a usage error (for example an old CLI without `--safe-mode`) | `ProviderError` | no |
| Any other reported failure, including "not signed in" | `ProviderError` | no |
| Evidence that the CLI used its own tools | `ProviderError` | no |
| Exit 0 but the output isn't the expected JSON, is over the cap, or the reply breaks the protocol | `InvalidModelResponse` | n/a |

A timeout and a signal kill also set `ProviderError(unmetered=True)` (ADR-0011 amendment): the
prompt had been sent, so the provider may have done work nobody saw the counts for. A failure the
CLI reports itself is not unmetered. `ModelResponse.model` is always the requested model (or
`default` when the CLI chooses), never a name taken from the CLI's output.

The CLIs report failures as prose, so the transient check is a pattern match and is best effort.
Unrecognized failures are treated as permanent, so that a real problem is shown rather than
retried.

**Usage.** Claude Code's JSON result and Codex's `turn.completed` event both report token counts,
and the bridge uses them (for Claude, cached prompt tokens are counted as input). When a count is
missing it becomes `0`, which VANTHOR's ledger already treats as *unmetered* (ADR-0012). So with a
price table, the cost of such a run shows as **unknown, never zero**. A subscription isn't billed
per token anyway, so a per-token price for a bridge model would be a guess. The numbers also
include the CLI's own prompt overhead.

### 8. Tested with a fake CLI

`tests/experimental/fake_cli.py` is a small standard-library script that prints Claude-shaped or
Codex-shaped output and records what it was given. The bridge runs it through `sys.executable`, so
CI never needs a real CLI. Against it:

- the **whole provider contract suite** (`tests/contract/test_provider_contract.py`) runs for both
  backends, imported as is. `tests/contract/` isn't modified, and the bridge isn't added to
  `DRIVERS`, which lists the providers VANTHOR ships;
- unit tests check the flags, argv, stdin, environment, working directory, timeout and tree kill,
  output cap, tool-use detection, usage, and the runner's opt-in.

The fake follows the documented output formats, so it can't catch a difference between the
documentation and a real release. One manual run against real Claude Code 2.1.332, in the
development container, completed the calculator workflow through the runner (a `tool_use` reply,
the calculator result, then a `final` reply). Codex has had no real run.

## Terms of use

**Using a subscription CLI as a programmatic backend may be restricted by the provider's terms.**
A subscription is sold for use through the vendor's own tools, and its terms can limit automated
or third-party use. Nothing here checks or guarantees that this use is permitted for a given plan. **Colt should read the current terms for his plan
(Anthropic's for Claude Code, OpenAI's for Codex) before using this beyond a short local trial.**
An API key through the Anthropic adapter is the supported path and has no such question.

Also: at the time of writing neither `claude` nor `codex` is on the laptop's `PATH`, so this does
nothing until one is installed and signed in.

## Alternatives considered

| Option | Why not |
|---|---|
| Put it in `src/vanthor/gateway/` behind a flag | Breaks ADR-0010 and the subprocess invariant for the shipped package, and needs an exclusion in the security scan |
| `src/vanthor_experimental/` | Still under `src/`, so the "nothing in `src/` requires a dev tool" rule would need an asterisk. The wheel would need an explicit exclude instead of simply not listing it |
| Register it in `gateway/factory.py`, off by default | A provider name one environment variable away from the main CLI. It would also make the product import the experiment |
| Use the Claude Agent SDK instead of the CLI | An agent framework as a dependency (ADR-0001), and it's the same CLI underneath |
| Let the CLI run its own tools "read-only" as the primary control | Tool execution outside VANTHOR's policy, even if it only reads. For Codex the sandbox is kept, but as the backstop behind switches that remove the tools |
| `claude --bare` | Minimal, but bare mode never reads the subscription login. It needs an API key, which defeats the purpose |
| Ask the CLI for schema-constrained output (`--json-schema`, `--output-schema`) | Would tighten the format, but the two CLIs differ, strict schemas can't express free-form tool arguments, and the flags move. Worth trying if the experiment continues |
| Wait for the API key | The honest alternative. The founder chose to try the product sooner |

## Consequences

- The founder can run the calculator workflow against Claude through a signed-in CLI, with no API
  key and no change to the runtime, the factory, the settings or the main CLI.
- The repository now contains code that starts processes. It's outside the product, small, and
  fenced by tests, but it must be reviewed with that in mind, and it is one more thing to delete.
- The bridge is only as stable as two fast-moving CLIs. A CLI release can rename a flag or change
  its output. A renamed flag fails loudly (a usage error). A flag that silently stops disabling
  tools would be caught only by the output checks.
- Windows is the target platform for the trial, and the Windows paths (tree kill with `taskkill`,
  `.cmd` shims, the environment allowlist) are written but have only been run on Linux. The first
  real run there is itself a test.
- `ruff`, `mypy --strict` and coverage now also cover `experimental/vanthor_cli_bridge`.

## Exit criteria

This ADR is temporary. One of these ends it:

**Remove** (delete `experimental/vanthor_cli_bridge/`, `experimental/run_cli_bridge.py`,
`tests/experimental/`, `tests/security/test_experimental_containment.py` and the
`experimental` entries in `pyproject.toml`; mark this ADR "Removed") when any of these is true:

- the founder has an API key working through the Anthropic adapter, since the reason for the bridge
  is gone;
- the provider terms turn out not to allow this use;
- v0.3 work starts and it hasn't been used in the previous two weeks;
- a CLI update makes the tools impossible to switch off verifiably.

**Promote** only through a new ADR that supersedes this one, and only if all of these hold: the
terms clearly allow it; tool isolation is verified against the real binaries for every supported
backend, with a repeatable check; it has run on Windows; and it enters as what ADR-0010 already
anticipates, an *optional, permissioned integration* (v0.7 Forge), not as a default provider.

Until then nothing in `src/vanthor` may depend on it, and it must not grow features (streaming,
routing entries, settings).

## Decisions to confirm

1. **Codex is refused by default.** Its tool switches are documented but not verified on a real
   binary, and its file-editing tool has no documented switch. To close this: install `codex`, run
   the command in §5 with a prompt that asks it to list files, and check that the JSONL contains no
   `command_execution` or `file_change` item. If it does not, set
   `CodexBackend.tool_isolation_verified = True` in a small PR.
2. **Provider terms.** Read them before using this for more than a trial (see "Terms of use").
3. **API keys are not passed to the CLI.** The bridge uses the CLI's saved login only. If a key
   should be usable, that is a deliberate addition to the environment allowlist.
4. **`--safe-mode` also switches off your own Claude Code hooks, plugins and CLAUDE.md** for bridge
   calls. That is intended: the bridge should behave the same on every machine.
5. **Exit criteria.** In particular "remove once the Anthropic adapter works with an API key".

## Security implications

- The promise "no tool runs without a policy decision" depends, for this provider, on a third-party
  CLI honoring its flags. That is weaker than an HTTP API, which simply has no tools to run, and it
  is the main reason this is experimental. The layers are: tools switched off by flag, no MCP and
  no user customizations loaded, deny-all permission mode or read-only sandbox, an empty working
  directory, output checks that discard a reply if a tool was used, and refusal by default where
  isolation is unverified.
- The prompt, which contains the conversation and tool results, is sent to the CLI's vendor under
  the user's account. That is the same data an API adapter would send, but under consumer terms
  and consumer data handling rather than API terms.
- The child process can't see VANTHOR's secrets: its environment is an allowlist and no `VANTHOR_*`
  name can be added to it. It does run as the user and can read the user's files if its own
  sandboxing fails. VANTHOR doesn't sandbox it.
- Model output stays untrusted: strict parsing, shape checks only, and the registry and policy
  still decide every tool call.
- No shell, no request data in argv, and arguments restricted to a safe character set, so prompt
  content can't become a command line.
- Resource use is bounded: per-call timeout with a tree kill, an output cap and a prompt size cap.
