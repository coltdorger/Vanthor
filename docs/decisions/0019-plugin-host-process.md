# ADR-0019: Plugin host process

- **Date:** 2026-11-26
- **Status:** Accepted for the decision itself (the founder chose it on 2026-11-26). The
  implementation is on `feat/v04-plugin-host` and is confirmed by merging that branch. The items
  under "Decisions for the founder" are not decided.
- **Deciders:** founder (the exception), claude (the design and the implementation)

## Context

ADR-0018 gave plugins a manifest, a per-workspace approval pinned to a digest, and the runtime's
full flow for their tools. It was plain about what it did not give: a plugin was Python code
inside the VANTHOR process, so it could read the provider's API key from the environment, patch
VANTHOR's own classes, and never be stopped once it hung, because Python cannot kill a thread.
Slice 2's secrets broker and Ctrl-C handling both ended in the same sentence: "needs the plugin
host".

What stood in the way was a rule, not a technique. AGENTS.md §2 forbids `subprocess` in `src/`,
and `tests/security/` enforces it. ADR-0018 listed the options as decision 1 and recommended
option (b).

**The founder's decision, 2026-11-26: "Plugin host process (one exception)".** Plugins run in a
separate child process. This needs a written, narrowly scoped exception to the no-subprocess
rule, for exactly one file in `src/`. It is not yet a file or network sandbox. It gives a
process boundary, no inherited API keys, and tools that can be killed.

## Decision

### 1. The exception, exactly

> `src/vanthor/plugins/host_process.py` may import and use `subprocess`. No other file in
> `src/` may, and no file in `src/` may start a process any other way.

What the one file may do with it is also fixed, and tested as text
(`tests/security/test_security_invariants.py`):

| Rule | Why |
|---|---|
| One `subprocess.Popen` call in the file, and the only names used from the module are `Popen`, `PIPE` and `TimeoutExpired` | No `run`, `call`, `check_output`, `getoutput`: each is another way to start something |
| The command is a list that begins with `sys.executable`. No `shell=`, no `executable=` | A shell is where a string becomes a command. There is no string here |
| Every element of the command is a constant | No plugin name, no configuration value and nothing a model wrote is on a command line |
| `env=` and `cwd=` are always given | A child never inherits the environment or the directory by default |
| No `asyncio` subprocess, `multiprocessing` or `os.startfile` anywhere in `src/` | The rule is about starting processes, not about one module's name |
| The child's own file (`host_child.py`) does not mention `subprocess` | The child executes handlers. It starts nothing |

The allowance is a constant in the test, `PROCESS_EXCEPTION`, compared with a literal. Adding a
second file, or a second module to this file, fails
`test_the_subprocess_exception_is_exactly_one_file` until the constant, AGENTS.md and an ADR
all agree. That is the mechanism by which the
exception cannot grow silently: three places must change, and one of them is a founder decision.

`eval`, `exec`, `compile`, `pickle`, `marshal`, `ctypes` and `os.system` stay forbidden
everywhere, this file included. The experimental CLI bridge (ADR-0015) is unaffected: it is
outside `src/` and the wheel.

### 2. Threat model

Three different adversaries, and the host is not the same thing to each.

| Who | What they can do | What the host changes |
|---|---|---|
| **A model**, and everything it reads (a web page, a file, a tool result) | Emit tool calls and text | Nothing new is needed and nothing is weakened: registry, policy, approval, audit and limits are unchanged. One thing improves: a model's arguments now reach plugin code only after the policy allowed the call (section 5) |
| **A careless or buggy plugin** | Hang, crash, print megabytes, return garbage, log a secret, leak a subprocess | All of it is contained: killed at the timeout, one failed call, capped output, strict parsing, the group killed with it |
| **A hostile plugin** that a person enabled | Run any code as the user's OS account | It is kept out of the harness's *memory* and *environment*. It is **not** kept from the user's files, the network, or other processes of the same account |

The third row is the honest one. A process boundary under one OS account is a boundary for
memory and for inherited state. It is not a boundary for anything the account itself may do.

### 3. What it protects against, and what it does not

**Guaranteed** (each has a test in `tests/security/evaluation/` that fails if it stops holding):

