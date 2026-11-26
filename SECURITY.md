# Security policy

Security is a foundational requirement of VANTHOR, not a later phase (FOUNDATION.md §15).

## Reporting a vulnerability

This is a private repository. Report suspected vulnerabilities **privately** to the repository
owner, either through GitHub's *Report a vulnerability* (Security → Advisories) or by direct
message. Don't open a public issue. Include reproduction steps and the affected commit.

## Security model

| Principle | How it is enforced today |
|---|---|
| **Least privilege / default deny** | Tools run only if a `PermissionPolicy` grants them. `AllowlistPolicy()` grants nothing. The runtime requires an explicit policy |
| **Exposure ≠ permission** | A tool must be registered, exposed to the execution, *and* granted. Unexposed tools are invisible to the model |
| **Human approval** | `REQUIRE_APPROVAL` decisions go to an `Approver`. The CLI's asks on the terminal, shows the tool and the arguments the model wrote (sanitized), and takes only `y` or `yes`. Without a terminal every request is declined, unless the operator named the tool with `run --approve`. Destructive tools must require approval, and a tool that declares `requires_approval` asks whatever the policy says. Every argument is listed by name and a long value is cut on its own, so one argument can't push another off the screen. If anything was cut, a yes does not count until the arguments were shown in full. Keys typed before the question appeared are discarded |
| **Per-workspace policy** | Each user and workspace has its own policy document: a rule per tool (`allow`, `approval`, or none, which denies) and the plugins enabled there. The evaluator denies any request that names another workspace. Only `vanthor policy` and `vanthor plugins` change a policy, a widening change is confirmed by a person, and every change is written to the audit log in the same transaction (ADR-0018) |
| **Plugins** | A plugin's tools exist only in a workspace where a person enabled it, after being shown its manifest. The grant pins the manifest and the package's files by SHA-256, and a plugin that changed is not loaded until it is approved again. The loader registers exactly the declared tools, with the declared risk and approval flag. A plugin's `register` gets its name and configuration, never the registry, the policy or the runtime. **What is hashed is what runs:** an approved plugin is compiled from the bytes that were hashed, never from a bytecode cache, and a package with a link, a named pipe or a device in it is refused. A tool name under another known plugin's prefix is refused. **An enabled plugin is trusted code:** see the limitations below |
| **Audit log** | Policy decisions, approvals, plugin changes and policy changes are appended to a per-workspace, hash-chained log in the database (`vanthor audit list`, `vanthor audit verify`). It holds tool names and a keyed digest (HMAC-SHA256) of the arguments, never arguments or results, and no free text the model chose: a tool name or call ID that doesn't look like one is stored as its hash. `audit verify` also checks that the stored policy is the one the log last recorded. With a log configured, a tool call whose decision can't be recorded is not run |
| **No self-escalation** | Policies, limits and exposed tools are fixed when the execution starts. Nothing the model or a tool emits can change them |
| **Untrusted content** | Model output is validated, and tool arguments are schema-checked. Tool results are returned as data, and the system prompt says so |
| **Bounded execution** | Iteration, tool-call, token and wall-clock limits, per-tool timeouts and bounded retries |
| **No dangerous primitives** | No `eval`/`exec`/`subprocess`/`pickle` in `src/` (enforced by `tests/security/`). No shell or filesystem tools exist: the model can't read a file, only be shown chunks a person stored |
| **Contained failures** | Tool crashes return a generic error to the model, so internal details aren't leaked |
| **Observability** | Every step (validated, allowed, denied, approval) is also a structured event, and can be written to JSONL. That stream is for watching a run. The audit log above is the durable record |
| **Stored conversations** | Saved only when asked. Every record is keyed by user and workspace and no query crosses them. Stored rows are validated on load, system messages are never stored or replayed, and only conversation content is written (ADR-0016) |
| **Stored knowledge** | Only `vanthor knowledge add` stores documents, from files a person names: text and Markdown, UTF-8, size-capped, no symbolic links followed (inside a directory never, a named link only with `--follow-symlinks`), stored NFKC-normalized without invisible characters. Each user and workspace has its own full-text index, so search scores say nothing about anyone else's documents. Keyed by user and workspace like sessions. Retrieved chunks reach the model as a delimited, attributed reference message, never the system prompt, and nothing else reads them: tools, policy and limits are fixed before retrieval. Events carry document IDs and scores, not text. Embeddings are float arrays, never pickle (ADR-0017) |
| **Secrets** | Only from environment variables. `.env` is git-ignored, and `.env.example` holds placeholders only |

