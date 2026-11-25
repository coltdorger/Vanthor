"""A stand-in for the ``claude`` and ``codex`` CLIs, so CI never needs the real ones.

Run as ``python fake_cli.py <state_dir> <the bridge's fixed flags...>``.

It answers in Codex's JSONL event format when the flags start with ``exec``,
and in Claude Code's ``--output-format json`` result format otherwise.

``<state_dir>/queue`` holds one JSON file per scripted reply, taken in name
order. Every invocation is recorded in ``<state_dir>/requests`` with its argv,
stdin, working directory and environment, which is how the tests check what
the bridge really passed. Standard library only, and it never imports VANTHOR.
"""

import json
import os
import subprocess
import sys
import time
from pathlib import Path


def main() -> int:
    state, flags = Path(sys.argv[1]), sys.argv[2:]
    stdin = sys.stdin.buffer.read().decode("utf-8")
    requests = state / "requests"
    requests.mkdir(exist_ok=True)
    record = {
        "argv": flags,
        "stdin": stdin,
        "cwd": os.getcwd(),
        "cwd_entries": os.listdir(),
        "env": dict(os.environ),
    }
    number = len(list(requests.iterdir()))
    (requests / f"{number:04d}.json").write_text(json.dumps(record), encoding="utf-8")

    queued = sorted((state / "queue").glob("*.json"))
    if not queued:
        print("fake cli: nothing was primed", file=sys.stderr)
        return 2
    step = json.loads(queued[0].read_text(encoding="utf-8"))
    queued[0].unlink()

    codex = bool(flags) and flags[0] == "exec"
    out = sys.stdout

    if step.get("spawn_child"):
        # A grandchild that outlives this process unless the whole tree is killed.
        child = subprocess.Popen([sys.executable, "-c", "import time; time.sleep(120)"])
        (state / "grandchild.pid").write_text(str(child.pid), encoding="utf-8")
    if step.get("hang"):
        time.sleep(120)
    if "flood_bytes" in step:
        chunk = "x" * 65536
        for _ in range(step["flood_bytes"] // len(chunk) + 1):
            out.write(chunk)
        out.flush()
        return 0
    if "raw_stdout" in step:
        out.write(step["raw_stdout"])
        print(step.get("stderr", ""), file=sys.stderr, end="")
        return step.get("exit", 0)
    if "stderr" in step:  # a usage error: nothing on stdout
        print(step["stderr"], file=sys.stderr)
        return step.get("exit", 2)

    if codex:
        events = [{"type": "thread.started", "thread_id": "fake"}, {"type": "turn.started"}]
        if step.get("tool_item"):
            events.append(
                {
                    "type": "item.completed",
                    "item": {"id": "item_0", "type": "command_execution", "command": "ls"},
                }
            )
        if "error" in step:
            events.append({"type": "error", "message": step["error"]})
            events.append({"type": "turn.failed", "error": {"message": step["error"]}})
        else:
            events.append(
                {
                    "type": "item.completed",
                    "item": {"id": "item_0", "type": "reasoning", "text": "…"},
                }
            )
            events.append(
                {
                    "type": "item.completed",
                    "item": {"id": "item_1", "type": "agent_message", "text": step["reply"]},
                }
            )
            usage = {"input_tokens": 120, "cached_input_tokens": 100, "output_tokens": 20}
            events.append(
                {"type": "turn.completed", **({} if step.get("no_usage") else {"usage": usage})}
            )
        for event in events:
            out.write(json.dumps(event) + "\n")
        return 1 if "error" in step else 0

    result = {
        "type": "result",
        "subtype": step.get("subtype", "success"),
        "is_error": "error" in step,
        "num_turns": step.get("num_turns", 1),
        "result": step.get("error", step.get("reply")),
        "session_id": "fake",
        "total_cost_usd": 0.0,
        "modelUsage": {"fake-claude-model": {}},
        "permission_denials": step.get("permission_denials", []),
    }
    if not step.get("no_usage"):
        result["usage"] = {
            "input_tokens": 10,
            "cache_creation_input_tokens": 30,
            "cache_read_input_tokens": 60,
            "output_tokens": 20,
        }
    out.write(json.dumps(result))
    return 1 if "error" in step else 0


if __name__ == "__main__":
    sys.exit(main())