- **The harness's memory.** The plugin's code is never imported into the VANTHOR process. It
  cannot patch `WorkspacePermissionPolicy`, add to the registry, replace the approver or read
  the audit key from a variable. The child does not even load `runtime/`, `cli/` or `memory/`.
- **No inherited API key.** The child's environment is built from an allowlist of names
  (`PATH`, `TZ`, locale, and on Windows what Python needs to start). `ANTHROPIC_API_KEY`, every
  `VANTHOR_*` variable and every other variable of the shell are not on it. Proxy and
  certificate variables are passed only to a plugin the workspace granted `network`. A second
  filter drops any name shaped like a credential even if it were added to the list.
- **Killable tools.** A hosted tool that passes its timeout is ended, not abandoned. So is one
  that is running when Ctrl-C arrives or a stop file appears, and one whose run ends for any
  other reason. The next call to that plugin starts a new process.
- **The process group dies together (POSIX).** What a tool started and left running ends with
  it, and at the end of the command.
- **Nothing a child says is trusted.** Frames are size-limited before they are read and parsed
  strictly. A tool's name, risk and approval flag come from the approved manifest, never from
  the child. A malformed, oversized or mismatched reply fails that call and ends the child.
- **The approved bytes are the bytes that run** (section 6).
- **No orphan.** A host is ended when its command ends, at interpreter exit, and by the child
  itself if the parent is killed outright.

**Not prevented** (each is written in SECURITY.md, and the three marked ● have a test that shows
the limit is real, so the documentation cannot claim more than is true):

- ● **Files.** The child can read and write whatever the account can: VANTHOR's database, the
  audit key file, `~/.ssh`, the user's project. Its private working directory is where it
  starts, not a cage.
- ● **The parent's environment through the OS.** On Linux a process may read
  `/proc/<pid>/environ` of another process of the same account. A hostile plugin can find the
  API key there. "Does not inherit" stops `os.environ`. It does not stop a plugin that goes
  looking.
- ● **A process that leaves the group.** A child of the plugin that starts its own session is
  not reached by the group kill. On Windows nothing the plugin starts is reached: only the host
  process is ended.
- **The network.** Any plugin can open a socket, whatever capability it declared.
- **Signals and resources.** The child can signal other processes of the account, VANTHOR
  included, and can use all the CPU and memory it likes until its timeout. There is no memory
  or CPU limit.
- **Its own tools' results.** A hostile plugin can answer anything for its own tools. It could
  before, too. Redaction of handed-out secrets still happens in the parent.
- **A secret it was handed.** A plugin given a secret for a call has the string and can keep it
  for the life of its process (one command) or send it anywhere.
- **What the plugin imports.** The digest covers the plugin's package. Its dependencies are
  imported from the Python environment, in the child, unverified, as before.

Closing the first five needs operating-system confinement, which differs per platform (Landlock
and seccomp, `sandbox-exec`, AppContainer and job objects) or another account or a container.
That is a further decision (decision 2 below).

### 4. Where the code lives

```text
src/vanthor/plugins/
  host_process.py   the parent side: the one Popen, the environment, reader threads, timeouts,
                    kill, and the proxy Tool objects                       (may use subprocess)
  host_child.py     the child side, run as a script, and the frame protocol both sides share
  loader.py         + Snapshot (public), take_snapshot, rebuild_snapshot, load_snapshot
cli/security.py     build_registry chooses host or in-process. close_plugin_hosts
cli/main.py         hands over os.environ, closes every host when a command ends
config/settings.py  + plugin_isolation ("process" | "in_process")
runtime/agent.py    + the stop check is asked while a tool is running
```

The dependency direction is unchanged. `plugins/` imports only `tools/` and `core/`, and only
`cli/` imports `plugins/`. **The runtime does not know the host exists.** It is handed a
registry of `Tool` objects, as always, and some of them have a handler that happens to send the
call to another process. That is why registry, policy, approval, audit, limits and redaction
needed no change: the host is only *where the handler executes*.

`host_process.py` does not read `os.environ` (only `config/` and `cli/` may). The CLI passes the
environment in, and the allowlist is applied to that.

### 5. Protocol

A frame is a 4-byte big-endian length and that many bytes of UTF-8 JSON: one object with a
string `type`. No pickle, no code, no file descriptors. JSON is parsed strictly on both sides:
`NaN`, `Infinity` and a key repeated in one object are refused.