## Hard rules for contributors and agents

- Never commit secrets, tokens, personal data or employer data. If one is committed, rotate it
  immediately. Removing it from history is not enough.
- Agents must not grant themselves permissions, modify security policies, or bypass approvals.
- Policy is changed by a person at the command line and by nothing else. Don't add a tool, an
  event handler or a code path in `runtime/`, `tools/`, `context/` or `gateway/` that stores a
  policy, enables a plugin or writes to the audit log other than by appending a decision.
  `tests/security/test_plugin_security.py` holds this.
- Explicit founder approval is required for: spending money, new external systems, external
  communications, destructive operations, production deployments, security-policy changes,
  untrusted plugins, and new permissions.
- No unrestricted shell or filesystem access. Future command execution will run in a sandbox
  (see the roadmap, v0.4).
- Household and enterprise environments stay strictly isolated. Employer systems are out of scope
  until a separate authorization and security review.

## Known limitations

- **An enabled plugin is not sandboxed.** It is Python code in the VANTHOR process. It can read
  files, use the network, read environment variables (the API key included), and import and
  change VANTHOR's own modules, which includes everything in this document. Capabilities in a
  manifest are what the plugin declares and what the harness will hand it, not a limit on its
  code. Enable only plugins whose code you would run yourself. Isolation needs a separate
  process, which is a pending decision (ADR-0018).
- **The digest check covers the plugin's own package.** Not what that package imports from
  elsewhere. Inside the package, the code that runs is the code that was hashed: it is compiled
  from the same bytes, no `.pyc` is read, and a compiled-only module or extension inside the
  package is not importable. Data files a plugin opens itself are read from the disk when it
  opens them, not from what was hashed.
- **The argument digest is only as private as its key file.** The key is in
  `<database>.audit-key`, readable by the owning account, and so by an enabled plugin. It keeps
  someone who has a copy of the log from guessing small arguments. Deleting the file makes all
  earlier digests unlinkable for good, which is the one way to make the log "forget".
- **`run --approve TOOL` approves every call of that tool in the run**, whatever the arguments.
- **The audit log is tamper-evident, not tamper-proof.** The chain has no secret. Someone who
  can write the database file (which is anyone running as you, an enabled plugin included) can
  rewrite a record and every hash after it, or replace the file with an older copy. Cutting off
  the newest records is only noticed if you kept the head hash that `audit verify` prints.
- **A plain run is not audited.** A workspace is audited once it has a stored policy (the first
  `plugins enable` or `policy` change), or always with `VANTHOR_AUDIT=true`.
- **No authentication.** The OS account is the authentication. `user_id`/`workspace_id` are
  claims that separate stored sessions, knowledge, policies and audit logs from each other, and
  nothing checks who may use which ID. The audit log's actor is the OS account name as the
  environment reports it. Real authentication comes with the first networked interface.
- **Approval shows what the model wrote.** The arguments are sanitized for the terminal and can
  still be misleading text. The tool name, plugin and risk above them are the harness's own.
  Text in a plugin's manifest, or text the model streams just before a question, can still
  imitate one of the harness's lines (to be filed as an issue).
- **The run's timeout counts the time a person takes to answer.** A run that times out while
  waiting ends as `timed_out` and the tool is not run.
- Plugin configuration (`plugins enable --set`) is stored as text in the database. It is not
  for secrets. Secret handling for plugins is planned (ADR-0018, slice 2).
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
- The approval channel is the terminal. There's no remote or asynchronous approval yet.
- Prompt-injection defense is structural (no self-escalation, data marking), not classifier-based.
