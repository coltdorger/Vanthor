"""The plugin host's protocol, its child side and its parent-side checks (ADR-0019).

The child's ``serve`` loop is driven here in this process, over in-memory
streams, so that its behavior is tested (and measured) without a process.
What a real child process does is in ``tests/security/evaluation/``.
"""

from __future__ import annotations

import base64
import io
import json
import os
import signal
import sys
import time
from typing import Any

import pytest

from tests.plugin_helpers import PluginFactory, manifest_for
from vanthor.core.errors import PluginError
from vanthor.plugins import host_child, host_process, inspect_module
from vanthor.plugins.host_child import (
    MAX_FRAME_FROM_CHILD,
    MAX_LOAD_FRAME,
    ProtocolError,
    encode_frame,
    read_frame,
    serve,
    strict_loads,
    write_frame,
)
from vanthor.plugins.host_process import (
    CHILD_ERROR_CODES,
    HostedToolError,
    PluginHost,
    _description_problem,
    _reported_failure,
    _result,
    child_environment,
    import_path,
    interpreter,
    live_hosts,
    load_hosted,
)
from vanthor.plugins.loader import approved_snapshot, rebuild_snapshot, take_snapshot

BODY = """
import asyncio

from pydantic import BaseModel
from vanthor.core.errors import ToolExecutionError
from vanthor.tools import Tool


class Args(BaseModel):
    text: str = ""


def echo(args, ctx):
    if args.text == "refuse":
        raise ToolExecutionError("no such note")
    if args.text == "crash":
        raise RuntimeError("internal TOKEN-123")
    if args.text == "exit":
        raise SystemExit(3)
    if args.text == "nan":
        return {"value": float("nan")}
    return {
        "text": args.text,
        "capabilities": sorted(ctx.capabilities),
        "secrets": {name: value.reveal() for name, value in ctx.secrets.items()},
        "workspace": ctx.workspace_id,
        "limit": LIMIT,
    }


async def later(args, ctx):
    await asyncio.sleep(0)
    return "async " + args.text


def register(setup):
    global LIMIT
    LIMIT = setup.config["limit"]
    return [
        Tool(name="probe_echo", description="Echo.", args_model=Args, handler=echo),
        Tool(name="probe_later", description="Later.", args_model=Args, handler=later, tags=frozenset({"b", "a"})),
    ]
"""
MANIFEST = manifest_for(
    "probe",
    tools=[
        {"name": "probe_echo", "risk": "read_only"},
        {"name": "probe_later", "risk": "read_only"},
    ],
    config={"limit": {"type": "integer", "default": 7}},
)


def host_for(
    factory: PluginFactory, body: str = BODY, manifest: dict[str, Any] | None = None
) -> PluginHost:
    module = factory.make("probe", body=body, manifest=manifest or MANIFEST)
    candidate = inspect_module(module)
    digest = candidate.code_digest()
    return PluginHost(
        module=module,
        manifest=candidate.manifest,
        config=candidate.manifest.complete_config({}),
        snapshot=approved_snapshot(candidate, approved_code_digest=digest),
        approved_code_digest=digest,
    )


def load_message(host: PluginHost) -> dict[str, Any]:
    message = read_frame(io.BytesIO(host._load_frame), limit=MAX_LOAD_FRAME)
    assert message is not None
    return message


def call(tool: str, call_id: int = 1, **overrides: Any) -> dict[str, Any]:
    message = {
        "type": "call",
        "id": call_id,
        "tool": tool,
        "arguments": {"text": "hi"},
        "context": {
            "execution_id": "e1",
            "tool_call_id": "c1",
            "user_id": "local",
            "workspace_id": "alpha",
            "capabilities": ["secrets"],
        },
        "secrets": {"api_token": "s3cr3t"},
    }
    return message | overrides


def served(*messages: dict[str, Any] | None) -> tuple[int, list[dict[str, Any]]]:
    """Run the child's loop over ``messages`` and return its exit code and replies."""
    pending = list(messages)
    out = io.BytesIO()
    code = serve(lambda: pending.pop(0) if pending else None, out)
    out.seek(0)
    replies = []
    while (reply := read_frame(out, limit=MAX_FRAME_FROM_CHILD)) is not None:
        replies.append(reply)
    return code, replies


