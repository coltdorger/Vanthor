# vanthor_cli_bridge (EXPERIMENTAL)

Use a locally installed, signed-in coding-agent CLI as VANTHOR's model: Claude Code (`claude`) or
the Codex CLI (`codex`). It exists so VANTHOR can be tried before an API key is set up.

**Read [ADR-0015](../../docs/decisions/0015-experimental-cli-bridge.md) first.** In short:

- This is a recorded **exception** to ADR-0010 ("development tools are not runtime dependencies")
  and to the ban on starting processes. That's why it lives here and not in `src/vanthor`: it isn't
  part of the `vanthor` wheel, VANTHOR never imports it, and tests keep it that way.
- It is **off by default**. The `vanthor` command and `VANTHOR_PROVIDER` know nothing about it.
- It is **temporary**. The ADR lists when to delete it.

## Before you use it

1. **Check the provider's terms.** Using a subscription CLI as a programmatic backend may be
   restricted by the provider's terms (Anthropic's for Claude Code, OpenAI's for Codex). Nothing
   here checks that for you. An API key through a normal adapter is the supported path.
2. **Install a CLI and sign in.** Neither `claude` nor `codex` is on the laptop's `PATH` yet. After
   installing, run `claude` (or `codex login`) once and sign in, then open a new terminal so `PATH`
   is refreshed. The bridge uses that saved login. It never passes API keys to the CLI.

## Run it

From the repository root, in PowerShell:

```powershell
$env:VANTHOR_EXPERIMENTAL_CLI_BRIDGE = "1"
uv run python experimental/run_cli_bridge.py run "Calculate 25 multiplied by 17" --backend claude
```

In bash:

```bash
VANTHOR_EXPERIMENTAL_CLI_BRIDGE=1 \
  uv run python experimental/run_cli_bridge.py run "Calculate 25 multiplied by 17" --backend claude
```

Progress goes to stderr and the answer (`VANTHOR: ...`) to stdout, like `vanthor run`. The exit code
is 0 only if the run completed.

| Option | Meaning |
|---|---|
| `--backend claude\|codex` | Required. Which CLI to use |
| `--model NAME` | Model to ask the CLI for. Default: whatever the CLI is configured to use |
| `--executable PATH` | Full path to the CLI, if it isn't on `PATH` |
| `--cli-timeout SECONDS` | Limit for one CLI call (default 120). The CLI and anything it started are killed |
| `--timeout SECONDS` | Limit for the whole run (default 300) |
| `--max-iterations N` | Model calls allowed (default 8) |
| `--quiet` | Print only the answer |
| `--accept-unverified-tool-isolation` | Needed for `--backend codex`. See below |

The runner grants exactly one tool, the built-in calculator, through the same default-deny
`AllowlistPolicy` the main CLI uses.

### Codex needs an extra flag

Both CLIs are agents with their own shell and file tools, and those must stay off, so that
VANTHOR's policy is the only way a tool runs.

- **Claude Code:** verified. The flags are documented, and a real run reported an empty tool list.
- **Codex:** the bridge sets every documented switch and the read-only sandbox, but there's no
  documented switch for its file-editing tool, and it hasn't been checked against a real `codex`.
  So the codex backend is refused unless you add `--accept-unverified-tool-isolation`.

Whichever backend you use, the bridge discards a reply if the CLI's output shows it used one of its
own tools.

## Use it from code

```python
from vanthor.runtime.agent import AgentRuntime
from vanthor.security.policy import AllowlistPolicy
from vanthor.tools.builtin import builtin_registry
from vanthor_cli_bridge import CliBridgeProvider

runtime = AgentRuntime(
    provider=CliBridgeProvider("claude"),
    registry=builtin_registry(),
    policy=AllowlistPolicy(["calculator"]),
)
print(runtime.run_sync("Calculate 25 multiplied by 17").result)
```

`experimental/` must be on `PYTHONPATH` for the import to work. It isn't installed with `vanthor`.

## What to expect

- **Slow.** Every model call starts the CLI again and re-sends the conversation.
- **Less reliable than a real adapter.** Tools are requested through a text protocol, not native
  tool calling. If the model answers with anything but the expected JSON, the run fails with
  `invalid_model_response`. Run it again.
- **Cost shows as unknown.** Token counts come from the CLI when it reports them. A subscription
  isn't billed per token, so VANTHOR has no price for these models and says so instead of showing 0.
- **No streaming**, and no `--stream` flag.

## Troubleshooting

| Message | Meaning |
|---|---|
| `Set VANTHOR_EXPERIMENTAL_CLI_BRIDGE=1` | The opt-in variable isn't set in this terminal |
| `'claude' command was not found on PATH` | Not installed, or the terminal predates the install. Try `--executable` |
| `unknown option '--safe-mode'` (or another flag) | The CLI is too old for the flags the bridge relies on. Update it |
| `... Please run /login` or similar | The CLI isn't signed in. Run it once by hand |
| `reported using its own tools` | The CLI used a tool despite the flags. Don't work around it: record the CLI version and stop |
| `did not finish within 120s` | Raise `--cli-timeout`, or check the CLI works on its own |

## Files

| File | What it does |
|---|---|
| `provider.py` | `CliBridgeProvider`, a `ModelProvider` |
| `backends.py` | Each CLI's fixed flags, and how its output is read |
| `protocol.py` | The prompt that goes in and the JSON reply that comes out |
| `process.py` | The only place a process is started: argv list, minimal env, temp dir, timeout, caps |
| `runner.py` | The opt-in command-line runner |

Tests are in `tests/experimental/` (with a fake CLI, so no real one is needed) and
`tests/security/test_experimental_containment.py`.
