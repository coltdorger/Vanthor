## Summary

<!-- What does this change do, and why? Explain significant design decisions or tradeoffs. -->

Closes #

## Type of change

- [ ] feat
- [ ] fix
- [ ] docs
- [ ] test
- [ ] refactor
- [ ] chore / ci / deps

## Subsystem(s)

<!-- core, gateway, tools, security, context, runtime, observability, config, cli, docs, ci -->

## Verification

<!-- Paste the ACTUAL output. Never summarize or invent results. -->

```text
$ uv run ruff format --check . && uv run ruff check . && uv run mypy && uv run pytest --cov
```

## Security checklist

- [ ] No secrets, tokens, personal data or employer data
- [ ] No new tool runs without a policy decision
- [ ] No `eval` / `exec` / `subprocess` / `pickle` / unrestricted filesystem access in `src/`
- [ ] Model and tool output is treated as untrusted data
- [ ] New runtime dependencies justified below (or none added)

## Docs

- [ ] README / ARCHITECTURE / ADR / CHANGELOG updated where relevant

## Agent

<!-- Who authored this change: human, claude, codex, cursor. Independent reviewer: -->