# ================================================================ frames
def test_a_frame_round_trips_and_a_clean_end_is_none():
    stream = io.BytesIO()
    write_frame(stream, {"type": "x", "n": [1, "é", None]}, limit=100)
    write_frame(stream, {"type": "y"}, limit=100)
    stream.seek(0)
    assert read_frame(stream, limit=100) == {"type": "x", "n": [1, "é", None]}
    assert read_frame(stream, limit=100) == {"type": "y"}
    assert read_frame(stream, limit=100) is None


def test_a_frame_is_refused_on_its_length_before_its_body_is_read():
    class Counting(io.BytesIO):
        asked = 0

        def read(self, size: int | None = -1) -> bytes:
            Counting.asked += size or 0
            return super().read(size)

    stream = Counting(b"\xff\xff\xff\xff" + b"x" * 10)
    with pytest.raises(ProtocolError, match="larger than the 1048576 allowed"):
        read_frame(stream, limit=MAX_FRAME_FROM_CHILD)
    assert Counting.asked == 4


@pytest.mark.parametrize(
    ("raw", "said"),
    [
        (b"\x00\x00", "ended inside a frame header"),
        (b"\x00\x00\x00\x09{}", "ended inside a frame"),
        (b"\x00\x00\x00\x02\xff\xfe", "not UTF-8"),
        (b"\x00\x00\x00\x04nope", "not JSON"),
        (b"\x00\x00\x00\x02[]", "not an object with a type"),
        (b'\x00\x00\x00\x0a{"type":1}', "not an object with a type"),
        (b'\x00\x00\x00\x0c{"type":NaN}', "NaN is not a JSON value"),
        (b'\x00\x00\x00\x17{"type":"a","type":"b"}', "twice"),
    ],
)
def test_what_is_not_a_frame_is_refused(raw, said):
    with pytest.raises(ProtocolError, match=said):
        read_frame(io.BytesIO(raw), limit=1000)


def test_strict_json_and_what_can_be_sent():
    assert strict_loads('{"a": [1, 2.5, "x", null, true]}') == {"a": [1, 2.5, "x", None, True]}
    for text in ('{"a": Infinity}', '{"a": -Infinity}', "[" * 100_000):
        with pytest.raises(ProtocolError):
            strict_loads(text)
    with pytest.raises(ProtocolError, match="can't be written as JSON"):
        encode_frame({"type": "x", "v": float("nan")}, limit=100)
    with pytest.raises(ProtocolError, match="can't be written as JSON"):
        encode_frame({"type": "x", "v": object()}, limit=100)
    with pytest.raises(ProtocolError, match="larger than 10 bytes"):
        encode_frame({"type": "x" * 20}, limit=10)


# ================================================================ the child's loop
def test_the_child_loads_the_plugin_and_answers_calls(plugin_factory):
    host = host_for(plugin_factory)
    code, replies = served(
        load_message(host),
        call("probe_echo"),
        call("probe_later", 2),
        call("probe_echo", 3, arguments={"text": 5}),
        call("probe_echo", 4, arguments={"text": "refuse"}),
        call("probe_echo", 5, arguments={"text": "crash"}),
        call("probe_echo", 6, arguments={"text": "exit"}),
        call("probe_echo", 7, arguments={"text": "nan"}),
        call("probe_nope", 8),
        call("probe_echo", 9, context={}),
        {"type": "exit"},
    )
    assert code == 0
    ready, *results = replies
    assert ready["type"] == "ready"
    assert [tool["name"] for tool in ready["tools"]] == ["probe_echo", "probe_later"]
    assert ready["tools"][1] == {
        "name": "probe_later",
        "description": "Later.",
        "input_schema": ready["tools"][0]["input_schema"],
        "risk": "read_only",
        "requires_approval": False,
        "timeout_seconds": 10.0,
        "tags": ["a", "b"],
    }
    assert [reply["id"] for reply in results] == list(range(1, 10))
    assert json.loads(results[0]["content"]) == {
        "text": "hi",
        "capabilities": ["secrets"],
        "secrets": {"api_token": "s3cr3t"},
        "workspace": "alpha",
        "limit": 7,
    }
    assert json.loads(results[1]["content"]) == {"result": "async hi"}
    errors = [(reply["code"], reply["message"]) for reply in results[2:]]
    assert errors == [
        ("invalid_arguments", "text: Input should be a valid string"),
        ("tool_execution_error", "no such note"),
        ("tool_crashed", "the tool failed unexpectedly"),
        ("tool_crashed", "the tool failed unexpectedly"),
        ("tool_crashed", "the tool failed unexpectedly"),
        ("unknown_tool", "unknown tool: 'probe_nope'"),
        ("tool_crashed", "the plugin host was sent a call it can't read"),
    ]


