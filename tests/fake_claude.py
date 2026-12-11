"""A fake ``claude`` for the tests of the Claude Code coder bridge (ADR-0026,
section 12).

:func:`install` writes a small standard-library script into a directory of
the test (``tmp_path``) and makes it executable. Started by the bridge, the
script records what it was started with (its arguments, its environment,
its working directory and what it read from stdin), prints the events the
real CLI prints with ``--output-format stream-json``, and edits files as
its behaviour file says.

**The events are recorded, not invented.** ``UI``, ``INIT`` and ``RESULT``
are the events Claude Code 2.1.345 printed on 2026-12-11 for exactly the
bridge's command line, in an empty directory, with an empty environment
(but ``DISABLE_TELEMETRY=1``, which the bridge always sets) and
an empty home directory (so: not signed in, no model call), cut to the
fields the bridge reads and a few it must ignore. ``cwd`` and
``original_cwd`` are the directory the process runs in: the fake fills in
its own where the event holds :data:`CWD`. A real run's result has
``is_error: false`` and no ``api_error``: that one field pair is the only
thing here that was not seen, because the development container is not
signed in.

**The fake can't show what the real CLI does.** It shows what VANTHOR does
with whatever a process in that place prints and writes.

POSIX only: the script is started through its ``#!`` line. On Windows the
bridge starts an ``.exe`` and nothing else, which a test can't write.
"""

from __future__ import annotations

import json
import sys
from pathlib import Path
from typing import Any

UI = {"type": "system", "subtype": "ui_invalidate", "event": "ui.render"}
# Stands for the directory the fake is started in.
CWD = "<cwd>"
# The five built-in plugins 2.1.345 listed, as it listed them.
PLUGINS = [
    {"name": name, "path": "builtin", "source": f"{name}@builtin"}
    for name in (
        "cc-plugin-agents-md",
        "cc-plugin-telemetry",
        "cc-plugin-privacy",
        "cc-plugin-plugin-authoring",
        "cc-plugin-verbs",
    )
]
INIT: dict[str, Any] = {
    "type": "system",
    "subtype": "init",
    "cwd": CWD,
    "original_cwd": CWD,
    "tools": ["Edit", "Glob", "Grep", "Read", "Write"],
    "mcp_servers": [],
    "model": "claude-sonnet-4-5",
    "permissionMode": "acceptEdits",
    "slash_commands": [],
    "apiKeySource": "none",
    "claude_code_version": "2.1.345",
    "agents": ["claude", "Explore", "general-purpose", "Plan"],
    "output_style": "default",
    "skills": [],
    "plugins": PLUGINS,
    "analytics_disabled": True,
    "product_feedback_disabled": False,
    "sandbox_enabled": False,
    "additional_directories": [],
}
ASSISTANT = {
    "type": "assistant",
    "message": {"role": "assistant", "content": [{"type": "text", "text": "Working."}]},
}
RESULT: dict[str, Any] = {
    "type": "result",
    "subtype": "success",
    "is_error": False,
    "num_turns": 3,
    "result": "I added add() and a test.",
    "total_cost_usd": 0.42,
    "usage": {
        "input_tokens": 120,
        "cache_creation_input_tokens": 30,
        "cache_read_input_tokens": 50,
        "output_tokens": 70,
    },
    "permission_denials": [],
}
# The result the real CLI printed when it was not signed in (exit code 1).
NOT_SIGNED_IN: dict[str, Any] = {
    **RESULT,
    "is_error": True,
    "api_error": "no_credential",
    "terminal_reason": "api_error",
    "num_turns": 1,
    "result": "Not logged in · Please run /login",
    "usage": {"input_tokens": 0, "output_tokens": 0},
}