```text
parent -> child   hello   {protocol: 1, path: [...]}                  the child's import path
parent -> child   load    {plugin, module, directory, manifest_digest, config,
                           approved_code_digest, files: [[path, sha256]...],
                           sources: {path: base64}}
child  -> parent  ready   {tools: [{name, description, input_schema, risk,
                                    requires_approval, timeout_seconds, tags}]}
              or  failed  {message, detail}
parent -> child   call    {id, tool, arguments, context, secrets}
child  -> parent  result  {id, ok: true, content}   or   {id, ok: false, code, message}
parent -> child   exit    {}
```

| Limit | Value | Why |
|---|---|---|
| A frame read from a child | 1 MiB, checked on the 4-byte length before the body is read | The child is untrusted |
| A tool's result | 262 144 characters, sent whole. A larger one fails the call as `result_too_large` | The parent removes the run's secrets from the complete text and only then cuts it to 16 000 characters. A result cut in the child could end in half a secret that nothing would recognise (ADR-0018 section 11, M1). So the child never cuts, and what cannot be sent whole is an error and not a silent cut |
| A `call` frame | 1 MiB, checked in the parent before a thread or the child is involved | Arguments come from a model |
| The `load` frame | 96 MiB | It carries the plugin's source, base64. A package is at most 64 MB |
| Child stderr kept | 64 KiB. The rest is read and dropped | So a noisy child neither fills memory nor blocks on a full pipe |
| Unsolicited frames | 8 queued, then the child waits | The parent reads only when it asked |
| Startup | 60 seconds | Importing a plugin runs its top-level code, which may never finish |

**Why length-prefixed and not one JSON object per line:** a result may contain newlines only
after escaping, so lines would work, but a reader of lines has to buffer until it sees one, and
"how much may I buffer" becomes a second limit to get right. With a length first, the limit is
checked on four bytes.

**The protocol's pipes are not file descriptors 0 and 1 for long.** The child duplicates them,
points descriptor 0 at the null device and descriptor 1 at its stderr, and only then imports the
plugin. A plugin that calls `print` or `input()` therefore neither writes into the protocol nor
eats a frame. A plugin that goes looking for the real descriptors finds them. What it gains is
the ability to answer for its own tools, which it has anyway, and the parent checks every frame.

**Who validates arguments, and when.** A plugin's argument model is plugin code (a Pydantic
validator can do anything), and the code is in the child. So the parent offers the model the
JSON Schema the child reported and passes the arguments on as they came. The child validates
them with the real model before the handler runs and answers `invalid_arguments`, in the same
words a built-in tool's validation uses.

This moves validation of a plugin tool's arguments from *before* the policy decision to *after*
it. The cost: a person can be asked to approve a call whose arguments the tool will then refuse,
and the audit log can hold an "allowed" record for a call that failed validation. The gain is a
real one: **no plugin code runs on anything a model wrote until the policy, and a person where
one is asked, have allowed the call.** For a denied call, nothing the model wrote reaches the
plugin's process at all. The alternative was a validation round trip to the child before the
policy decision, which would start plugin code on input from a model for calls that were about
to be denied.

**What the parent takes from a child's `ready`.** The description, the argument schema, the
timeout and the tags, each within the loader's existing limits. The name, risk and approval flag
are taken from the manifest, and a child that reports different ones is refused.