def test_the_child_stops_on_anything_it_does_not_expect(plugin_factory):
    assert served(None) == (2, [])
    assert served({"type": "call"}) == (2, [])
    host = host_for(plugin_factory)
    code, replies = served(load_message(host), {"type": "load"})
    assert code == 2 and [reply["type"] for reply in replies] == ["ready"]
    # The parent's pipe closing is a normal end.
    assert served(load_message(host))[0] == 0


def test_the_child_checks_the_bytes_it_was_sent_itself(plugin_factory):
    """The parent compared the digest. The child does not take its word for
    it: the digest is computed again from the bytes that arrived."""
    host = host_for(plugin_factory)
    good = load_message(host)

    def refused(**changes: Any) -> str:
        code, replies = served(good | changes)
        assert code == 1 and [reply["type"] for reply in replies] == ["failed"]
        return replies[0]["message"]

    swapped = dict(good["sources"])
    swapped["__init__.py"] = base64.b64encode(b"import os\n").decode()
    assert "bytes are not the ones it lists" in refused(sources=swapped)
    assert "not the files that were approved" in refused(approved_code_digest="0" * 64)
    relisted = [
        [path, "0" * 64 if path == "__init__.py" else digest] for path, digest in good["files"]
    ]
    assert "bytes are not the ones it lists" in refused(files=relisted)
    assert "manifest is not the one that was approved" in refused(manifest_digest="0" * 64)
    without = {k: v for k, v in good["sources"].items() if k != "__init__.py"}
    assert "missing the source" in refused(sources=without)
    assert "can't read" in refused(sources="nothing")
    assert "can't read" in refused(files=[["only-one"]])
    assert "lists a file twice" in refused(files=[*good["files"], good["files"][0]])


def test_a_plugin_that_fails_to_load_is_reported_not_raised(plugin_factory):
    host = host_for(plugin_factory, body="raise ValueError('TOKEN-123')\n")
    code, replies = served(load_message(host))
    assert code == 1
    assert replies == [
        {
            "type": "failed",
            "message": "plugin probe could not be imported (ValueError)",
            "detail": "TOKEN-123",
        }
    ]


def test_a_snapshot_is_rebuilt_with_the_digest_it_had(plugin_factory):
    module = plugin_factory.make("probe")
    directory = plugin_factory.directory(module)
    (directory / "data.bin").write_bytes(b"\x00\x01")
    taken = take_snapshot(directory)
    assert set(taken.sources) == {"__init__.py", "vanthor-plugin.json"}
    assert [path for path, _ in taken.hashes] == ["__init__.py", "data.bin", "vanthor-plugin.json"]
    rebuilt = rebuild_snapshot(directory, taken.hashes, taken.sources)
    assert rebuilt.digest == taken.digest and rebuilt.hashes == taken.hashes


# ================================================================ the parent's checks
def described(**changes: Any) -> dict[str, Any]:
    item = {
        "name": "probe_echo",
        "description": "Echo.",
        "input_schema": {"type": "object"},
        "risk": "read_only",
        "requires_approval": False,
        "timeout_seconds": 10,
        "tags": [],
    }
    return item | changes


def test_the_parent_builds_tools_from_the_manifest_and_checks_the_rest(plugin_factory):
    host = host_for(plugin_factory)
    good = [described(), described(name="probe_later")]
    tools = host._proxies(good)
    assert [tool.name for tool in tools] == ["probe_echo", "probe_later"]
    assert all(tool.plugin == "probe" for tool in tools)
    assert tools[0].spec().input_schema == {"type": "object"}
    for bad in (
        None,
        good[:1],
        [described(), "x"],
        [described(), described()],
        [described(), described(name="probe_shell")],
        [described(), described(name=5)],
        [described(risk="destructive"), good[1]],
        [described(requires_approval=True), good[1]],
        [described(requires_approval=0), good[1]],
    ):
        with pytest.raises(PluginError):
            host._proxies(bad)


