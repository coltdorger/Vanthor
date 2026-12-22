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

`tests/parity/recordings` holds what 38 `run` and `chat` cases do: the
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

## Editors

- **Cursor / VS Code:** select the interpreter at `.venv` (`uv sync` creates it). The project
  rules live in `.cursor/rules/vanthor.mdc`.
- **Claude Code / Codex:** both read `AGENTS.md`. Claude also reads `CLAUDE.md`.