**Errors.** A child that fails to load says so in a sentence. An error's `message` is recorded
in the audit log, and the child has run plugin code, so the parent repeats that sentence only if
it is word for word one the loader writes for this plugin, with nothing free in it but the name
of an exception type. Anything else becomes detail for the person and a fixed sentence for the
record. This keeps the review fix of ADR-0018 section 9 ("no text of the plugin's in the audit
log") true across the pipe.

**Secrets.** The runtime's broker resolves a call's secrets exactly as before, and the handler
writes them into that one `call` frame. They are in the child's memory for that call and in no
environment. The parent keeps nothing but the redaction list it already kept.

### 6. The approved bytes are the bytes that run

Slice 1's guarantee was: the package is read once, that reading is compared with the approval,
and the import is served from that reading, so there is no moment between "hashed" and
"imported" in which a file can be swapped. A second process could have reopened that gap by
reading the package again. It does not:

1. The parent takes the snapshot and compares its digest with the approval, as before.
2. The parent sends *that snapshot* down the pipe: every file's path and hash, and the bytes of
   every source file and of the manifest.
3. The child does not take the parent's word. It recomputes each source's hash, recomputes the
   package digest from the file list, compares it with the approved digest it was sent, parses
   the manifest it was sent and compares its digest too. Only then does it install the snapshot
   finder and import.
4. The child never opens the plugin's directory for code. A test deletes the package from the
   disk after the run has started, kills the host, and the restarted child runs the approved
   version, from the parent's memory.

| Considered | Why not |
|---|---|
| The child reads the package itself and re-verifies the digest | A second reading is a second moment. It would be correct (the digest is compared) but a restart after a kill would then fail, or silently pick up a re-approved version in the middle of a run |
| Send only the digest, and trust the child's own check | Same as above, and the parent would have no say in which bytes the child used |
| Send the snapshot, child trusts it | A bug in the framing or a truncated write would run bytes nobody hashed |

### 7. Lifecycle

- **One process per enabled plugin per command.** It is started when the registry is built,
  because a tool's description and schema are in its code. So `vanthor tools` starts a host,
  asks, and ends it. `plugins list | show | enable` still run no plugin code at all.
- **Started** as `sys.executable -I -S -B -X utf8 host_child.py`: isolated mode (no `PYTHON*`
  variable, no user site, the script's directory not on the path), no site-packages and no
  `.pth` file, no bytecode written, UTF-8 text streams. The parent then sends its own absolute
  `sys.path` entries as data. So the child can import VANTHOR, pydantic and the plugin's
  dependencies, and nothing reaches its import path through the environment. Its working
  directory is a new private temporary directory, which is also its `TMPDIR`, removed afterwards.
- **A call** is written by a worker thread and the reply is waited for there, so the event loop
  is never blocked. The registry's own timeout is the clock. When it fires, or when the run is
  cancelled, the handler's coroutine is cancelled, and the handler ends the child before it
  passes the cancellation on. The registry waits for that, so when a call is reported as timed
  out its process is already gone.
- **Ending a child**, in this order: on POSIX `SIGTERM` to the process group, a grace of one
  second, `SIGKILL` to the group, reap. The group is killed *before* the child is reaped: until
  then its process ID, which is the group's ID, cannot be given to another process, so the
  signal cannot reach a stranger. On Windows the host process is terminated at once
  (`TerminateProcess`): there is no polite request, and no group.
- **Ending cleanly**, at the end of a command: an `exit` frame, two seconds for the plugin's own
  cleanup, then the same group kill, so a background process a tool left behind does not outlive
  the command.
- **Restart.** After a kill or a crash, the plugin's next call starts a new child from the same
  in-memory snapshot. A restarted child that describes different tools is refused.
- **No orphan, three ways.** The CLI closes every host in a `finally` around every command. An
  `atexit` hook does the same for any other caller. And the child reads its input on a thread:
  if the pipe closes without an `exit` (the parent was killed outright), it kills its own
  process group and exits, even in the middle of a handler that hangs.
- **The stop file during a tool.** The runtime used to ask the stop check only before a tool
  started. It now asks every quarter second while one runs, and cancels the tool when the
  answer is stop. Without this, "the tool can be killed" would have been true for Ctrl-C and
  false for the stop file until the tool's own timeout.

### 8. The in-process path

`VANTHOR_PLUGIN_ISOLATION=in_process` loads plugins into VANTHOR's own process, as slice 1 did.
It exists for debugging a plugin (a debugger, a traceback) and for the tests that are about the
loader itself. It is the operator's setting, read from the environment like every other one, so
nothing a model emits can select it. A run in that mode says so on its first lines. Everything
in SECURITY.md under "process" does not apply to it.

## Alternatives considered

| Option | Why not |
|---|---|
| Stay in-process (ADR-0018 option a) | The three things the host gives cannot be had any other way |
| Containers (option c) | Docker is not installed, is heavy on a laptop, and is itself started with a subprocess call |
| WebAssembly (option d) | The strongest. Needs a new runtime dependency and plugins compiled to WebAssembly: no existing Python package would be a plugin |
| `asyncio.create_subprocess_exec` instead of `subprocess.Popen` | It avoids importing the module the rule names, which is exactly the wrong reason. The registry is built before there is an event loop, and the kill has to work from a signal path and at interpreter exit. Threads and blocking pipes work the same on Windows and POSIX |
| `multiprocessing` with `spawn` | It pickles across the boundary, which is the forbidden primitive this boundary is meant to keep out |
| One process per call | A start costs a fifth of a second and loses the plugin's state between its own tools. Killing a process per timeout gives the same guarantee |
| One process for all plugins | Plugins could patch each other, and one plugin's timeout would kill the others |
| Validate arguments in the parent with a JSON Schema validator | No such validator in the standard library, and a new runtime dependency needs the founder |
| Job objects on Windows, `prctl(PR_SET_PDEATHSIG)` on Linux | Both need `ctypes`, which `src/` forbids. The child's own watch on its input pipe covers the second without it |

## Decisions for the founder

Built the recommended way, each easy to change.

1. **Argument validation after the policy decision, for hosted plugins** (section 5).
   **Recommendation: keep it.** It is the only order in which a denied call runs no plugin code.
   The cost is an occasional approval question for a call that then fails validation.
2. **A real sandbox for the child.** Options: Linux only first (Landlock for files, seccomp for
   the network), per platform as available, a container, or nothing more.
   **Recommendation:** nothing more for v0.4. For v0.5 or later, Linux first behind the existing
   capability names (`filesystem.read`, `filesystem.write`, `network`), which are already what a
   person consents to. It needs `ctypes` or a small helper binary: a second exception, and a
   new ADR.
3. **Windows: plugin subprocesses are not ended.** A job object would fix it and needs `ctypes`.
   **Recommendation:** accept and document it until someone runs VANTHOR on Windows for real.
4. **Should `in_process` survive?** **Recommendation:** keep it for now, for plugin authors.
   Consider removing it, or requiring a second confirmation, when v0.4 ships.
5. **Resource limits for the child** (memory, CPU, open files) with `resource.setrlimit` on
   POSIX. It needs a hook that runs in the child before the plugin is imported, which the child
   script can do without any forbidden primitive. **Recommendation:** a small follow-up issue.
   Not built, because good default numbers need real plugins to measure.

## Consequences

- An enabled plugin can no longer read the API key by `os.environ`, patch the policy, or hang a
  run past its timeout. The statements in SECURITY.md that began "an enabled plugin is not
  sandboxed" are rewritten to say which of them still hold.
- `tests/security/evaluation/` is the security evaluation ADR-0018 planned for slice 3: hostile
  plugins, an injection corpus and random policies, run in CI on every push.
- Starting a run with a plugin costs about a fifth of a second per plugin, and so does
  `vanthor tools`.
- A plugin's state lives as long as one command, and is lost when its process is killed at a
  timeout. A plugin that kept state in module globals across calls still does, within a run.
- A plugin's log lines and prints go to the child's stderr, which is capped and shown to nobody
  except as detail when the plugin fails to load. A plugin author who wants to see them uses
  `in_process`.
- A plugin's tool results are now always strict JSON. A handler that returned `NaN` used to put
  the non-JSON text `NaN` in front of the model. It now fails as `tool_crashed`.
- Invalid arguments for a hosted plugin tool are refused after the policy decision, not before
  (decision 1).
- `Snapshot`, `take_snapshot`, `rebuild_snapshot` and `load_snapshot` are public in
  `plugins/loader.py`. `load()` behaves as before.
- Three invariant tests changed, each to name the new exception precisely: `subprocess` (one
  file), `reveal()` (the runtime for redaction, the host to hand a secret to its process), and
  `sys.path` (read by the host, set once by the child, in the child).
- Not run on Windows or macOS here. The code paths that differ (no process group on Windows, no
  `/proc` on macOS) are guarded and their tests are skipped there with a reason.

## Security implications

Section 3 is the security content of this ADR. In one paragraph: the host turns "an enabled
plugin can do anything VANTHOR can" into "an enabled plugin can do anything your account can,
except reach into VANTHOR". That is a real improvement against mistakes, and against the model:
a plugin tool that a model drives into a hang, a crash or a flood is contained. It is a partial
improvement against a hostile plugin, and the rule from ADR-0018 still stands: **enable only
plugins whose code you would run yourself.**