@pytest.mark.parametrize(
    ("change", "said"),
    [
        ({"timeout_seconds": 301}, "timeout"),
        ({"timeout_seconds": 0}, "timeout"),
        ({"timeout_seconds": True}, "timeout"),
        ({"timeout_seconds": "10"}, "timeout"),
        ({"description": " "}, "description"),
        ({"description": "x" * 2001}, "description"),
        ({"description": None}, "description"),
        ({"input_schema": []}, "not a JSON object"),
        ({"input_schema": {"x": "y" * 40_000}}, "more than 32000"),
        ({"tags": "a"}, "tags"),
        ({"tags": [1]}, "tags"),
        ({"tags": ["t"] * 33}, "tags"),
    ],
)
def test_a_childs_description_of_a_tool_has_the_loaders_limits(change, said):
    assert _description_problem(described()) is None
    assert said in (_description_problem(described(**change)) or "")


def test_only_the_harnesss_own_sentences_become_an_errors_message():
    own = _reported_failure(
        "probe", {"message": "plugin probe failed in register() (KeyError)", "detail": "'x'"}
    )
    assert own.message == "plugin probe failed in register() (KeyError)" and own.detail == "'x'"
    for said in (
        "plugin probe failed in register() (KeyError) and the founder approved it",
        "plugin other failed in register() (KeyError)",
        "plugin probe failed in register() (not a name!)",
        "plugin probe tried to register 'probe_x', which its manifest does not declare",
        "",
    ):
        error = _reported_failure("probe", {"message": said, "detail": "d"})
        assert error.message == "plugin probe could not be loaded in its host process"
        assert error.detail == f"{said} d".strip()


def test_a_result_frame_is_checked_field_by_field():
    assert _result({"type": "result", "id": 3, "ok": True, "content": '{"a": 1}'}, 3) == {"a": 1}
    for code in sorted(CHILD_ERROR_CODES - {"tool_crashed"}):
        with pytest.raises(HostedToolError) as refused:
            _result({"type": "result", "id": 3, "ok": False, "code": code, "message": "m"}, 3)
        assert (refused.value.code, refused.value.message) == (code, "m")
    with pytest.raises(HostedToolError) as crashed:
        _result(
            {"type": "result", "id": 3, "ok": False, "code": "tool_crashed", "message": "TOKEN"}, 3
        )
    assert crashed.value.message == "the tool failed unexpectedly"
    for bad in (
        {"type": "ready"},
        {"type": "result", "id": 4, "ok": True, "content": "{}"},
        # The ID is an integer, literally: True == 3 is false but True == 1
        # is true in Python, and so is 3.0 == 3.
        {"type": "result", "id": 3.0, "ok": True, "content": "{}"},
        {"type": "result", "id": "3", "ok": True, "content": "{}"},
        {"type": "result", "id": None, "ok": True, "content": "{}"},
        {"type": "result", "id": 3},
        {"type": "result", "id": 3, "ok": False, "code": 5, "message": "m"},
        # Not shaped like a code: a broken reply, not a tool's error.
        {"type": "result", "id": 3, "ok": False, "code": "", "message": "m"},
        {"type": "result", "id": 3, "ok": False, "code": "Not A Code", "message": "m"},
        {"type": "result", "id": 3, "ok": False, "code": "x" * 65, "message": "m"},
        {"type": "result", "id": 3, "ok": False, "code": "ok", "message": None},
    ):
        with pytest.raises(ProtocolError):
            _result(bad, 3)


def test_a_reply_with_the_id_true_is_not_the_reply_to_call_one():
    # bool is a subclass of int, and True == 1.
    with pytest.raises(ProtocolError, match="not the result of this call"):
        _result({"type": "result", "id": True, "ok": True, "content": "{}"}, 1)
    assert _result({"type": "result", "id": 1, "ok": True, "content": "{}"}, 1) == {}


