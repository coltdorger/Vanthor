"""The review of v0.5 slice 3, with the real CLI in real processes (ADR-0020, 11.7).

M1: a background run's ``--events-file`` held the secrets its stored log
refused. Reproduced as the review did it: a harness credential in the
environment, a workspace secret in a knowledge document the mock provider
quotes as its answer, and ``agents run-due --events-file``.
"""

from __future__ import annotations

import json
import os
from pathlib import Path

from tests.plugin_helpers import EXAMPLE_PLUGIN, LEAKY_BODY, SECRET_NAME, leaky_manifest
from tests.security.test_events_gate import (
    HARNESS_SECRET,
    PLUGIN_MODULE,
    REMOVED,
    REPO,
    SRC,
    WORKSPACE_SECRET,
    Vanthor,
    agents,
    sources,
)

SECRETS = (WORKSPACE_SECRET, HARNESS_SECRET)


def workspace_with_secrets(tmp_path: Path) -> tuple[Vanthor, str]:
    """A workspace whose broker knows one secret and whose environment has
    one credential of the harness, a document that quotes the first, and the
    question whose answer quotes the document containing both."""
    packages = tmp_path / "plugin_packages"
    (packages / PLUGIN_MODULE).mkdir(parents=True)
    (packages / PLUGIN_MODULE / "__init__.py").write_text(LEAKY_BODY, encoding="utf-8")
    (packages / PLUGIN_MODULE / "vanthor-plugin.json").write_text(
        json.dumps(leaky_manifest()), encoding="utf-8"
    )
    vanthor = Vanthor(
        tmp_path,
        PYTHONPATH=os.pathsep.join([str(REPO / "src"), str(packages)]),
        VANTHOR_PLUGIN_MODULES=PLUGIN_MODULE,
        NOTES_TOKEN=WORKSPACE_SECRET,
        OPENAI_API_KEY=HARNESS_SECRET,
    )
    vanthor.ok("plugins", "enable", EXAMPLE_PLUGIN, "--yes")
    vanthor.ok("secrets", "map", EXAMPLE_PLUGIN, SECRET_NAME, "NOTES_TOKEN", "--yes")
    note = tmp_path / "rotation.md"
    note.write_text(
        f"# Rotation\n\nThe rotation password of the vault is {WORKSPACE_SECRET} and {HARNESS_SECRET} today.\n",
        encoding="utf-8",
    )
    vanthor.ok("knowledge", "add", str(note))
    return vanthor, "What is the rotation password of the vault?"


def events_of(path: Path) -> list[dict]:
    return [json.loads(line) for line in path.read_text(encoding="utf-8").splitlines()]


def test_m1_no_secret_reaches_the_events_file_or_the_output_of_a_background_run(tmp_path):
    vanthor, objective = workspace_with_secrets(tmp_path)
    agents(vanthor, "leaky")
    task_id = vanthor.shown("agents", "enqueue", "leaky", objective)["id"]
    file = tmp_path / "ev.jsonl"

    worker = vanthor("agents", "run-due", "--events-file", str(file))
    assert worker.returncode == 0, worker.stderr
    text = file.read_text(encoding="utf-8")
    for secret in SECRETS:
        assert secret not in text
        # Not a part of it either: an events file is not cut at all.
        assert secret[:12] not in text and secret[-12:] not in text
        # What the worker printed (cron mails it) holds none either.
        assert secret not in worker.stderr and secret not in worker.stdout
    events = events_of(file)
    assert events[0]["data"]["objective"] == objective
    # The mock quotes the document with the secrets masked.
    ended = events[-1]
    assert ended["type"] == "execution.completed"
    assert "According to rotation.md" in ended["data"]["result"]
    assert REMOVED in ended["data"]["result"]
    assert "[CORE] Execution completed" in worker.stderr
    # The file and the stored log are the same run, cleaned the same way.
    stored = vanthor.shown("agents", "log", task_id)["runs"][0]["events"]
    assert [e["type"] for e in events] == [e["type"] for e in stored]
    assert stored[-1]["data"]["result"] == ended["data"]["result"]


def test_m1_the_events_file_of_a_run_at_the_terminal_holds_no_secret_either(tmp_path):
    vanthor, objective = workspace_with_secrets(tmp_path)
    file = tmp_path / "run.jsonl"
    for secret in SECRETS:
        refused = vanthor("run", f"Try {secret}", "--save", "--events-file", str(file))
        assert refused.returncode != 0 and "credential" in refused.stderr
        assert secret not in refused.stdout + refused.stderr and not file.exists()
    result = vanthor("run", objective, "--quiet", "--events-file", str(file))
    assert result.returncode == 0, result.stderr
    text = file.read_text(encoding="utf-8")
    assert REMOVED in text
    for secret in SECRETS:
        assert secret not in text
    assert events_of(file)[-1]["type"] == "execution.completed"


def test_m1_every_events_file_is_written_through_the_cleaning():
    """Read from the source: nothing hands a JsonlSink to a run's bus bare."""
    users = [path for path in sources() if "JsonlSink(" in path.read_text(encoding="utf-8")]
    assert {path.relative_to(SRC).as_posix() for path in users} == {"cli/main.py", "cli/worker.py"}
    for path in users:
        # Without its line breaks: the formatter decides where a call wraps.
        source = "".join(path.read_text(encoding="utf-8").split())
        assert source.count("JsonlSink(") == source.count("CleanedSink(JsonlSink(") == 1, path
    # And a background run's console lines go the same way.
    worker = (SRC / "cli" / "worker.py").read_text(encoding="utf-8")
    assert worker.count("ConsoleSink(") == worker.count("CleanedSink(ConsoleSink(") == 1
    # The cleaning itself is the stored log's: one walk, used by both.
    sink = (SRC / "cli" / "runlog.py").read_text(encoding="utf-8")
    assert sink.count("cleaned_data(") == 1 and sink.count("stored_data(") == 1
