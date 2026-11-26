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
import sys
from typing import Any

import pytest

from tests.plugin_helpers import PluginFactory, manifest_for
from vanthor.core.errors import PluginError
from vanthor.plugins import inspect_module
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
    HostedToolError,
    PluginHost,
    _description_problem,
    _reported_failure,
    _result,
    child_environment,
    import_path,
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
    with pytest.raises(HostedToolError) as refused:
        _result({"type": "result", "id": 3, "ok": False, "code": "no_such_note", "message": "m"}, 3)
    assert (refused.value.code, refused.value.message) == ("no_such_note", "m")
    with pytest.raises(HostedToolError) as crashed:
        _result(
            {"type": "result", "id": 3, "ok": False, "code": "tool_crashed", "message": "TOKEN"}, 3
        )
    assert crashed.value.message == "the tool failed unexpectedly"
    for bad in (
        {"type": "ready"},
        {"type": "result", "id": 4, "ok": True, "content": "{}"},
        {"type": "result", "id": 3},
        {"type": "result", "id": 3, "ok": False, "code": 5, "message": "m"},
        {"type": "result", "id": 3, "ok": False, "code": "ok", "message": None},
    ):
        with pytest.raises(ProtocolError):
            _result(bad, 3)


def test_the_childs_environment_is_an_allowlist(monkeypatch):
    environ = {
        "PATH": "/bin",
        "TZ": "UTC",
        "LANG": "C.UTF-8",
        "HOME": "/home/me",
        "ANTHROPIC_API_KEY": "k",
        "VANTHOR_DB_PATH": "/db",
        "HTTPS_PROXY": "http://proxy",
        "SYSTEMROOT": "C:\\\\Windows",
        "EMPTY": "",
    }
    plain = child_environment(environ, capabilities=(), workdir="/w")
    temp = {"TMPDIR": "/w", "TEMP": "/w", "TMP": "/w"}
    if sys.platform == "win32":
        assert plain == {"PATH": "/bin", "TZ": "UTC", "SYSTEMROOT": "C:\\\\Windows", **temp}
    else:
        assert plain == {"PATH": "/bin", "TZ": "UTC", "LANG": "C.UTF-8", **temp}
    networked = child_environment(environ, capabilities=["network"], workdir="/w")
    assert networked == plain | {"HTTPS_PROXY": "http://proxy"}
    assert child_environment({}, capabilities=(), workdir="/w") == temp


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
    with pytest.raises(PluginError, match="no interpreter path"):
        load_hosted(candidate, {}, approved_code_digest=digest)
    monkeypatch.setattr(sys, "executable", os.path.join(os.sep, "no", "such", "python"))
    with pytest.raises(PluginError, match="could not be started"):
        load_hosted(candidate, {}, approved_code_digest=digest)
