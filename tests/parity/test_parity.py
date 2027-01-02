"""The recordings, held against the command line and against the in-memory run."""

from __future__ import annotations

import json
import os
import re
from pathlib import Path
from typing import Any

import pytest

from tests.parity.adapters import ask_cli, ask_in_memory
from tests.parity.cases import CASES, CREDENTIAL
from tests.parity.recorder import Normalizer, differences, written
from vanthor.application import run_turn_sync
from vanthor.cli import chat as chat_cli
from vanthor.cli import main as main_cli
from vanthor.cli import turns
from vanthor.runtime.agent import AgentRuntime

RECORDINGS = Path(__file__).parent / "recordings"
# Set to 1 to write the recordings again from the command line. Every test
# then fails, so a run that wrote cannot be taken for a run that checked.
RECORD = "RECORD_PARITY"


@pytest.fixture(autouse=True)
def account(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("LOGNAME", "tester")
    for name in list(os.environ):
        if name.startswith(("OPENAI_", "OLLAMA_", "ANTHROPIC_")):
            monkeypatch.delenv(name)


def _path(name: str) -> Path:
    return RECORDINGS / f"{name}.json"


def recorded(name: str) -> dict[str, Any]:
    return json.loads(_path(name).read_text(encoding="utf-8"))


@pytest.mark.parametrize("service", [True, False], ids=["service", "old-wiring"])
@pytest.mark.parametrize("case", CASES, ids=str)
def test_the_command_does_what_was_recorded(case, service, tmp_path, monkeypatch):
    """Both wirings, until item A6 removes the old one (ADR-0032)."""
    monkeypatch.setattr(turns, "TURN_SERVICE", service)
    found = ask_cli(case, tmp_path, monkeypatch)
    now = {"case": case.name, "about": case.about, **vars(found)}
    if os.environ.get(RECORD) == "1":
        with pytest.MonkeyPatch.context() as patch:
            if case.refused_before_the_runtime and case.command != "task":
                memory = tmp_path / "in-memory"
                memory.mkdir()
                now["refused_before_the_runtime"] = case.refused_before_the_runtime
                now["in_memory"] = ask_in_memory(case, memory, patch).behavior
        _path(case.name).write_text(written(now) + "\n", encoding="utf-8", newline="\n")
        pytest.fail(
            f"recorded {_path(case.name).name}: read the difference, then run without {RECORD}"
        )
    was = recorded(case.name)
    assert differences(now["behavior"], was["behavior"]) == []
    assert differences(now["interface"], was["interface"]) == []


@pytest.mark.parametrize("name", ["run-tool-success", "chat-tool-success"])
def test_one_constant_chooses_and_a_turn_is_built_once(name, tmp_path, monkeypatch):
    (case,) = (case for case in CASES if case.name == name)
    built, module = [], main_cli if case.command == "run" else chat_cli
    ask = run_turn_sync
    monkeypatch.setattr(
        module, "run_turn_sync", lambda *given: built.append("service") or ask(*given)
    )
    old = AgentRuntime.run_sync
    monkeypatch.setattr(
        AgentRuntime, "run_sync", lambda *given, **more: built.append("old") or old(*given, **more)
    )
    for service, by in ((True, "service"), (False, "old")):
        built.clear()
        monkeypatch.setattr(turns, "TURN_SERVICE", service)
        directory = tmp_path / by
        directory.mkdir()
        ask_cli(case, directory, monkeypatch)
        assert built == [by]


@pytest.mark.parametrize("name", ["chat-memory-off", "chat-tools-off", "chat-memory-on"])
def test_chat_says_what_is_switched_off(name, tmp_path, monkeypatch):
    """The conversation also hands over nothing that is switched off, so a
    turn that said otherwise would show in no recording."""
    (case,) = (case for case in CASES if case.name == name)
    asked = []
    ask = run_turn_sync
    monkeypatch.setattr(
        chat_cli, "run_turn_sync", lambda turn, parts: asked.append(turn) or ask(turn, parts)
    )
    ask_cli(case, tmp_path, monkeypatch)
    assert asked
    assert {(turn.memory, turn.tools) for turn in asked} == {(case.memory, case.tools)}


@pytest.mark.parametrize("case", [case for case in CASES if case.command != "task"], ids=str)
def test_the_in_memory_run_does_the_same(case, tmp_path, monkeypatch):
    was = recorded(case.name)
    found = ask_in_memory(case, tmp_path, monkeypatch).behavior
    expected = was["in_memory" if case.refused_before_the_runtime else "behavior"]
    assert differences(found, expected) == []


# ------------------------------------------- what the recordings must say
# A recording can be written again by one command. These sentences can't:
# they are the acceptance run of docs/specs/01, checked in every recording.
def _ran(case_name: str) -> list[str]:
    behavior = recorded(case_name)["behavior"]
    return [ran["tool"] for turn in behavior["turns"] for ran in turn["tools_run"]]


@pytest.mark.parametrize("command", ["run", "chat", "task"])
def test_the_question_is_answered_with_one_authorized_effect(command):
    was = recorded(f"{command}-tool-success")
    (turn,) = was["behavior"]["turns"]
    assert turn["outcome"]["result"] == "The result is 425."
    assert _ran(f"{command}-tool-success") == ["calculator"]
    assert [entry["type"] for entry in was["behavior"]["stored"]["audit"]] == ["policy.allowed"]
    assert turn["outcome"]["usage"]["model_calls"] == 2


@pytest.mark.parametrize(
    "name",
    [
        case.name
        for case in CASES
        if case.name.endswith(
            tuple(
                [
                    "denied",
                    "declined",
                    "nobody-to-ask",
                    "has-no-room",
                    "tools-off",
                    "stopped-before",
                    "stopped-during",
                    "output-truncated",
                    "audit-fails",
                    "credential-in-prompt",
                    "unavailable",
                ]
            )
        )
    ],
)
def test_a_refusal_ran_no_tool(name):
    assert _ran(name) == []


@pytest.mark.parametrize("command", ["run", "chat"])
def test_a_refused_command_asked_no_model_and_stored_nothing(command):
    for why in ("stopped-before", "credential-in-prompt"):
        was = recorded(f"{command}-{why}")
        assert was["behavior"]["turns"] == [] and was["interface"]["exit_code"] != 0
        assert was["interface"]["rows"] == {}
        (turn,) = was["in_memory"]["turns"]
        assert turn["requests"] == [] and turn["tools_run"] == []
        assert was["in_memory"]["stored"]["messages"] == []


def test_memory_off_sends_nothing_that_is_stored():
    for name in ("run-memory-off", "chat-memory-off", "chat-pinned-memory-off"):
        was = recorded(name)
        assert "blue door" not in json.dumps(was["behavior"]["turns"])
    for name in ("run-memory-on", "chat-memory-on", "chat-pinned"):
        was = recorded(name)
        assert "blue door" in json.dumps(was["behavior"]["turns"][0]["requests"])


@pytest.mark.parametrize("command", ["run", "chat"])
def test_the_oldest_turns_are_left_out_and_the_session_keeps_them(command):
    was = recorded(f"{command}-context-trimmed")
    (turn,) = was["behavior"]["turns"]
    assert turn["outcome"]["messages_left_out"] > 0
    assert "2 plus 2" not in json.dumps(turn["requests"])
    assert "2 plus 2" in json.dumps(was["behavior"]["stored"]["messages"])


def test_a_credential_never_reaches_a_model_or_the_disk():
    for case in CASES:
        was = recorded(case.name)
        for kept in (was["behavior"], was.get("in_memory", {"turns": [], "stored": {}})):
            assert CREDENTIAL not in json.dumps(kept["stored"]), case.name
            for turn in kept["turns"]:
                assert CREDENTIAL not in json.dumps(turn["requests"]), case.name
    for command in ("run", "chat"):
        # Refused, and not repeated in the refusal.
        shown = recorded(f"{command}-credential-in-prompt")["interface"]
        assert CREDENTIAL not in json.dumps([shown["stdout"], shown["stderr"]])


# What a queued task may do differently from the same question asked with
# ``vanthor run``, and nothing else may (item A5). Each has a reason.
DIFFERENT = {
    "agent_id": "it is the agent's run, and says so",
    "session_id": "a task continues no conversation",
    "session_saved": "so there is none to add to",
    "resumed_messages": "nor turns to be shown",
    "messages_left_out": "nor too many of them",
}
# The events of a conversation: loaded, cut to what a request carries, kept.
CONVERSATION = ("session.", "context.trimmed")


def _comparable(recording: dict[str, Any]) -> dict[str, Any]:
    """``behavior`` without what :data:`DIFFERENT` names."""
    behavior = json.loads(json.dumps(recording["behavior"]))
    for turn in behavior["turns"]:
        for place in (turn["outcome"], turn["events"][0]["data"]):
            for name in DIFFERENT:
                place.pop(name, None)
        turn["events"] = [
            {"type": event["type"], "data": event["data"]}
            for event in turn["events"]
            if not event["type"].startswith(CONVERSATION)
        ]
    behavior["stored"].pop("messages")
    behavior["stored"].pop("scopes")
    return behavior


_QUEUED = [case.name.removeprefix("task-") for case in CASES if case.command == "task"]


@pytest.mark.parametrize(
    "name", [name for name in _QUEUED if f"run-{name}" in {case.name for case in CASES}]
)
def test_a_task_is_bound_like_the_same_question_in_the_foreground(name):
    """Cancellation, the stop file, budgets, limits, what is cleaned and
    what the audit log says: compared whole, request for request, event for
    event and record for record."""
    found = differences(_comparable(recorded(f"task-{name}")), _comparable(recorded(f"run-{name}")))
    places = {line.split(":")[0] for line in found}
    expected: dict[str, set[str]] = {
        # Denied for the run, or not among the agent's tools: both are no.
        "denied": {"turns[0].outcome.calculator"},
        # The foreground run continues a conversation, which is in each of
        # its requests, and this agent has standing instructions. A worker
        # does not read VANTHOR_MAX_PROVIDER_RETRIES.
        "own-settings": {
            "turns[0].outcome.limits.max_provider_retries",
            "turns[0].events[0].data.limits.max_provider_retries",
            *(f"turns[0].requests[{call}].{part}" for call in range(3) for part in _PROMPT),
        },
    }
    assert {re.sub(r"\.messages.*", ".messages", place) for place in places} == expected.get(
        name, set()
    ), found


_PROMPT = ("system", "messages")


def test_a_yes_at_the_terminal_is_not_there_for_a_task():
    """The same workspace asks for a yes. In the foreground a person gives
    it. A worker started from a terminal does not ask there."""
    assert _ran("run-asked-yes") == _ran("chat-asked-yes") == ["calculator"]
    assert _ran("task-nobody-to-ask") == []
    assert _ran("task-preapproved") == ["calculator"]
    methods = {
        name: [entry["data"]["method"] for entry in recorded(name)["behavior"]["stored"]["audit"]]
        for name in ("run-asked-yes", "task-nobody-to-ask", "task-preapproved")
    }
    assert methods == {
        "run-asked-yes": ["interactive"],
        "task-nobody-to-ask": ["non_interactive"],
        "task-preapproved": ["preapproved"],
    }


def test_what_a_worker_keeps_of_a_task_is_cleaned():
    was = recorded("task-credential-echoed")["interface"]
    assert was["task"]["events"] and was["task"]["result"]
    assert CREDENTIAL not in json.dumps(was)


def test_there_is_a_recording_for_every_case_and_no_other():
    assert {path.stem for path in RECORDINGS.glob("*.json")} == {case.name for case in CASES}


# --------------------------------------------------------- the instrument
def test_only_generated_values_are_normalized(tmp_path):
    normal = Normalizer(tmp_path)
    one, other = "exe_0123456789abcdef", "exe_fedcba9876543210"
    assert normal.value([one, other, one]) == ["<exe 1>", "<exe 2>", "<exe 1>"]
    assert normal.text("at 2026-12-22T05:00:00.123456+00:00 on 2026-12-22") == "at <time> on <date>"
    assert normal.text(f"{tmp_path / 'vanthor.db'}") == "<directory>/vanthor.db"
    assert normal.text("token 0123456789abcdef") == "token <token 1>"
    # Not generated: a digest, an amount, a count, a name the model chose.
    kept = ["a" * 64, "0.119", 425, True, None, "call_1", "mock_call_1", "1234567890"]
    assert normal.value(kept) == kept


def test_a_difference_is_named_by_its_place():
    was = {"turns": [{"state": "completed", "calls": 1}], "gone": 1}
    now = {"turns": [{"state": "failed", "calls": True}], "new": 2}
    assert differences(was, was) == []
    assert differences(now, was) == [
        "turns[0].state: recorded 'completed', found 'failed'",
        "turns[0].calls: recorded 1, found True",
        "gone: recorded 1, found '(absent)'",
        "new: recorded '(absent)', found 2",
    ]


def test_a_recording_reads_back_as_what_was_written():
    for case in CASES:
        was = recorded(case.name)
        assert json.loads(written(was)) == was
        assert _path(case.name).read_text(encoding="utf-8") == written(was) + "\n"
