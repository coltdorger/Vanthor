"""What holds for the assistant whatever a model says (ADR-0024, sections
14 and 19).

Source tests and a few direct ones. They are the rules of AGENTS.md's
paragraph on the assistant, in a form that fails when one is broken.
"""

from __future__ import annotations

import ast
import re
from pathlib import Path

from pydantic import BaseModel

import vanthor
from vanthor.agents.assistant import (
    HandOffArguments,
    RememberArguments,
    hand_off_tool,
    remember_tool,
)
from vanthor.agents.external import DispatchRequest, SimulatedBridge, simulated_bridges
from vanthor.cli import forge_run, locality
from vanthor.memory.assistant import CHAT_TOOLS, EXTERNAL_KINDS
from vanthor.security.execution import ExecutionPolicy
from vanthor.security.policy import AllowlistPolicy, Decision, PolicyRequest
from vanthor.tools.builtin import builtin_registry

SRC = Path(vanthor.__file__).parent
STORE = "vanthor.memory.sqlite_assistant"


def _sources() -> dict[str, str]:
    return {
        path.relative_to(SRC).as_posix(): path.read_text(encoding="utf-8")
        for path in sorted(SRC.rglob("*.py"))
    }


def _imports(text: str) -> set[str]:
    found: set[str] = set()
    for node in ast.walk(ast.parse(text)):
        if isinstance(node, ast.Import):
            found |= {alias.name for alias in node.names}
        elif isinstance(node, ast.ImportFrom) and node.module:
            found.add(node.module)
            found |= {f"{node.module}.{alias.name}" for alias in node.names}
    return found


def _calls(text: str) -> set[str]:
    return {
        node.func.id if isinstance(node.func, ast.Name) else node.func.attr
        for node in ast.walk(ast.parse(text))
        if isinstance(node, ast.Call) and isinstance(node.func, ast.Name | ast.Attribute)
    }


def test_only_chat_and_memory_import_the_assistants_store():
    users = {name for name, text in _sources().items() if STORE in _imports(text)}
    assert users == {"cli/chat.py", "cli/memory.py"}


def test_the_assistants_tables_are_named_in_one_store_and_the_migration():
    named = {
        name
        for name, text in _sources().items()
        if re.search(
            r"\bassistant_(facts|summaries|pieces|vectors|progress|targets|handoffs)\b", text
        )
    }
    assert named == {"memory/sqlite.py", "memory/sqlite_assistant.py"}
    # And the only DELETE for them is the store's.
    deleting = {
        name for name, text in _sources().items() if re.search(r"DELETE FROM assistant_", text)
    }
    assert deleting == {"memory/sqlite_assistant.py"}


def test_a_conversation_and_its_memory_are_deleted_by_one_write_in_one_place():
    """B09: forgetting a conversation is one transaction of the assistant's
    store, which borrows the session store's statements for the turns. The
    memory command does not delete in two steps, and nothing else can take
    the turns and leave the memory through this door."""
    callers = {name for name, text in _sources().items() if "delete_session_at" in _calls(text)}
    assert callers == {"memory/sqlite_assistant.py"}
    deleting = {
        name
        for name, text in _sources().items()
        if re.search(r"DELETE FROM (messages|sessions)\b", text)
    }
    assert deleting == {"memory/sqlite.py"}
    assert "delete_session" not in _calls(_sources()["cli/memory.py"])
    # The one command that deletes turns alone is `vanthor sessions delete`
    # (ADR-0024, decision 86: chat notices, and sends no stale memory).
    alone = {name for name, text in _sources().items() if "delete_session" in _calls(text)}
    assert alone == {"cli/sessions.py"}


def test_the_worker_run_and_forge_name_nothing_of_the_assistant():
    """A background agent's task still starts empty (ADR-0020, decisions 6
    and 40): nothing that runs unattended, and nothing of Forge, reads what
    the assistant remembers or holds one of its tools."""
    words = (
        "sqlite_assistant",
        "memory.assistant",
        "memory.recall",
        "context.assistant",
        "agents.assistant",
        "agents.external",
        "remember_tool",
        "hand_off_tool",
        "RecallView",
    )
    for name, text in _sources().items():
        unattended = (
            name in {"cli/worker.py", "cli/forge_run.py", "cli/forge.py", "cli/agents.py"}
            or name.startswith(("forge/", "runtime/", "tools/", "gateway/", "plugins/"))
            or name == "agents/delegation.py"
        )
        if unattended:
            for word in words:
                assert word not in text, (name, word)
    # `vanthor run` is one function of cli/main.py: it names none of them.
    main = ast.parse(_sources()["cli/main.py"])
    (run,) = [
        node
        for node in ast.walk(main)
        if isinstance(node, ast.FunctionDef) and node.name == "_cmd_run"
    ]
    body = ast.unparse(run)
    assert "chat" not in body and "assistant" not in body and "memory_cli" not in body


def test_the_two_tools_are_built_in_chat_only_and_are_in_no_registry_of_run():
    builders: dict[str, set[str]] = {"remember_tool": set(), "hand_off_tool": set()}
    for name, text in _sources().items():
        for tool in builders:
            if tool in _calls(text):
                builders[tool].add(name)
    assert builders["remember_tool"] == {"cli/chat.py"}
    # The evaluation builds hand_off too, with fakes that record into a list.
    assert builders["hand_off_tool"] == {"cli/chat.py", "cli/chat_eval.py"}
    assert not set(builtin_registry().names()) & CHAT_TOOLS