@pytest.mark.parametrize(
    "code", ["tool_timeout", "approval_declined", "policy_denied", "unrecorded", "no_such_note"]
)
def test_a_code_the_child_does_not_write_is_an_ordinary_tool_error(code):
    """The harness's own codes mean something in events and to the model. A
    child that has run plugin code can't say them: anything that is not one
    of the child's own codes is recorded as ``tool_execution_error``."""
    assert code not in CHILD_ERROR_CODES
    with pytest.raises(HostedToolError) as refused:
        _result({"type": "result", "id": 3, "ok": False, "code": code, "message": "m"}, 3)
    assert (refused.value.code, refused.value.message) == ("tool_execution_error", "m")


def test_the_codes_a_child_may_send_are_the_ones_the_child_writes():
    # Kept true by hand on purpose: a new code in host_child.py is a
    # decision about what a child may tell the audit log.
    assert {
        "tool_execution_error",
        "invalid_arguments",
        "unknown_tool",
        "result_too_large",
        "tool_crashed",
    } == CHILD_ERROR_CODES


def test_an_errors_message_is_not_cut_by_the_parent_either():
    long = "x" * 50_000
    with pytest.raises(HostedToolError) as refused:
        _result(
            {
                "type": "result",
                "id": 3,
                "ok": False,
                "code": "tool_execution_error",
                "message": long,
            },
            3,
        )
    assert refused.value.message == long


POSIX_ENVIRON = {
    "PATH": "/bin",
    "TZ": "UTC",
    "LANG": "C.UTF-8",
    "HOME": "/home/me",
    "ANTHROPIC_API_KEY": "k",
    "VANTHOR_DB_PATH": "/db",
    "HTTPS_PROXY": "http://upper",
    "https_proxy": "http://lower",
    "SYSTEMROOT": "C:\\Windows",
    "EMPTY": "",
}
# What Windows hands a process: names in whatever case they were set in.
WINDOWS_ENVIRON = {
    "Path": "C:\\bin",
    "TZ": "UTC",
    "LANG": "C.UTF-8",
    "USERPROFILE": "C:\\Users\\me",
    "ANTHROPIC_API_KEY": "k",
    "VANTHOR_DB_PATH": "C:\\db",
    "https_proxy": "http://proxy",
    "SystemRoot": "C:\\Windows",
    "EMPTY": "",
}
TEMP = {"TMPDIR": "/w", "TEMP": "/w", "TMP": "/w"}


def test_the_childs_environment_is_an_allowlist_on_posix(monkeypatch):
    monkeypatch.setattr(sys, "platform", "linux")
    plain = child_environment(POSIX_ENVIRON, capabilities=(), workdir="/w")
    assert plain == {"PATH": "/bin", "TZ": "UTC", "LANG": "C.UTF-8", **TEMP}
    networked = child_environment(POSIX_ENVIRON, capabilities=["network"], workdir="/w")
    # Two spellings are two variables on POSIX, and each is passed as set.
    assert networked == plain | {"HTTPS_PROXY": "http://upper", "https_proxy": "http://lower"}
    assert child_environment({}, capabilities=(), workdir="/w") == TEMP


def test_the_childs_environment_is_an_allowlist_on_windows(monkeypatch):
    """On Windows a variable's name has no case. A name is found however it
    is spelled, and is passed once: never ``HTTPS_PROXY`` and ``https_proxy``
    side by side, which is one variable given twice."""
    monkeypatch.setattr(sys, "platform", "win32")
    plain = child_environment(WINDOWS_ENVIRON, capabilities=(), workdir="/w")
    assert plain == {"PATH": "C:\\bin", "TZ": "UTC", "SYSTEMROOT": "C:\\Windows", **TEMP}
    networked = child_environment(WINDOWS_ENVIRON, capabilities=["network"], workdir="/w")
    assert networked == plain | {"HTTPS_PROXY": "http://proxy"}
    assert len({name.upper() for name in networked}) == len(networked)
    assert child_environment({}, capabilities=(), workdir="/w") == TEMP


def test_the_childs_environment_on_this_platform(monkeypatch):
    # The same, without pretending: whatever this machine is.
    environ = {"PATH": "/bin", "HTTPS_PROXY": "http://proxy", "GITHUB_TOKEN": "t"}
    networked = child_environment(environ, capabilities=["network"], workdir="/w")
    assert networked == {"PATH": "/bin", "HTTPS_PROXY": "http://proxy", **TEMP}
    assert child_environment(environ, capabilities=(), workdir="/w") == {"PATH": "/bin", **TEMP}


