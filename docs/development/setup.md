# Development setup

## Windows (the founder's laptop)

Verified on 2026-11-24: Git 2.55, GitHub CLI 2.97, Python 3.13.15, PowerShell 5.1.
Missing: **uv** (required), Node.js, Docker and WSL (not needed until v0.2+).

```powershell
# 1. Install uv for the current user (no admin needed). Pick one:
winget install --id astral-sh.uv -e
# or: powershell -ExecutionPolicy ByPass -c "irm https://astral.sh/uv/install.ps1 | iex"

# 2. Sign in to GitHub with the project scope (needed for the Mission Control board)
gh auth login -h github.com -p https -w -s project

# 3. Clone and run
cd $HOME\ClaudeProjects
git clone https://github.com/coltdorger/vanthor.git
cd vanthor
uv sync
uv run vanthor run "Calculate 25 multiplied by 17"
uv run pytest
```

PowerShell 5.1 note: chain commands with `;` rather than `&&`, or use PowerShell 7 (`winget
install Microsoft.PowerShell`).

## Linux / macOS

```bash
curl -LsSf https://astral.sh/uv/install.sh | sh
git clone https://github.com/coltdorger/vanthor.git && cd vanthor
uv sync && uv run pytest
```

## Daily loop

```bash
uv run ruff format .        # format
uv run ruff check .         # lint (add --fix for safe autofixes)
uv run mypy                 # strict type check
uv run pytest --cov         # tests + coverage
```

## Recordings of a turn

`tests/parity/recordings` holds what 57 `run`, `chat` and queued-task cases do: the
output, what the model was sent, which tools ran, the events and what was
stored. A failing test there names each place that differs. If the change is
one you meant, write the recordings again and read the difference before you
commit it:

```bash
RECORD_PARITY=1 uv run pytest tests/parity -k the_command_does   # fails on purpose
git diff tests/parity/recordings
uv run pytest tests/parity
```

In PowerShell, set the variable first: `$env:RECORD_PARITY = 1`, and
`Remove-Item Env:RECORD_PARITY` afterwards.

## Updating a copy you already have

End a worker that is running (`vanthor agents work`) with Ctrl-C first. Then:

```bash
git pull
uv sync
uv run vanthor status
```

**Past Phase 2** (from the commit of 2026-12-22, 4d4b98c, to A6) there is
nothing else to do. It added no database migration, no setting and no
dependency. Checked on one database: used by the version before, then by
this one, then by the one before again. A conversation went on in all three,
queued tasks ran, and the audit chain held.

What you can notice:

- `vanthor run --deny-tool NAME` hides the tool from the model. Before, the
  model was shown it and refused. `vanthor chat` did that already.
- `vanthor chat eval` can score a little differently, because the model is no
  longer told about a tool it does not have.

**To go back**, check the older commit out and run `uv sync`. That works
while no migration lies between the two. A version that finds a newer
database than it knows refuses to open it, so after a migration you need the
copy of the database from before.

If you wrote code against VANTHOR's modules: `vanthor.cli.turns` and
`vanthor.cli.old_chat_memory` are gone. Ask `vanthor.application`.

## Editors

- **Cursor / VS Code:** select the interpreter at `.venv` (`uv sync` creates it). The project
  rules live in `.cursor/rules/vanthor.mdc`.
- **Claude Code / Codex:** both read `AGENTS.md`. Claude also reads `CLAUDE.md`.