def test_a_model_chooses_a_name_and_a_text_and_nothing_else():
    assert set(RememberArguments.model_fields) == {"text"}
    assert set(HandOffArguments.model_fields) == {"agent", "objective"}
    for model in (RememberArguments, HandOffArguments):
        assert model.model_config.get("extra") == "forbid"


def test_both_tools_ask_and_the_chat_policy_never_allows_one_without_a_question():
    remember = remember_tool(lambda text: "fct_1", clean=lambda text: text)
    hand_off = hand_off_tool(
        {}, enqueue=lambda a, o: "", bridges={}, open_count=lambda: 0, clean=lambda text: text
    )
    assert remember.requires_approval and hand_off.requires_approval

    class _Arguments(BaseModel):
        pass

    # Even over a policy that allows everything.
    policy = ExecutionPolicy(
        workspace=AllowlistPolicy(CHAT_TOOLS),
        user_id="u",
        workspace_id="w",
        agent_tools=None,
        tools=True,
        denied_tools=frozenset(),
        own_tools=frozenset(CHAT_TOOLS),
        person=True,
    )
    for tool in (remember, hand_off):
        decision = policy.evaluate(
            PolicyRequest(
                tool=tool, arguments=_Arguments(), user_id="u", workspace_id="w", agent_id="a"
            )
        )
        assert decision.decision is Decision.REQUIRE_APPROVAL
        other = policy.evaluate(
            PolicyRequest(
                tool=tool, arguments=_Arguments(), user_id="u", workspace_id="x", agent_id="a"
            )
        )
        assert other.decision is Decision.DENY
    source = _sources()["security/execution.py"]
    assert "Decision.ALLOW" not in source


def test_the_simulated_agents_can_start_nothing_and_reach_nothing():
    """The fakes import nothing a process, a connection or a file needs."""
    forbidden = {
        "subprocess", "socket", "os", "pathlib", "shutil", "urllib", "http", "asyncio",
        "multiprocessing", "threading", "importlib", "ssl", "signal", "ctypes",
    }  # fmt: skip
    for name in ("agents/external.py", "agents/assistant.py"):
        text = _sources()[name]
        roots = {module.split(".")[0] for module in _imports(text)}
        assert not roots & forbidden, (name, sorted(roots & forbidden))
        assert not {"open", "eval", "exec", "__import__", "compile"} & _calls(text), name
    recorded: list[tuple[DispatchRequest, str]] = []

    def record(request: DispatchRequest, note: str) -> str:
        recorded.append((request, note))
        return "ref_1"

    bridges = simulated_bridges(record)
    assert set(bridges) == set(EXTERNAL_KINDS) == {"claude_code", "cursor", "grok"}
    for kind, bridge in bridges.items():
        assert isinstance(bridge, SimulatedBridge) and bridge.simulated
        receipt = bridge.dispatch(
            DispatchRequest(
                kind=kind, objective="do it", requested_at=__import__("datetime").datetime.now()
            )
        )
        assert receipt.simulated and receipt.note.startswith("SIMULATED")
        assert receipt.reference == "ref_1"
    assert [request.kind for request, _note in recorded] == list(EXTERNAL_KINDS)


def test_no_process_is_started_anywhere_new():
    """The assistant started none: `subprocess` is imported by the one file
    of src/ that has a founder's decision (ADR-0019, the plugin host). The
    second, Forge's Claude Code coder bridge (ADR-0026), was removed on
    2026-12-15 (ADR-0030), and nothing imports or names its module. The
    assistant's external kinds stay simulated."""
    users = {
        name
        for name, text in _sources().items()
        if "subprocess" in {module.split(".")[0] for module in _imports(text)}
    }
    assert users == {"plugins/host_process.py"}
    importers = {
        name
        for name, text in _sources().items()
        if any("coder_process" in module for module in _imports(text))
        or "import coder_process" in text
    }
    assert importers == set()


def test_the_local_only_mark_is_written_by_one_command():
    writers = {name for name, text in _sources().items() if "write_local_only" in _calls(text)}
    assert writers == {"cli/policy.py"}
    named = {name for name, text in _sources().items() if "workspace_marks" in text}
    assert named == {"memory/sqlite.py", "memory/sqlite_marks.py"}
    # No setting decides it.
    assert "local_only" not in _sources()["config/settings.py"]
    # The same hosts count as this machine as for Forge's repositories.
    assert locality.LOCAL_HOSTS == forge_run.LOCAL_HOSTS
    # Forge's own function was not touched by this slice's rule.
    assert "locality" not in _sources()["cli/forge_run.py"]


def test_memory_commands_are_reachable_from_no_tool():
    for name, text in _sources().items():
        if name.startswith(("agents/", "tools/", "runtime/", "context/", "gateway/")):
            assert "vanthor.cli" not in " ".join(_imports(text)), name
            for call in ("forget_fact", "forget_summary", "forget_session", "edit_fact",
                         "edit_summary", "pin_fact", "allow_target", "remove_target"):  # fmt: skip
                assert call not in _calls(text), (name, call)
    changers = {
        name
        for name, text in _sources().items()
        if {"allow_target", "remove_target"} & _calls(text) and not name.startswith("memory/")
    }
    assert changers == {"cli/chat.py"}
    deleters = {
        name
        for name, text in _sources().items()
        if {
            "forget_fact",
            "forget_summary",
            "forget_session",
            "edit_fact",
            "edit_summary",
            "pin_fact",
        }
        & _calls(text)
        and not name.startswith("memory/")
    }
    assert deleters == {"cli/memory.py"}