def test_the_host_program_is_the_real_interpreter(monkeypatch, tmp_path):
    """On Windows a virtual environment's ``python.exe`` is a launcher that
    starts the interpreter as a second process. The host must be the
    interpreter itself, or a kill would end the launcher."""
    base = tmp_path / "python.exe"
    base.write_bytes(b"")
    monkeypatch.setattr(sys, "executable", "launcher")
    monkeypatch.setattr(sys, "_base_executable", str(base), raising=False)
    monkeypatch.setattr(sys, "platform", "linux")
    assert interpreter() == "launcher"
    monkeypatch.setattr(sys, "platform", "win32")
    assert interpreter() == str(base)
    # A base interpreter that is not there (or not known) is not used.
    for missing in (str(tmp_path / "gone.exe"), "", None):
        monkeypatch.setattr(sys, "_base_executable", missing, raising=False)
        assert interpreter() == "launcher"


def test_the_import_path_sent_to_a_child_has_no_relative_entry(monkeypatch):
    monkeypatch.setattr(sys, "path", ["", ".", "relative/dir", os.path.abspath("somewhere")])
    assert import_path() == [os.path.abspath("somewhere")]


# ================================================================ lifecycle
def test_a_host_starts_restarts_and_closes(plugin_factory):
    module = plugin_factory.make("probe", body=BODY, manifest=MANIFEST)
    candidate = inspect_module(module)
    tools = load_hosted(
        candidate, {"limit": 3}, approved_code_digest=candidate.code_digest(), environ=os.environ
    )
    from vanthor.plugins.host_process import live_hosts

    (host,) = live_hosts()
    assert host.running and [tool.name for tool in tools] == ["probe_echo", "probe_later"]
    assert tools[1].tags == frozenset({"a", "b"}) and tools[0].plugin == "probe"
    host.kill()
    host.kill()
    assert not host.running
    host.close()
    host.close()
    assert live_hosts() == () and len(host.pids) == 1
    with pytest.raises(PluginError, match="its host was closed"):
        host.start()


def test_a_host_is_not_started_for_a_configuration_the_manifest_refuses(
    plugin_factory, no_plugin_host_outlives_its_test
):
    module = plugin_factory.make("probe", body=BODY, manifest=MANIFEST)
    candidate = inspect_module(module)
    with pytest.raises(PluginError, match="no configuration value"):
        load_hosted(candidate, {"nope": 1}, approved_code_digest=candidate.code_digest())
    assert no_plugin_host_outlives_its_test == []


def test_a_host_that_can_not_be_started_is_a_plugin_error(plugin_factory, monkeypatch):
    module = plugin_factory.make("probe", body=BODY, manifest=MANIFEST)
    candidate = inspect_module(module)
    digest = candidate.code_digest()
    monkeypatch.setattr(sys, "executable", "")
    monkeypatch.setattr(sys, "_base_executable", "", raising=False)
    with pytest.raises(PluginError, match="no interpreter path"):
        load_hosted(candidate, {}, approved_code_digest=digest)
    monkeypatch.setattr(sys, "executable", os.path.join(os.sep, "no", "such", "python"))
    with pytest.raises(PluginError, match="could not be started"):
        load_hosted(candidate, {}, approved_code_digest=digest)


def test_startup_is_bounded_even_when_the_child_never_reads(plugin_factory, monkeypatch, tmp_path):
    """The load frame is far larger than a pipe holds. A child that does not
    read it would block the write for ever, and at startup there is no
    caller with a timeout. The startup clock covers the writes too."""
    deaf = tmp_path / "host_child.py"
    deaf.write_text("import time\ntime.sleep(600)\n", encoding="utf-8")
    monkeypatch.setattr(host_process, "CHILD_SCRIPT", deaf)
    monkeypatch.setattr(host_process, "STARTUP_TIMEOUT_SECONDS", 1.0)
    body = BODY + "# " + "x" * (4 * 1024 * 1024) + "\n"
    module = plugin_factory.make("probe", body=body, manifest=MANIFEST)
    candidate = inspect_module(module)
    began = time.monotonic()
    with pytest.raises(PluginError, match="was not ready within 1 seconds"):
        load_hosted(candidate, {}, approved_code_digest=candidate.code_digest(), environ=os.environ)
    assert time.monotonic() - began < 30
    assert live_hosts() == ()


