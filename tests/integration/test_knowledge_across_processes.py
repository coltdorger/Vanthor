"""The v0.3 release gate, second half: knowledge retrieved across independent processes.

Process A ingests a document with ``vanthor knowledge add``. Process B, a new
``python -m vanthor`` that shares nothing with A but the database file, is
asked a question and is shown the relevant chunk. The mock provider answers
by quoting the reference data it was sent, so the answer on stdout is proof
that the chunk was in the request the provider received (ADR-0017).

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
FACT = "The staging server listens on port 8443."
QUESTION = "Which port does the staging server use?"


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


@pytest.fixture
def notes(tmp_path: Path) -> Path:
    folder = tmp_path / "notes"
    folder.mkdir()
    (folder / "deploy.md").write_text(
        f"# Deploy notes\n\n{FACT}\n\n## Rollback\n\nThe on-call engineer runs the rollback.\n",
        encoding="utf-8",
    )
    (folder / "pets.md").write_text(
        "# Office pets\n\nThe office cat is called Turing and sleeps on the server rack.\n",
        encoding="utf-8",
    )
    return folder


def test_a_second_process_retrieves_what_the_first_one_ingested(vanthor, notes):
    # Process A: ingest. It runs no model at all.
    added = vanthor("knowledge", "add", str(notes / "deploy.md"), str(notes / "pets.md"), "--json")
    assert added.returncode == 0, added.stderr
    by_title = {d["title"]: d["id"] for d in json.loads(added.stdout)["documents"]}
    assert set(by_title) == {"deploy.md", "pets.md"} and vanthor.db.is_file()

    # Process B: a new runtime. All it has of the document is the database.
    events = vanthor.db.parent / "events.jsonl"
    run = vanthor("run", QUESTION, "--events-file", str(events))
    assert run.returncode == 0, run.stderr
    # The mock quotes the reference data in the request it was given.
    assert run.stdout.strip() == f"VANTHOR: According to deploy.md (chunk 0): {FACT}"
    # Both documents mention a "server". The one about the staging port ranks first.
    deploy, pets = by_title["deploy.md"], by_title["pets.md"]
    assert (
        f"[KNOWLEDGE] Retrieved 2 chunk(s) by lexical search, 2 sent as untrusted reference "
        f"data: {deploy}#0, {pets}#0" in run.stderr
    )

    # The audit log says which chunks were used, and that event holds none of their text.
    lines = events.read_text(encoding="utf-8").splitlines()
    (line,) = [line for line in lines if json.loads(line)["type"] == "knowledge.retrieved"]
    retrieved = json.loads(line)["data"]
    assert [c["document_id"] for c in retrieved["chunks"]] == [deploy, pets]
    assert retrieved["injected"] == 2 and retrieved["mode"] == "lexical"
    for absent in ("8443", "staging", "Turing", "deploy.md", str(notes)):
        assert absent not in line

    # Process C: a different question finds the other document.
    other = vanthor("run", "What is the office cat called?", "--quiet")
    assert other.stdout.strip() == (
        "VANTHOR: According to pets.md (chunk 0): "
        "The office cat is called Turing and sleeps on the server rack."
    )


def test_without_the_knowledge_a_new_process_knows_nothing(vanthor, notes):
    assert vanthor("knowledge", "add", str(notes / "deploy.md")).returncode == 0
    # Retrieval switched off: the same question, no reference data.
    off = vanthor("run", QUESTION, "--no-knowledge", "--quiet")
    assert off.stdout.startswith("VANTHOR: I can only handle simple arithmetic")
    # Another workspace: the document isn't there for it.
    elsewhere = vanthor("run", QUESTION, "--quiet", VANTHOR_WORKSPACE_ID="other")
    assert elsewhere.stdout.startswith("VANTHOR: I can only handle simple arithmetic")
    # And with it, the answer comes from the document.
    assert FACT in vanthor("run", QUESTION, "--quiet").stdout


def test_knowledge_can_be_corrected_and_deleted_between_processes(vanthor, notes):
    deploy = notes / "deploy.md"
    vanthor("knowledge", "add", str(deploy))
    deploy.write_text("# Deploy notes\n\nThe staging server listens on port 9000.\n", "utf-8")
    assert vanthor("knowledge", "add", str(deploy)).stdout.startswith("updated")
    corrected = vanthor("run", QUESTION, "--quiet").stdout
    assert "port 9000" in corrected and "8443" not in corrected

    listing = json.loads(vanthor("knowledge", "list", "--json").stdout)
    (document,) = listing["documents"]
    assert vanthor("knowledge", "remove", document["id"]).returncode == 0
    gone = vanthor("run", QUESTION, "--quiet")
    assert gone.stdout.startswith("VANTHOR: I can only handle simple arithmetic")


def test_resume_and_retrieval_together_across_three_processes(vanthor, notes):
    """Both halves of the gate in one conversation."""
    vanthor("knowledge", "add", str(notes / "deploy.md"))
    first = vanthor("run", "Calculate 25 multiplied by 17", "--save", "--json")
    session = json.loads(first.stdout)["session_id"]
    second = vanthor("run", QUESTION, "--session", session, "--json")
    summary = json.loads(second.stdout)
    assert summary["resumed_messages"] == 4 and len(summary["knowledge_chunks"]) == 1
    assert summary["result"] == f"According to deploy.md (chunk 0): {FACT}"
    third = vanthor("run", "What was the previous result?", "--resume", "--quiet")
    assert third.stdout == "VANTHOR: The previous result was 425.\n"
    # The session holds the conversation, not the reference data.
    shown = vanthor("sessions", "show", session, "--json").stdout
    assert "VANTHOR_REFERENCE" not in shown and json.loads(shown)["message_count"] == 8
