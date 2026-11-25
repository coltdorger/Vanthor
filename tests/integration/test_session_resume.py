"""The v0.3 release gate, first half: resume across independent processes.

Each ``vanthor`` call below is a separate Python process (``python -m
vanthor``). The only thing they share is the database file, so whatever the
second one knows about the conversation, it read from storage (ADR-0016).

``subprocess`` is banned in ``src/`` and is fine here: this is the test
harness starting the product, not the product starting programs.
"""

from __future__ import annotations

import json
import os
import subprocess
import sys
from pathlib import Path

import pytest

REPO = Path(__file__).resolve().parents[2]


@pytest.fixture
def vanthor(tmp_path: Path):
    """Run the real CLI in a new process, against one database for the test."""
    db = tmp_path / "state" / "vanthor.db"
    env = {
        key: value
        for key, value in os.environ.items()
        if not key.startswith("VANTHOR_") and key != "ANTHROPIC_API_KEY"
    }
    env |= {
        "VANTHOR_DB_PATH": str(db),
        "PYTHONPATH": str(REPO / "src"),
        "PYTHONIOENCODING": "utf-8",
    }

    def call(*argv: str, **extra_env: str) -> subprocess.CompletedProcess[str]:
        return subprocess.run(  # noqa: S603 - a fixed interpreter and test-chosen arguments
            [sys.executable, "-m", "vanthor", *argv],
            env=env | extra_env,
            cwd=tmp_path,
            capture_output=True,
            text=True,
            encoding="utf-8",
            timeout=120,
            check=False,
        )

    call.db = db  # type: ignore[attr-defined]
    return call


def test_a_second_process_continues_the_first_ones_conversation(vanthor):
    first = vanthor("run", "Calculate 25 multiplied by 17", "--save", "--json")
    assert first.returncode == 0, first.stderr
    session = json.loads(first.stdout)["session_id"]
    assert json.loads(first.stdout)["result"] == "The result is 425."
    assert vanthor.db.is_file()

    # A new process: it has never seen 25, 17 or 425 except in the database.
    second = vanthor("run", "Now multiply that by 2", "--session", session)
    assert second.returncode == 0, second.stderr
    assert second.stdout.strip() == "VANTHOR: The result is 850."
    assert f"[SESSION] Resumed {session} (4 earlier message(s))" in second.stderr
    # It went through the calculator with the stored result as its input.
    assert '[AGENT] Tool requested: calculator {"operation": "multiply", "a": 425, "b": 2}' in (
        second.stderr
    )

    third = vanthor("run", "What was the previous result?", "--resume", "--quiet")
    assert (third.returncode, third.stdout) == (0, "VANTHOR: The previous result was 850.\n")

    shown = vanthor("sessions", "show", session, "--json")
    document = json.loads(shown.stdout)
    assert document["message_count"] == 10
    assert len({m["execution_id"] for m in document["messages"]}) == 3
    assert [m["text"] for m in document["messages"] if m["role"] == "user"] == [
        "Calculate 25 multiplied by 17",
        "Now multiply that by 2",
        "What was the previous result?",
    ]


def test_without_the_session_a_new_process_knows_nothing(vanthor):
    assert vanthor("run", "Calculate 25 multiplied by 17", "--save", "--quiet").returncode == 0
    # Not resumed: a new conversation.
    alone = vanthor("run", "What was the previous result?", "--quiet")
    assert alone.stdout == "VANTHOR: I have no earlier result in this conversation.\n"
    # Resumed, but as another user or in another workspace: not found.
    for scope in ({"VANTHOR_USER_ID": "someone-else"}, {"VANTHOR_WORKSPACE_ID": "elsewhere"}):
        other = vanthor("run", "What was the previous result?", "--resume", **scope)
        assert other.returncode == 2 and "no stored session to resume" in other.stderr
        assert "425" not in other.stdout + other.stderr


def test_a_deleted_session_is_gone_for_the_next_process(vanthor):
    session = json.loads(vanthor("run", "Calculate 2 plus 2", "--save", "--json").stdout)[
        "session_id"
    ]
    assert vanthor("sessions", "delete", session).returncode == 0
    after = vanthor("run", "What was the previous result?", "--session", session)
    assert after.returncode == 2 and f"no session {session}" in after.stderr
    assert json.loads(vanthor("sessions", "list", "--json").stdout)["sessions"] == []
    # No process left the file open or locked: it can be removed.
    vanthor.db.unlink()