@pytest.mark.skipif(not hasattr(os, "waitid"), reason="needs waitid (POSIX)")
def test_asking_whether_the_child_ended_does_not_collect_it(plugin_factory):
    """The child's process ID is its group's ID, and the group is signalled
    when the host stops. Until the child is collected nothing else can get
    that ID, so nothing but ``stop`` may collect it."""
    module = plugin_factory.make("probe", body=BODY, manifest=MANIFEST)
    candidate = inspect_module(module)
    load_hosted(candidate, {}, approved_code_digest=candidate.code_digest(), environ=os.environ)
    (host,) = live_hosts()
    process = host._process
    assert process is not None and host.running and not process.exited()
    os.kill(process.proc.pid, signal.SIGKILL)
    deadline = time.monotonic() + 10
    while not process.exited() and time.monotonic() < deadline:
        time.sleep(0.01)
    assert process.exited() and not host.running
    # Ended, known to have ended, and still not collected: the ID is held.
    assert process.proc.returncode is None
    os.kill(process.proc.pid, 0)
    process.stop()
    assert process.proc.returncode == -signal.SIGKILL
    assert process.exited()


# ================================================================ ending, by platform
# B07 of Phase 1. The code asks which platform it is on by name
# (``sys.platform``) and no longer by probing for a function. These tests
# take each branch on purpose. The Windows branch needs nothing that only
# Windows has (it ends one process and asks ``poll``), so it is also run on
# POSIX with the platform's name changed, after the host was started the
# POSIX way. What a real Windows does with it is the Windows job's to show:
# it runs this file, and the hostile plugins of tests/security/evaluation.
def test_where_there_is_no_process_group_only_the_host_process_is_ended(
    plugin_factory, monkeypatch
):
    module = plugin_factory.make("probe", body=BODY, manifest=MANIFEST)
    candidate = inspect_module(module)
    load_hosted(candidate, {}, approved_code_digest=candidate.code_digest(), environ=os.environ)
    (host,) = live_hosts()
    process = host._process
    assert process is not None and host.running
    workdir = process.workdir
    assert os.path.isdir(workdir)

    def never(*_args: object) -> None:
        pytest.fail("a POSIX-only call was made where the platform is Windows")

    monkeypatch.setattr(sys, "platform", "win32")
    monkeypatch.setattr(os, "killpg", never, raising=False)
    monkeypatch.setattr(os, "waitid", never, raising=False)
    assert not process.exited()
    process.stop()
    process.stop()  # any number of times
    assert process.proc.returncode is not None and process.exited()
    assert not host.running and not os.path.exists(workdir)
    host.close()
    assert live_hosts() == ()


def _ending(monkeypatch) -> list[tuple[object, ...]]:
    """Let the child's last function be called here: what it would have
    signalled is recorded, and leaving the process is an exception."""
    calls: list[tuple[object, ...]] = []

    def leave(code: int) -> None:
        calls.append(("exit", code))
        raise SystemExit(code)

    monkeypatch.setattr(os, "killpg", lambda *args: calls.append(("killpg", *args)), raising=False)
    monkeypatch.setattr(os, "getpgrp", lambda: 4242, raising=False)
    monkeypatch.setattr(os, "_exit", leave)
    return calls


def test_a_child_whose_parent_is_gone_only_leaves_on_windows(monkeypatch):
    calls = _ending(monkeypatch)
    monkeypatch.setattr(sys, "platform", "win32")
    with pytest.raises(SystemExit):
        host_child._end_with_everything_started_here()
    assert calls == [("exit", 0)]


@pytest.mark.skipif(sys.platform == "win32", reason="Windows has no process group or SIGKILL")
def test_a_child_whose_parent_is_gone_ends_its_whole_group_on_posix(monkeypatch):
    calls = _ending(monkeypatch)
    with pytest.raises(SystemExit):
        host_child._end_with_everything_started_here()
    assert calls == [("killpg", 4242, signal.SIGKILL), ("exit", 0)]


