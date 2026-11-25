# Security policy

Security is a foundational requirement of VANTHOR, not a later phase (FOUNDATION.md §15).

## Reporting a vulnerability

This is a private repository. Report suspected vulnerabilities **privately** to the repository
owner, either through GitHub's *Report a vulnerability* (Security → Advisories) or by direct
message. Don't open a public issue. Include reproduction steps and the affected commit.

## Security model (v0.1)

| Principle | How it is enforced today |
|---|---|
| **Least privilege / default deny** | Tools run only if a `PermissionPolicy` grants them. `AllowlistPolicy()` grants nothing. The runtime requires an explicit policy |
| **Exposure ≠ permission** | A tool must be registered, exposed to the execution, *and* granted. Unexposed tools are invisible to the model |
| **Human approval** | `REQUIRE_APPROVAL` decisions go to an `Approver`. With none configured, every request is declined. Destructive tools must require approval |
| **No self-escalation** | Policies, limits and exposed tools are fixed when the execution starts. Nothing the model or a tool emits can change them |
| **Untrusted content** | Model output is validated, and tool arguments are schema-checked. Tool results are returned as data, and the system prompt says so |
| **Bounded execution** | Iteration, tool-call, token and wall-clock limits, per-tool timeouts and bounded retries |
| **No dangerous primitives** | No `eval`/`exec`/`subprocess`/`pickle` in `src/` (enforced by `tests/security/`). No shell or filesystem tools exist: the model can't read a file, only be shown chunks a person stored |
| **Contained failures** | Tool crashes return a generic error to the model, so internal details aren't leaked |
| **Auditability** | Every decision (validated, allowed, denied, approval) is a structured event, and can be written to JSONL |
| **Stored conversations** | Saved only when asked. Every record is keyed by user and workspace and no query crosses them. Stored rows are validated on load, system messages are never stored or replayed, and only conversation content is written (ADR-0016) |
| **Stored knowledge** | Only `vanthor knowledge add` stores documents, from files a person names: text and Markdown, UTF-8, size-capped, no symbolic links followed (inside a directory never, a named link only with `--follow-symlinks`), stored NFKC-normalized without invisible characters. Each user and workspace has its own full-text index, so search scores say nothing about anyone else's documents. Keyed by user and workspace like sessions. Retrieved chunks reach the model as a delimited, attributed reference message, never the system prompt, and nothing else reads them: tools, policy and limits are fixed before retrieval. Events carry document IDs and scores, not text. Embeddings are float arrays, never pickle (ADR-0017) |
| **Secrets** | Only from environment variables. `.env` is git-ignored, and `.env.example` holds placeholders only |

## Hard rules for contributors and agents

- Never commit secrets, tokens, personal data or employer data. If one is committed, rotate it
  immediately. Removing it from history is not enough.
- Agents must not grant themselves permissions, modify security policies, or bypass approvals.
- Explicit founder approval is required for: spending money, new external systems, external
  communications, destructive operations, production deployments, security-policy changes,
  untrusted plugins, and new permissions.
- No unrestricted shell or filesystem access. Future command execution will run in a sandbox
  (see the roadmap, v0.4).
- Household and enterprise environments stay strictly isolated. Employer systems are out of scope
  until a separate authorization and security review.

## Known limitations (v0.1)

- No authentication yet. `user_id`/`workspace_id` separate stored sessions and knowledge from each
  other, but nothing checks who may use which ID (v0.4).
- The session database is not encrypted. It is protected by the OS account that owns it, and
  anything typed into a saved conversation, including a secret, is stored as text. The same file
  holds the text of every document added with `vanthor knowledge add`, twice (table and index).
- Stored knowledge that matches a question is sent to the configured model provider, and with
  `VANTHOR_EMBEDDING_MODEL` set, document text and objectives are sent to the Ollama base URL.
  Don't add documents you would not paste into a prompt for that provider.
- A retrieved document can't change what the harness allows, but it can still mislead the model
  into a wrong answer. Check the cited source (`vanthor knowledge show <id>`) for anything that
  matters, and remove documents you don't trust.
- Full-text ranking statistics are shared by all scopes in one database, so another scope's
  documents can slightly change the order of your results. They can never appear in them.
- Synchronous tool handlers can't be forcibly stopped after a timeout (a Python thread limitation).
  Long-running tools must be async.
- The approval channel is a programmatic interface only. There's no interactive UI yet.
- Prompt-injection defense is structural (no self-escalation, data marking), not classifier-based.