_SCRIPT = r"""
import json, os, sys, time
from pathlib import Path

here = Path(__file__).resolve().parent
behaviour = json.loads((here / "behaviour.json").read_text(encoding="utf-8"))
prompt = sys.stdin.read()
runs = here / "runs.jsonl"
with runs.open("a", encoding="utf-8") as stream:
    stream.write(json.dumps({
        "argv": sys.argv[1:], "env": dict(os.environ), "cwd": os.getcwd(),
        "prompt": prompt, "listing": sorted(
            str(p.relative_to(Path.cwd()).as_posix()) for p in Path.cwd().rglob("*")
        ),
    }) + "\n")

def say(event):
    event = {key: os.getcwd() if value == "<cwd>" else value for key, value in event.items()}
    sys.stdout.write(json.dumps(event) + "\n")
    sys.stdout.flush()

for event in behaviour.get("before", []):
    say(event)
if behaviour.get("raw"):
    sys.stdout.write(behaviour["raw"] + "\n")
    sys.stdout.flush()
if behaviour.get("init") is not None:
    say(behaviour["init"])
for step in behaviour.get("edits", []):
    target = Path(step["path"])
    if step["op"] == "write":
        target.parent.mkdir(parents=True, exist_ok=True)
        target.write_bytes(step["content"].encode("utf-8", "surrogateescape"))
    elif step["op"] == "delete":
        target.unlink()
    elif step["op"] == "symlink":
        target.parent.mkdir(parents=True, exist_ok=True)
        os.symlink(step["to"], target)
    elif step["op"] == "mkdir":
        target.mkdir(parents=True, exist_ok=True)
if behaviour.get("flood"):
    line = json.dumps({"type": "assistant", "pad": "x" * 60000}) + "\n"
    for _ in range(behaviour["flood"]):
        sys.stdout.write(line)
    sys.stdout.flush()
if behaviour.get("child"):
    # Something the CLI started and left behind: it must end with the run.
    pid = os.fork()
    if pid == 0:
        time.sleep(600)
        os._exit(0)
    (here / "child.pid").write_text(str(pid), encoding="utf-8")
if behaviour.get("sleep"):
    time.sleep(behaviour["sleep"])
for event in behaviour.get("after", []):
    say(event)
sys.exit(behaviour.get("exit", 0))
"""


def install(directory: Path, **behaviour: Any) -> Path:
    """Write the fake into ``directory`` and return the program's path.
    ``behaviour`` is what :func:`behave` takes."""
    directory.mkdir(parents=True, exist_ok=True)
    program = directory / "claude"
    program.write_text(f"#!{sys.executable}\n{_SCRIPT}", encoding="utf-8", newline="\n")
    program.chmod(0o755)
    behave(program, **behaviour)
    return program


def behave(
    program: Path,
    *,
    init: dict[str, Any] | None = INIT,
    edits: list[dict[str, Any]] | tuple[dict[str, Any], ...] = (),
    result: dict[str, Any] | None = RESULT,
    before: tuple[dict[str, Any], ...] = (UI,),
    raw: str = "",
    flood: int = 0,
    sleep: float = 0,
    child: bool = False,
    exit: int = 0,
) -> None:
    """What the fake does the next time it is started: the events before
    the init event, the init event (None: none), ``raw`` (a line that is
    printed as it is), the edits, and then the result event and the exit
    code. ``flood`` prints that many 60 kB events first, ``sleep`` waits
    before the result, ``child`` leaves a process behind."""
    after = [ASSISTANT, *([] if result is None else [result])]
    program.with_name("behaviour.json").write_text(
        json.dumps(
            {
                "before": list(before),
                "raw": raw,
                "init": init,
                "edits": list(edits),
                "flood": flood,
                "sleep": sleep,
                "child": child,
                "after": after,
                "exit": exit,
            }
        ),
        encoding="utf-8",
    )


def runs(program: Path) -> list[dict[str, Any]]:
    """What each start of the fake recorded, oldest first."""
    path = program.with_name("runs.jsonl")
    if not path.exists():
        return []
    return [json.loads(line) for line in path.read_text(encoding="utf-8").splitlines() if line]


def write(path: str, content: str) -> dict[str, Any]:
    return {"op": "write", "path": path, "content": content}