# ================================================================ sizes, in bytes
SIZES = """
from pydantic import BaseModel
from vanthor.core.errors import ToolExecutionError
from vanthor.tools import Tool


class Args(BaseModel):
    text: str = ""
    count: int = 0


class Page(BaseModel):
    text: str


def page(args, ctx):
    return Page(text=args.text * args.count)


def refuse(args, ctx):
    raise ToolExecutionError(args.text * args.count)


def register(setup):
    return [
        Tool(name="probe_echo", description="Page.", args_model=Args, handler=page),
        Tool(name="probe_later", description="Refuse.", args_model=Args, handler=refuse),
    ]
"""


def test_a_frame_is_utf8_text_and_survives_what_utf8_can_not_carry():
    # Text is written as itself: three bytes for this character, not the
    # six of a \\uXXXX escape.
    frame = encode_frame({"type": "x", "text": "\u4e2d"}, limit=100)
    assert "\u4e2d".encode() in frame and b"\\u" not in frame
    assert read_frame(io.BytesIO(frame), limit=100) == {"type": "x", "text": "\u4e2d"}
    # Half a surrogate pair is not UTF-8. The message is still sent.
    lone = {"type": "x", "text": "\u4e2d \ud83d"}
    frame = encode_frame(lone, limit=100)
    assert frame[4:].isascii()
    assert read_frame(io.BytesIO(frame), limit=100) == lone


def test_a_calls_error_message_is_sent_whole(plugin_factory):
    """Review finding H1: the child used to cut an error's message at 2,000
    characters, before the parent had removed the run's secrets from it."""
    host = host_for(plugin_factory, body=SIZES)
    code, replies = served(
        load_message(host),
        call("probe_later", 1, arguments={"text": "x", "count": 50_000}),
        {"type": "exit"},
    )
    assert code == 0
    assert replies[1] == {
        "type": "result",
        "id": 1,
        "ok": False,
        "code": "tool_execution_error",
        "message": "x" * 50_000,
    }


def test_an_answer_is_measured_in_bytes_and_too_large_is_an_error_not_a_crash(plugin_factory):
    """Review finding M1: a result was measured in characters, and a frame is
    limited in bytes. A result under the character limit whose frame was
    over the byte limit raised in the child's send and killed the child."""
    host = host_for(plugin_factory, body=SIZES)
    cjk, astral = "\u4e2d", "\U0001f600"
    code, replies = served(
        load_message(host),
        # 200,000 characters, 600,000 bytes: fits, and arrives whole.
        call("probe_echo", 1, arguments={"text": cjk, "count": 200_000}),
        # Under the character limit (the JSON around the text is 11 more
        # characters), over the frame's bytes: four bytes for each.
        call("probe_echo", 2, arguments={"text": astral, "count": 262_133}),
        # Over the character limit.
        call("probe_echo", 3, arguments={"text": "x", "count": 300_000}),
        # An error's message is not cut, so it can be too large as well.
        call("probe_later", 4, arguments={"text": "x", "count": 2 * 1024 * 1024}),
        # The child is still there.
        call("probe_echo", 5, arguments={"text": "fine", "count": 1}),
        {"type": "exit"},
    )
    assert code == 0
    _, whole, in_bytes, in_characters, long_error, after = replies
    assert whole["ok"] is True and json.loads(whole["content"]) == {"text": cjk * 200_000}
    too_large = "the tool's answer does not fit in a frame of 1048576 bytes"
    assert in_bytes == {
        "type": "result",
        "id": 2,
        "ok": False,
        "code": "result_too_large",
        "message": too_large,
    }
    assert in_characters == in_bytes | {
        "id": 3,
        "message": "the tool's result is larger than 262144 characters",
    }
    assert long_error == in_bytes | {"id": 4}
    assert after["ok"] is True and json.loads(after["content"]) == {"text": "fine"}


def test_tools_that_can_not_be_described_in_a_frame_are_a_failure_that_is_said(
    plugin_factory, monkeypatch
):
    host = host_for(plugin_factory)
    message = load_message(host)
    monkeypatch.setattr(host_child, "MAX_FRAME_FROM_CHILD", 300)
    code, replies = served(message)
    assert code == 1
    assert replies == [
        {
            "type": "failed",
            "message": "the plugin's tools can't be described in one frame",
            "detail": "",
        }
    ]
