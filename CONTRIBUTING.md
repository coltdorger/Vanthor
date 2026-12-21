# Contributing to VANTHOR

VANTHOR is a private project led by its founder. Contributors are the founder and supervised AI
development agents (Claude Code, Codex, Cursor). Everyone follows [AGENTS.md](AGENTS.md).

## Workflow

1. **Pick an issue** from the *Current Sprint* view on the Mission Control board. Check that its
   dependencies are done and its acceptance criteria are clear. Move it to **In Progress** and set
   **Agent owner**.
2. **Branch** from `main`: `feat/<topic>`, `fix/<topic>`, `docs/<topic>`, `test/<topic>`,
   `refactor/<topic>`, `chore/<topic>`, `ci/<topic>`. For parallel work use `git worktree add`.
3. **Develop** with small, focused commits using
   [Conventional Commits](https://www.conventionalcommits.org/):
   `type(scope): summary`, e.g. `fix(runtime): stop after max tool calls`.
   Scopes: `core`, `gateway`, `tools`, `security`, `context`, `runtime`, `observability`,
   `config`, `cli`, `docs`, `ci`, `deps`.
4. **Verify locally** with the exact commands CI runs:
   ```bash
   uv run ruff format --check . && uv run ruff check . && uv run mypy && uv run mypy --platform win32 && uv run pytest --cov
   ```
5. **Open a PR** using the template. Paste real command output, link the issue, and call out any
   security-relevant change. Move the issue to **Review**.
6. **Review.** Significant changes get an independent review by a different agent or the founder.
   The founder approves and merges.
7. **Done** means every acceptance criterion is verified, CI is green, docs and ADRs are updated,
   and the issue is closed with a link to the PR.

## Definition of done (all issues)

- [ ] Acceptance criteria met and demonstrated
- [ ] Tests added or updated; the full suite passes
- [ ] `ruff`, `mypy --strict` clean
- [ ] Docs updated (README / ARCHITECTURE / ADR / CHANGELOG as relevant)
- [ ] No secrets, personal data or employer data
- [ ] Reviewed and merged via PR

## Versioning and releases

[Semantic Versioning](https://semver.org/). Before 1.0, minor versions (`0.x`) may break APIs.
Each release updates [CHANGELOG.md](CHANGELOG.md) ([Keep a Changelog](https://keepachangelog.com/)
format) and is tagged `vX.Y.Z` from `main`.

## Adding a dependency

Runtime dependencies need founder approval and a sentence in the PR on why the standard library or
an existing dependency isn't enough. Dev-only dependencies go in `[dependency-groups].dev`.
Add with `uv add <pkg>` (or `uv add --dev <pkg>`), and commit `uv.lock`.
